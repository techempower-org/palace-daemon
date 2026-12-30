"""AGE-backfill route handlers — extracted from main.py per palace-daemon#101.

The two backfill endpoints (``POST /backfill-age`` to trigger a graph
backfill subprocess, ``GET /backfill-age/status`` to poll it) plus the
run-state they share and the ``_backfill_unprocessed_breakdown`` query
helper live here on an ``APIRouter`` that main.py mounts via
``app.include_router``.

Why the handlers reference ``main.X`` rather than importing the symbols
directly: the auth gates (``_check_auth``, ``_check_viz_auth``) and the
mempalace instance (``_mp``) live in main.py, and the test suite patches
them as ``main._check_auth`` / ``main._mp`` (see
tests/test_viz_session_auth.py). Looking them up through ``main`` at
request time keeps those patches effective and the tests unmodified —
the same lazy-``import main`` pattern search_routes.py / daemon_tools.py /
fast_intercept.py use (#101 slices 3/5/6).

``_backfill_state`` and ``_backfill_lock`` are private to these handlers
(no other call site in main.py used them), so they move here outright.
They are shared by *reference* within this module — the handlers and the
background ``_run_backfill`` task mutate the dict's contents and acquire
the lock; the names are never rebound, so the behavior is identical to
when they lived in main.py.

``_backfill_unprocessed_breakdown`` is a pure query helper (takes a live
connection, mutates no module state). main.py re-exports it so
tests/test_backfill_unprocessed.py keeps resolving
``main._backfill_unprocessed_breakdown`` unchanged.

``BackfillAgeBody`` and ``record_db_error`` are imported directly from
search_models / db_errors — neither imports main, so this is safe and
non-circular (search_routes.py imports search_models the same way).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import threading
import time as _time
import urllib.parse
from typing import Any

import bg_cache

from fastapi import APIRouter, Body, Cookie, Depends, Header, HTTPException, Request

from db_errors import record_db_error as _record_db_error
from search_models import BackfillAgeBody

router = APIRouter()

# The environment name mempalace.backfill_age reads the DSN from when --dsn is absent.
_BACKFILL_DSN_ENV = "MEMPALACE_POSTGRES_DSN"

# Isolated mode for the backfill child and its probe: no current directory or script directory on sys.path,
# no PYTHON* variables, no user site-packages. The daemon runs from its own checkout, where a plain
# ``python -m`` would put that directory first and a ``mempalace`` package there would shadow the installed
# one. The probe and the child use the same interpreter, flags and environment, so they import the same module.
_CHILD_PY_FLAGS = ("-I",)
_PROBE_TIMEOUT_S = 60.0
# The probe prints one small JSON object. More than this is a failure, and the daemon stops reading.
_PROBE_MAX_STDOUT = 64 * 1024
# The killed probe's leftover stdout is drained and its exit awaited for at most this long. Past it (a
# grandchild holding the pipe open, say) the pipes are closed instead and the kind is logged.
_REAP_TIMEOUT_S = 10.0
_PROBE_CODE = (
    "import json, mempalace.backfill_age as m; "
    "print(json.dumps({'dsn_env': getattr(m, 'DSN_ENV', None)}))"
)


def _log() -> logging.Logger:
    return logging.getLogger("palace-daemon")


class _ProbeOutputTooLarge(Exception):
    """The probe printed more than ``_PROBE_MAX_STDOUT`` bytes."""


async def _read_probe(proc) -> bytes:
    """The probe's whole stdout, read in chunks and given up past ``_PROBE_MAX_STDOUT``; then its exit."""
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await proc.stdout.read(65536)
        if not chunk:
            break
        size += len(chunk)
        if size > _PROBE_MAX_STDOUT:
            raise _ProbeOutputTooLarge()
        chunks.append(chunk)
    await proc.wait()
    return b"".join(chunks)


async def _drain_and_wait(proc) -> None:
    """Read and discard what is left on the probe's stdout, then await its exit.

    asyncio's ``wait()`` resolves only once every pipe has disconnected as well as the process having
    exited, and a pipe whose reading is paused (its buffer full, because the reader gave up at the cap or
    was cancelled) never sees EOF. Draining resumes reading, so the pipe reaches EOF once the probe is dead.
    """
    if proc.stdout is not None:
        while await proc.stdout.read(65536):
            pass
    await proc.wait()


async def _reap(proc) -> None:
    """Drain and await the (killed) probe, for at most ``_REAP_TIMEOUT_S``, even if this task is cancelled
    again meanwhile; then re-raise the cancel. Past the bound the probe's pipes are closed and the kind of
    failure is logged, so cleanup never holds the request (and its lock) for longer than that."""
    job = asyncio.ensure_future(asyncio.wait_for(_drain_and_wait(proc), _REAP_TIMEOUT_S))
    cancelled = False
    while not job.done():
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:  # noqa: BLE001 -- read from the finished job below
            pass
    failure = None if job.cancelled() else job.exception()
    if failure is not None:
        _log().warning("backfill-age: the mempalace capability probe was not reaped: %s", type(failure).__name__)
        # Closing the subprocess transport closes its pipes (and kills the process if it is still running).
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            transport.close()
    if cancelled:
        raise asyncio.CancelledError()


async def _backfill_takes_env_dsn(env: dict) -> bool:
    """Whether the mempalace.backfill_age the child will run reads the DSN from its environment.

    Asked of a child started exactly as the backfill is (same interpreter, ``_CHILD_PY_FLAGS`` and
    environment, without the DSN), not of this process's cached import, so it reflects the installed
    version without a daemon restart. Every failure is a "no", and each is logged by kind: a launch error,
    a crash, a non-zero exit, a timeout, stdout over ``_PROBE_MAX_STDOUT`` bytes, stdout that is not exactly
    one JSON object, a missing or different marker. The probe's stderr is discarded and only
    the failure's kind is logged, so an import error that quotes a secret goes nowhere.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            *_CHILD_PY_FLAGS,
            "-c",
            _PROBE_CODE,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        # The probe is killed if still running and always reaped (its stdout drained, its exit awaited, for at
        # most _REAP_TIMEOUT_S), on every way out: a timeout, stdout over the cap, an error, or the request
        # being cancelled mid-probe, even if it is cancelled again while being reaped.
        try:
            out = await asyncio.wait_for(_read_probe(proc), _PROBE_TIMEOUT_S)
        except asyncio.TimeoutError:
            _log().warning("backfill-age: the mempalace capability probe timed out")
            return False
        except _ProbeOutputTooLarge:
            _log().warning("backfill-age: the mempalace capability probe printed too much")
            return False
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await _reap(proc)
        if proc.returncode != 0:
            _log().warning("backfill-age: the mempalace capability probe exited %s", proc.returncode)
            return False
        # The whole stdout must be exactly one JSON object: output printed on import, before or
        # after the probe's own line, is a failure, not something to skip past.
        reply = json.loads(out.decode("utf-8"))
        if isinstance(reply, dict) and reply.get("dsn_env") == _BACKFILL_DSN_ENV:
            return True
        _log().warning("backfill-age: the mempalace capability probe found no matching marker")
        return False
    except Exception as e:  # noqa: BLE001 -- the route reports any failure as a refusal
        _log().warning("backfill-age: the mempalace capability probe failed: %s", type(e).__name__)
        return False


_REDACTED = "[REDACTED]"


_CONNINFO_SPACE = " \t\n\v\f\r"  # C isspace(), as libpq uses it


def _conninfo_pairs(dsn: str) -> list[tuple[str, str, str]]:
    """``(keyword, raw value, value)`` for each setting of a key/value DSN, tokenized as libpq does.

    A value is quoted (it ends at the closing quote, and the next keyword may follow it directly) or bare
    (it ends at whitespace); a backslash escapes the next character in both. Tokenizing stops at the first
    syntax error; an unterminated quoted value is kept as far as it goes."""
    pairs: list[tuple[str, str, str]] = []
    i, n = 0, len(dsn)
    while i < n:
        if dsn[i] in _CONNINFO_SPACE:
            i += 1
            continue
        start = i
        while i < n and dsn[i] not in _CONNINFO_SPACE and dsn[i] != "=":
            i += 1
        key = dsn[start:i]
        while i < n and dsn[i] in _CONNINFO_SPACE:
            i += 1
        if i >= n or dsn[i] != "=":
            break
        i += 1
        while i < n and dsn[i] in _CONNINFO_SPACE:
            i += 1
        quoted = i < n and dsn[i] == "'"
        if quoted:
            i += 1
        start, chars = i, []
        while i < n and (dsn[i] != "'" if quoted else dsn[i] not in _CONNINFO_SPACE):
            if dsn[i] == "\\":
                i += 1
                if i < n:
                    chars.append(dsn[i])
                    i += 1
                continue
            chars.append(dsn[i])
            i += 1
        pairs.append((key, dsn[start:i], "".join(chars)))
        if quoted:
            if i >= n:
                break
            i += 1
    return pairs


def _dsn_secrets(dsn: str) -> list[str]:
    """The strings to replace in relayed output: the DSN first, then each spelling of its password.

    Best-effort defense in depth, not a guarantee: whole-DSN and password replacement, and no guarantee
    for a spelling the output transforms further. The child prints only an exception's class name on
    failure, so this is not what keeps the password out of the status. Parsed by hand, following libpq's
    rules, because the DSN that most needs it is one the driver cannot parse (libpq quotes the password of
    a malformed percent-escape): in a URI the userinfo ends at the first ``@`` and never crosses a ``/``,
    and the query is read after it, with each key percent-decoded before it is compared with
    ``password``; a key/value DSN is tokenized as libpq does (``_conninfo_pairs``). Each password is kept
    raw, percent-decoded and unescaped.
    """
    found: set[str] = set()
    scheme = re.match(r"[a-z][a-z0-9+.-]*://", dsn, re.IGNORECASE)
    if scheme:
        rest = dsn[scheme.end() :]
        userinfo = re.match(r"([^@/]*)@", rest)
        if userinfo:
            if ":" in userinfo.group(1):
                found.add(userinfo.group(1).split(":", 1)[1])
            rest = rest[userinfo.end() :]
        for pair in rest.partition("?")[2].split("&"):
            key, sep, value = pair.partition("=")
            if sep and urllib.parse.unquote(key).lower() == "password":
                found.add(value)
    else:
        for key, raw, value in _conninfo_pairs(dsn):
            if key.lower() == "password":
                found.update({raw, value})
    spellings = {s for raw in found if raw for s in (raw, urllib.parse.unquote(raw)) if s}
    return [dsn, *sorted(spellings - {dsn}, key=len, reverse=True)]


def _redact(text: str, secrets: list[str]) -> str:
    """Replace each exact string in ``secrets``, longest first. No partial matching: a fragment scrub
    is quadratic in the password's length and removes ordinary words from diagnostics."""
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, _REDACTED)
    return text


def _dry_run_dep(request: Request) -> bool | None:
    """main._dry_run_param (#418's strict grammar), resolved at request time: main imports this module."""
    import main

    return main._dry_run_param(request)


def _backfill_flags(body: BackfillAgeBody) -> list[str]:
    """The backfill child's option flags from the body (no DSN: that goes in its environment)."""
    flags: list[str] = []
    if body.wing:
        flags += ["--wing", body.wing]
    if body.skip_palace:
        flags.append("--skip-palace")
    if body.skip_entities:
        flags.append("--skip-entities")
    if body.restart:
        flags.append("--restart")
    return flags


# Shared run-state for the at-most-one-at-a-time backfill subprocess.
_backfill_state: dict[str, Any] = {"in_progress": False}
_backfill_lock = asyncio.Lock()


@router.post("/backfill-age")
async def backfill_age(
    request: Request,
    body: BackfillAgeBody = Body(default_factory=BackfillAgeBody),
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_dep),
):
    """Trigger AGE graph backfill from existing drawer rows.

    Runs `mempalace-backfill-age` (or `python -m mempalace.backfill_age`)
    as a background subprocess. Returns immediately with status; poll
    /backfill-age/status for progress.

    Body (all optional)::

        {
          "wing":          null,    // restrict to one wing
          "skip_palace":   false,   // skip Wing/Room/Drawer structure
          "skip_entities": false,   // skip per-drawer entity extraction
          "restart":       false    // clear checkpoint, start fresh
        }

    Requires MEMPALACE_BACKEND=postgres.

    ``?dry_run=true`` starts nothing, probes nothing and leaves the run state alone (Flow 1ab8da94): it answers
    whether a backfill would start or one is already running, whether a DSN is available (never the DSN), and the
    child's flags.
    """
    import main

    main._check_auth(x_api_key)
    dry_run = main._preview_flag(dry_run)
    if main._mp._config.backend != "postgres":
        raise HTTPException(status_code=503, detail="backfill-age requires postgres backend")
    if dry_run:
        dsn = os.environ.get("MEMPALACE_POSTGRES_DSN") or getattr(main._mp.MempalaceConfig(), "postgres_dsn", None)
        running = bool(_backfill_state["in_progress"])
        return {"dry_run": True, "would_start": not running and bool(dsn), "already_running": running,
                "dsn_available": bool(dsn), "flags": _backfill_flags(body)}

    async with _backfill_lock:
        if _backfill_state["in_progress"]:
            return {"status": "already_running", "started_at": _backfill_state.get("started_at")}

        dsn = os.environ.get("MEMPALACE_POSTGRES_DSN")
        if not dsn:
            cfg = main._mp.MempalaceConfig()
            dsn = cfg.postgres_dsn
        if not dsn:
            raise HTTPException(status_code=500, detail="no postgres DSN available")

        # palace-daemon#179 Option C: body fields (wing, skip_palace,
        # skip_entities, restart) already validated + wing-canonicalized
        # by BackfillAgeBody at parse time.
        # The DSN holds the database password, so it goes to the child in its
        # environment, never in argv: argv is readable by every local user
        # through /proc/<pid>/cmdline and ps. Otherwise the child's environment
        # is the daemon's, as it was before: it carries the deployment's libpq
        # and TLS settings (PGSSLMODE, a service, SSL_CERT_FILE, ...), and a
        # process of the same user can read it anyway. -I keeps PYTHON*
        # variables from steering the child's imports. A mempalace too old to
        # read the DSN from the environment gets a refusal, never the old --dsn
        # form. The probe gets the same environment without the DSN.
        child_env = {**os.environ, _BACKFILL_DSN_ENV: dsn}
        probe_env = {k: v for k, v in child_env.items() if k != _BACKFILL_DSN_ENV}
        if not await _backfill_takes_env_dsn(probe_env):
            raise HTTPException(
                status_code=503,
                detail="the installed mempalace cannot take the DSN from its environment; upgrade mempalace",
            )
        secrets = _dsn_secrets(dsn)
        cmd = [sys.executable, *_CHILD_PY_FLAGS, "-m", "mempalace.backfill_age", *_backfill_flags(body)]

        _backfill_state["in_progress"] = True
        _backfill_state["started_at"] = _time.monotonic()
        _backfill_state["output_lines"] = []

    async def _run_backfill():
        proc = None
        active_mines = getattr(request.app.state, "active_mines", None)
        try:
            # Same priority as every mine child: idle I/O class + nice 10 (main._low_priority;
            # PALACE_MINE_LOW_PRIORITY=0 turns it off), so a backfill does not compete with /search
            # for the disk. The environment is child_env above (the daemon's own plus the DSN), not
            # the mine children's allowlist: an allowlist here drops TLS settings (see #402).
            proc = await asyncio.create_subprocess_exec(
                *main._low_priority(cmd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=child_env,
            )
            # Track for lifespan shutdown cleanup (#136 problem B). Same set
            # the auto-mine + /mine paths use.
            if active_mines is not None:
                active_mines.add(proc)
            async for line in proc.stdout:
                # The child's output reaches /backfill-age/status; a driver error in it can quote the DSN.
                decoded = _redact(line.decode("utf-8", "replace").rstrip(), secrets)
                _backfill_state.setdefault("output_lines", []).append(decoded)
                if len(_backfill_state["output_lines"]) > 200:
                    _backfill_state["output_lines"] = _backfill_state["output_lines"][-100:]
            await proc.wait()
            _backfill_state["returncode"] = proc.returncode
        except Exception as e:
            _backfill_state["error"] = _redact(f"{type(e).__name__}: {e}", secrets)
        finally:
            if proc is not None and active_mines is not None:
                active_mines.discard(proc)
            _backfill_state["in_progress"] = False
            _backfill_state["finished_at"] = _time.monotonic()

    asyncio.create_task(_run_backfill())
    return {"status": "started", "command": " ".join(cmd[:4]) + " ..."}


# ── AGE edge-endpoint indexes (Cat 7b: hybrid/age-fused graph-walk latency) ──
#
# The hybrid candidate-merger (mempalace _graph_expand_from_seeds /
# _graph_expand_from_entities) and this daemon's /search/age-fused `_age_lookup`
# issue per-entity Cypher against the MENTIONS (6.69M rows) and RELATION (1.92M
# rows) edge tables. AGE only btree-indexes a label table's own `id`, never the
# `start_id` / `end_id` graphid columns the edge walks join on — so every
# per-entity lookup parallel-seq-scans the whole edge table (~5.8s cold for a
# hot entity, x N query entities). That is the entire reason hybrid p50 is ~3-5x
# vector/union (union skips the graph source). See scripts/age_graph_indexes.sql
# and docs/perf/2026-05-30-hybrid-graph-walk-latency.md for the profile.
#
# These indexes are what mempalace.backfill_age *should* create alongside the
# Drawer.id unique index (knowledge_graph_age._ensure_drawer_unique_index) but
# does not. Until that lands upstream, this operator-triggered route installs
# them on the live graph with CREATE INDEX CONCURRENTLY (no table lock against
# live reads — same online-safe posture as the backfill subprocess).

# The four edge-endpoint indexes the graph-walk paths need. CONCURRENTLY so the
# build never blocks live /search/hybrid or /search/age-fused reads.
_AGE_INDEX_DDL: tuple[tuple[str, str], ...] = (
    ("idx_mentions_end_id", 'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_mentions_end_id ON mempalace_kg."MENTIONS" (end_id)'),
    ("idx_mentions_start_id", 'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_mentions_start_id ON mempalace_kg."MENTIONS" (start_id)'),
    ("idx_relation_start_id", 'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_relation_start_id ON mempalace_kg."RELATION" (start_id)'),
    ("idx_relation_end_id", 'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_relation_end_id ON mempalace_kg."RELATION" (end_id)'),
)


def _existing_age_indexes(conn) -> set[str]:
    """Names of the *valid* edge-endpoint indexes present on mempalace_kg.*.

    Checks ``pg_index.indisvalid`` rather than the ``pg_indexes`` view: a
    ``CREATE INDEX CONCURRENTLY`` that fails partway (interrupted build, lock
    timeout, duplicate-key violation on a non-unique build's underlying scan)
    leaves an INVALID index in the catalog. ``pg_indexes`` lists it, but the
    planner cannot use it. If we treated that name as ``already_present`` we'd
    skip the rebuild and silently leave the latency bug unfixed. Filtering on
    ``indisvalid = true`` means an invalid index is reported as absent, so the
    route re-attempts it — the rebuild then fails with a clear "already exists"
    error that surfaces in the response, alerting the operator to DROP the
    invalid index first.
    """
    wanted = tuple(name for name, _ in _AGE_INDEX_DDL)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.relname "
            "FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_index i ON i.indexrelid = c.oid "
            "WHERE n.nspname = 'mempalace_kg' "
            "  AND c.relname = ANY(%s) "
            "  AND i.indisvalid",
            (list(wanted),),
        )
        return {r[0] for r in cur.fetchall()}


@router.post("/backfill-age/indexes")
async def backfill_age_indexes(
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_dep),
):
    """Ensure the AGE edge-endpoint indexes exist (Cat 7b graph-walk latency).

    Creates btree indexes on MENTIONS(start_id, end_id) and
    RELATION(start_id, end_id) with ``CREATE INDEX CONCURRENTLY IF NOT EXISTS``
    so the build never takes a table lock against live reads. Idempotent —
    indexes already present are skipped and reported as ``already_present``.

    These flip the per-entity graph-walk Cypher that ``/search/hybrid`` and
    ``/search/age-fused`` issue from a full parallel seq scan of the edge table
    (~5.8s cold for a hot entity on the 6.69M-row MENTIONS table) to a bounded
    bitmap index scan. The Entity side is already covered by the existing
    ``idx_entity_name`` GIN index.

    Returns ``{created: [...], already_present: [...], errors: {...}}``.

    Requires ``MEMPALACE_BACKEND=postgres``. CONCURRENTLY cannot run inside a
    transaction block, so each statement runs on an autocommit connection;
    a failure on one index does not roll back the others.

    ``?dry_run=true`` runs no DDL (Flow 1ab8da94): it reads the catalog as the build does and answers
    ``already_present`` and ``would_create``.
    """
    import main

    main._check_auth(x_api_key)
    dry_run = main._preview_flag(dry_run)
    if main._mp._config.backend != "postgres":
        raise HTTPException(status_code=503, detail="backfill-age/indexes requires postgres backend")

    dsn = os.environ.get("MEMPALACE_POSTGRES_DSN") or getattr(
        main._mp.MempalaceConfig(), "postgres_dsn", None
    )
    if not dsn:
        raise HTTPException(status_code=500, detail="no postgres DSN available")

    def _preview() -> dict:
        import psycopg2

        conn = None
        try:
            try:
                conn = psycopg2.connect(dsn, connect_timeout=5)
            except psycopg2.OperationalError as e:
                _record_db_error(e, secrets=_dsn_secrets(dsn))
                raise
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("LOAD 'age'")
                cur.execute('SET search_path = ag_catalog, "$user", public')
            present = _existing_age_indexes(conn)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return {"dry_run": True,
                "already_present": [n for n, _ in _AGE_INDEX_DDL if n in present],
                "would_create": [n for n, _ in _AGE_INDEX_DDL if n not in present]}

    if dry_run:
        return await asyncio.to_thread(_preview)

    def _run() -> dict:
        import psycopg2

        created: list[str] = []
        already: list[str] = []
        errors: dict[str, str] = {}
        # Initialize before connect so a failure setting autocommit (or any
        # step between connect and the inner try) still closes the connection
        # in the single finally — a nested try/finally would leak it.
        conn = None
        try:
            try:
                conn = psycopg2.connect(dsn, connect_timeout=5)
            except psycopg2.OperationalError as e:
                _record_db_error(e, secrets=_dsn_secrets(dsn))
                raise
            # CONCURRENTLY forbids an open transaction; autocommit each DDL.
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("LOAD 'age'")
                cur.execute('SET search_path = ag_catalog, "$user", public')
            present = _existing_age_indexes(conn)
            for name, ddl in _AGE_INDEX_DDL:
                if name in present:
                    already.append(name)
                    continue
                try:
                    with conn.cursor() as cur:
                        cur.execute(ddl)
                    created.append(name)
                except Exception as e:  # one bad index shouldn't sink the rest
                    errors[name] = f"{type(e).__name__}: {e}"
                    logging.getLogger("palace-daemon").warning(
                        "backfill-age/indexes: %s failed: %s", name, e
                    )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return {"created": created, "already_present": already, "errors": errors}

    result = await asyncio.to_thread(_run)
    if result["errors"] and not result["created"]:
        # Nothing built and at least one error — surface as a 500 so the
        # operator notices rather than reading a 200 that did nothing.
        raise HTTPException(status_code=500, detail={"msg": "all index builds failed", **result})
    return {"status": "ok", **result}


@router.get("/backfill-age/status")
async def backfill_age_status(
    x_api_key: str | None = Header(default=None),
    palace_viz_session: str | None = Cookie(default=None),
):
    """Poll backfill-age progress.

    Detects both daemon-spawned and externally-launched (parallel) workers
    by checking the checkpoint table and OS process list.
    """
    import main

    main._check_viz_auth(x_api_key, palace_viz_session)
    result = {
        "in_progress": _backfill_state["in_progress"],
    }
    if _backfill_state.get("started_at"):
        elapsed = _time.monotonic() - _backfill_state["started_at"]
        result["elapsed_seconds"] = round(elapsed, 1)
    if _backfill_state.get("output_lines"):
        result["recent_output"] = _backfill_state["output_lines"][-10:]
    if _backfill_state.get("returncode") is not None:
        result["returncode"] = _backfill_state["returncode"]
    if _backfill_state.get("error"):
        result["error"] = _backfill_state["error"]

    # Everything below blocks (a config read, a connect, two counts, an anti-join over every drawer, a
    # pgrep), so none of it runs on the event loop: it used to, and while it ran every other request
    # waited, /health and searches included (measured 2026-12-17 under backfill load: status 0.4-3.1 s,
    # a /health sent during it waited up to 3.8 s). The counts are cached; see _STATUS_COUNTS.
    dsn = None
    try:
        dsn = await _STATUS_LOOKUPS.run("dsn", _status_dsn, main._mp)
        if dsn:
            (checkpointed, total), counts_age = await _STATUS_COUNTS.get(
                dsn, lambda: asyncio.to_thread(_status_read_counts, dsn),
                ttl=bg_cache.env_seconds("PALACE_BACKFILL_STATUS_TTL_S", 30.0),
            )
            result["checkpointed_drawers"] = checkpointed
            result["total_drawers"] = total
            result["counts_age_s"] = round(counts_age, 1)
            if total > 0:
                result["progress_pct"] = round(100 * checkpointed / total, 1)
            # Drawers that exist in `mempalace_drawers` but have no `drawer`
            # row in `mempalace_kg_backfill_state`. Categorized by metadata
            # `filed_at` vs the run window: drawers ingested during or after
            # the backfill cursor snapshot are the dominant cause on a healthy
            # palace; a next run picks them up. Non-zero `pre_run_unmarked`
            # means rows the run could not mark — investigate daemon logs.
            # Its own cache, TTL and read (so not the same transaction snapshot as the counts): the
            # anti-join reads every drawer, and on a cold page cache it takes longer than a caller should
            # wait (16.6 s measured on 1.9M drawers). So a status call never waits for it: it answers with
            # what is cached, and while nothing is (the first refresh running, or the last one failed)
            # it leaves out the three breakdown fields and says so with `breakdown_pending: true`. A
            # cached breakdown past its TTL (up to three TTLs) is served with a refresh running behind it,
            # and then `breakdown_pending` is true too, beside the fields and their `breakdown_age_s`:
            # pending means a newer breakdown is being read (#411 r2). The
            # refresh runs behind the call with its own statement timeout; a failed one is cached for
            # PALACE_BACKFILL_BREAKDOWN_FAILURE_TTL_S (60 s), so callers do not start a new scan on every
            # request, and it is logged by class only, at most once per that interval.
            # PALACE_BACKFILL_BREAKDOWN_TTL_S=0 turns the breakdown off: no scan, no fields, no flag.
            breakdown_ttl = bg_cache.env_seconds("PALACE_BACKFILL_BREAKDOWN_TTL_S", 300.0)
            if breakdown_ttl > 0:
                # On a daemon thread, not the default executor: interpreter exit joins an executor thread,
                # so a scan that outlived the stop would hold the process (see stop_breakdown_scans).
                read = lambda: _on_daemon_thread(_status_read_breakdown, dsn, name="breakdown-scan")  # noqa: E731
                failure_ttl = bg_cache.env_seconds("PALACE_BACKFILL_BREAKDOWN_FAILURE_TTL_S", 60.0)
                try:
                    got = _STATUS_BREAKDOWN.peek(dsn, read, ttl=breakdown_ttl, failure_ttl=failure_ttl)
                except Exception:
                    got = None
                if got is None:
                    result["breakdown_pending"] = True
                else:
                    (unprocessed, reason_codes), breakdown_age = got
                    result["unprocessed_drawers"] = unprocessed
                    result["unprocessed_reason_codes"] = reason_codes
                    result["breakdown_age_s"] = round(breakdown_age, 1)
                    result["breakdown_pending"] = _STATUS_BREAKDOWN.refreshing(dsn)

            # Not cached: an external worker starting or stopping should show at the next poll. So
            # `workers` is sampled now while the counts above are up to `counts_age_s` old.
            workers = await _STATUS_LOOKUPS.run("workers", _status_workers)
            if workers > 0:
                result["in_progress"] = True
                result["workers"] = workers
    except Exception as exc:
        # Before a DSN is known there is nothing to replace, and the failure (say, the config lookup)
        # could still quote one: log the class only. Callers that joined one failed read share its
        # exception, so it is logged once, not once per caller.
        if _STATUS_REPORTED.first(exc):
            message = _redact(str(exc), _dsn_secrets(dsn)) if dsn else type(exc).__name__
            logging.getLogger("palace-daemon").warning("backfill-age/status enrichment failed: %s", message)

    return result


# ── /backfill-age/status: blocking work off the event loop, behind a cache ────
#
# The counts change slowly and the anti-join reads every drawer (1.9M rows), so a poller must not pay
# for them on every request. The counts are kept PALACE_BACKFILL_STATUS_TTL_S (30 s); 0 means no cache.
# The unprocessed breakdown is kept PALACE_BACKFILL_BREAKDOWN_TTL_S (300 s) and is never waited for (see
# the handler); 0 turns it off. Its scan has its own statement timeout, PALACE_BACKFILL_BREAKDOWN_TIMEOUT_S
# (60 s). The freshness, single-flight, bound and failure rules are bg_cache's. A counts failure's text
# can quote the DSN, so that cache logs it through the same redaction as the handler; the breakdown's is
# logged by class only.


def _redact_for_dsn(dsn, exc: BaseException) -> str:
    return _redact(str(exc), _dsn_secrets(dsn)) if dsn else type(exc).__name__


_STATUS_COUNTS = bg_cache.TtlCache("backfill-age/status counts refresh", _redact_for_dsn)
_STATUS_BREAKDOWN = bg_cache.TtlCache("backfill-age/status breakdown refresh", bg_cache.class_only)
# The DSN lookup and pgrep: single-flight, never cached. Their failures are logged by class only.
_STATUS_LOOKUPS = bg_cache.SingleFlight("backfill-age/status lookup")
# The handler's own failure line, once per shared failure.
_STATUS_REPORTED = bg_cache.ReportOnce()


def _status_dsn(mp) -> "str | None":
    """The DSN the status reads with (a config read, so it runs in a worker thread)."""
    return os.environ.get("MEMPALACE_POSTGRES_DSN") or getattr(mp.MempalaceConfig(), "postgres_dsn", None)


def _status_connect(dsn: str, connect_timeout: int = 5):
    import psycopg2

    # #110: record OperationalError on connect before the caller's except swallows it for graceful
    # degradation.
    try:
        return psycopg2.connect(dsn, connect_timeout=connect_timeout)
    except psycopg2.OperationalError as e:
        # The preview kept for /health quotes the error, which can quote the DSN: replace it there too.
        _record_db_error(e, secrets=_dsn_secrets(dsn))
        raise


def _close(conn) -> None:
    close = getattr(conn, "close", None)
    if callable(close):
        close()


def _status_read_counts(dsn: str) -> "tuple[int, int]":
    """(checkpointed, total), in a worker thread. Raises on any failure."""
    conn = _status_connect(dsn)
    try:
        # `with conn` scopes a transaction; it does not close the connection, so that is done below.
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SET LOCAL statement_timeout = '5s'; "
                    "SELECT COUNT(*) FROM mempalace_kg_backfill_state WHERE phase = 'drawer'"
                )
                checkpointed = cur.fetchone()[0]
            with conn.cursor() as cur:
                cur.execute(
                    "SET LOCAL statement_timeout = '5s'; "
                    "SELECT COUNT(*) FROM mempalace_drawers"
                )
                total = cur.fetchone()[0]
    finally:
        _close(conn)
    return checkpointed, total


def _status_read_breakdown(dsn: str) -> "tuple[int, dict[str, int]]":
    """The unprocessed breakdown, in a worker thread. Raises on any failure.

    The scan holds a slot in ``_STATUS_SCANS`` from before its connect until its connection is closed, so a
    stop sees it the whole time (see :class:`_Scans`)."""
    timeout_s = bg_cache.env_seconds("PALACE_BACKFILL_BREAKDOWN_TIMEOUT_S", 60.0)
    slot = _STATUS_SCANS.open(key=dsn)
    if slot is None:
        raise RuntimeError("the daemon is stopping")
    try:
        conn = _status_connect(dsn, connect_timeout=BREAKDOWN_CONNECT_TIMEOUT_S)
        try:
            # Nothing between this check and the statement waits on the server: a stop that begins before it
            # keeps the statement from being sent, and one that begins after it cancels the statement.
            if not _STATUS_SCANS.start(slot, conn):
                raise RuntimeError("the daemon is stopping")
            with conn:
                return _backfill_unprocessed_breakdown(conn, timeout_s=timeout_s)
        finally:
            _close(conn)
    finally:
        _STATUS_SCANS.close(slot)


async def _on_daemon_thread(fn, *args, name: str):
    """``fn(*args)`` on a new daemon thread; its result or exception, awaited. Interpreter exit never joins a
    daemon thread, so a call that is still running when the daemon stops cannot hold the process. If the
    awaiting task is cancelled, the call runs on and its result is dropped."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(ok: bool, value) -> None:
        if not future.done():
            (future.set_result if ok else future.set_exception)(value)

    def run() -> None:
        outcome = (False, RuntimeError(f"{name}: the thread ended without a result"))
        try:
            outcome = (True, fn(*args))
        except Exception as exc:  # noqa: BLE001 -- handed to the awaiting task, which raises it
            outcome = (False, exc)
        finally:
            try:
                loop.call_soon_threadsafe(settle, *outcome)
            except RuntimeError:  # the loop is closed (the daemon is exiting): nobody waits for this result
                pass

    threading.Thread(target=run, name=name, daemon=True).start()
    return await future


class ScanStillRunning(RuntimeError):
    """A breakdown scan of this database is still open. Its refresh was cancelled while its daemon thread ran
    on (the bg_cache key is then free), so a second scan of the same database must not start beside it."""


class _Scans:
    """The breakdown scans in flight, so the lifespan shutdown can stop them inside systemd's TimeoutStopSec.

    A scan holds a slot from before its connect (:meth:`open`) until its connection is closed (:meth:`close`).
    The slot is "connecting" until the scan is about to send its statement; :meth:`start` then marks it
    "running", under the same lock as :meth:`stop`, and refuses once a stop has begun. So when a stop begins,
    every scan is either not yet running, and never sends its statement, or running, and is cancelled.

    PostgreSQL cancels only a statement that is running when the cancel arrives. A scan marked running may
    not have reached the server yet, so the stop sends the cancel again every ``CANCEL_RESEND_S`` until the
    scan is gone (:func:`stop_breakdown_scans`). A cancelled scan ends with QueryCanceledError, which the
    breakdown cache's negative TTL takes like any failure.

    One scan per database (#411 r2): a slot opened with a key (the DSN) is refused with
    :class:`ScanStillRunning` while another slot with that key is open. The cache's single-flight frees a key
    when its refresh task ends, and a cancelled task ends while its thread runs on; this holds the exclusion
    until the scan itself has closed its connection. The refusal is a failed refresh, held off for the failure
    TTL like any other."""

    def __init__(self):
        self._lock = threading.Lock()
        self._slots: dict = {}  # slot -> ("connecting", None) or ("running", conn)
        self._keys: dict = {}  # slot -> the key it was opened with (one open slot per key)
        self._next = 0
        self._stopping = False

    def open(self, key=None) -> int | None:
        """A slot for a scan about to connect, or None when a stop has begun (the scan must not start). Raises
        :class:`ScanStillRunning` when ``key`` is given and a slot with that key is still open."""
        with self._lock:
            if self._stopping:
                return None
            if key is not None and key in self._keys.values():
                raise ScanStillRunning("a breakdown scan of this database is still running")
            self._next += 1
            self._slots[self._next] = ("connecting", None)
            if key is not None:
                self._keys[self._next] = key
            return self._next

    def start(self, slot: int, conn) -> bool:
        """Just before the scan sends its statement: mark it running. False when a stop has begun: the
        statement must not be sent."""
        with self._lock:
            if self._stopping or slot not in self._slots:
                return False
            self._slots[slot] = ("running", conn)
            return True

    def close(self, slot: int) -> None:
        with self._lock:
            self._slots.pop(slot, None)
            self._keys.pop(slot, None)

    def stop(self) -> None:
        """From now on no scan starts its statement, and no new scan opens a slot."""
        with self._lock:
            self._stopping = True

    def cancel_running(self) -> int:
        """Send a cancel for every running scan; return how many were sent. Never raises: a connection that
        already finished or closed has nothing to cancel."""
        with self._lock:
            conns = [conn for state, conn in self._slots.values() if state == "running"]
        sent = 0
        for conn in conns:
            cancel = getattr(conn, "cancel", None)
            if not callable(cancel):
                continue
            try:
                cancel()
                sent += 1
            except Exception:  # closed in the meantime (InterfaceError), or the request failed: nothing to stop
                pass
        return sent

    def counts(self) -> dict[str, int]:
        with self._lock:
            states = [state for state, _ in self._slots.values()]
        return {"connecting": states.count("connecting"), "running": states.count("running")}

    def __len__(self) -> int:
        with self._lock:
            return len(self._slots)

    def clear(self) -> None:
        with self._lock:
            self._slots.clear()
            self._keys.clear()
            self._stopping = False


_STATUS_SCANS = _Scans()
STOP_SCANS_DEADLINE_S = 3.0
CANCEL_RESEND_S = 0.2
# The breakdown's connect gives up inside the stop's deadline, so a stop rarely has to leave one behind. libpq
# takes 2 s as its least and applies it per address tried; a connect that outlasts the stop still cannot hold
# the exit, because the scan runs on a daemon thread.
BREAKDOWN_CONNECT_TIMEOUT_S = 2


async def stop_breakdown_scans(deadline_s: float = STOP_SCANS_DEADLINE_S) -> bool:
    """For the lifespan shutdown: stop the breakdown scans and wait, at most ``deadline_s``, until none is
    left, a scan still connecting included. True when none is left; False (and a warning) when the deadline
    passed first. Never raises.

    No scan sends its statement once this has begun; a running one is cancelled, and the cancel is sent again
    every ``CANCEL_RESEND_S`` until the scan is gone or the deadline passes. The cancels go out on a daemon
    thread: a cancel opens its own connection to the server, and a server that does not answer must not hold
    the stop. A scan left behind runs on a daemon thread too, so it cannot hold the exit either."""
    _STATUS_SCANS.stop()
    if not len(_STATUS_SCANS):
        return True
    deadline = _time.monotonic() + deadline_s
    threading.Thread(target=_cancel_until_gone, args=(deadline,), name="breakdown-cancel", daemon=True).start()
    while len(_STATUS_SCANS):
        if _time.monotonic() >= deadline:
            left = _STATUS_SCANS.counts()
            logging.getLogger("palace-daemon").warning(
                "backfill-age/status: breakdown scans still in flight after %.1f s of shutdown "
                "(%d connecting, %d running); they run on daemon threads, so the exit does not wait for them",
                deadline_s, left["connecting"], left["running"])
            return False
        await asyncio.sleep(0.05)
    return True


def _cancel_until_gone(deadline: float) -> None:
    while len(_STATUS_SCANS) and _time.monotonic() < deadline:
        _STATUS_SCANS.cancel_running()
        _time.sleep(CANCEL_RESEND_S)


def _status_workers() -> int:
    """Backfill workers on this host, launched by the daemon or by hand (a pgrep, in a worker thread)."""
    import subprocess as _sp

    proc = _sp.run(
        ["pgrep", "-fc", "mempalace.backfill_age"],
        capture_output=True, text=True, timeout=3,
    )
    return int(proc.stdout.strip()) if proc.returncode == 0 else 0


def _backfill_unprocessed_breakdown(conn, timeout_s: float = 10.0) -> tuple[int, dict[str, int]]:
    """Bucket drawers missing from the AGE backfill checkpoint by why.

    Buckets keyed off the drawer's `metadata->>'filed_at'` versus the
    backfill run window (min/max `completed_at` for `phase='drawer'`):

    - `added_during_run`: filed inside the run window — the streaming
      cursor snapshot pre-dated them.
    - `added_after_run`: filed after the last checkpoint mark — a fresh
      backfill run will pick them up.
    - `pre_run_unmarked`: filed before the run started yet never marked —
      either errored (rolled back during processing) or a partial run.
    - `no_filed_at`: metadata lacks `filed_at`; can't be bucketed.

    Returns (total_unprocessed, reason_codes). All-zero codes are omitted.
    Empty checkpoint table -> all rows are `pre_run_unmarked`.

    ``timeout_s`` is the statement timeout (whole milliseconds, at least 1).
    """
    timeout_ms = max(1, int(timeout_s * 1000))
    with conn.cursor() as cur:
        cur.execute(
            f"SET LOCAL statement_timeout = '{timeout_ms}ms'; "
            "WITH win AS ("
            "  SELECT MIN(completed_at) AS run_start, MAX(completed_at) AS run_end "
            "  FROM mempalace_kg_backfill_state WHERE phase = 'drawer'"
            "), gap AS ("
            "  SELECT (d.metadata->>'filed_at')::timestamptz AS filed_at "
            "  FROM mempalace_drawers d "
            "  LEFT JOIN mempalace_kg_backfill_state s "
            "    ON s.phase = 'drawer' AND s.key = d.id "
            "  WHERE s.key IS NULL"
            ") "
            "SELECT "
            "  COUNT(*) AS total, "
            "  COUNT(*) FILTER (WHERE filed_at IS NULL) AS no_filed_at, "
            "  COUNT(*) FILTER (WHERE filed_at IS NOT NULL AND filed_at < (SELECT run_start FROM win)) AS pre_run_unmarked, "
            "  COUNT(*) FILTER (WHERE filed_at IS NOT NULL "
            "                   AND filed_at >= (SELECT run_start FROM win) "
            "                   AND filed_at <= (SELECT run_end FROM win)) AS added_during_run, "
            "  COUNT(*) FILTER (WHERE filed_at IS NOT NULL AND filed_at > (SELECT run_end FROM win)) AS added_after_run "
            "FROM gap"
        )
        row = cur.fetchone()
    total, no_filed_at, pre_run, during_run, after_run = row
    codes: dict[str, int] = {
        "added_during_run": during_run,
        "added_after_run": after_run,
        "pre_run_unmarked": pre_run,
        "no_filed_at": no_filed_at,
    }
    return total, {k: v for k, v in codes.items() if v}
