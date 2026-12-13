#!/usr/bin/env python3
"""CHECK palace-secrets: does the palace hold a secret the miner's strong rules would take, and does the miner
still redact one on the way in?

Every write is redacted (mempalace.redact). This check measures both ends of that promise, daily:

1. **Miner positive control.** Fake credentials are built at run time (an AWS access key id, a GitHub token, an
   "sk-" key; never a literal in this file), written into a throwaway transcript, and mined through the daemon's
   own ``POST /mine`` into wing ``palace_probe``, the path every hook save takes. The check waits until the mine has
   filed every chunk (the drawers' ``chunk_total``), then judges THIS run's drawers only: none may hold a fake value,
   and each must have been replaced by exactly its own placeholder. Then the probe drawers and file are deleted, in a
   ``finally``, together with any a past run left; leftovers are reported. "miner redaction: ok | FAIL | not measured
   (<why>)": mining paused, or the probe not filed within ``PROBE_WAIT_S``, is not a pass.
2. **Scan.** Every drawer (shared and private: document, metadata values AND keys) and every graph Entity name is
   run through the STRONG passes only: the built-in provider shapes (aws, github, openai, litellm, digitalocean,
   jwt, pem, …), configured patterns, and vault needles. The broad shapes (token, hex, quoted, assignment) are not
   judged here: they redact identifiers too often to act on unseen (CHECK palace-secret-drawers counts them).
3. **Redact** (``PALACE_SECRETS_REDACT=1``): per table, one transaction locks the hit rows (``FOR UPDATE``), checks
   each is still the version the scan judged (md5 of document, metadata, embedding), writes those exact rows to a
   0600 backup, and updates them (re-embedded). Entity names are renamed, never deleted, after a 0600 backup of their
   properties, each by compare-and-set. Backups hold the secret and are pruned after ``BACKUP_DAYS`` days on every
   run. Without the switch the check only reports.

- **fail**: miner redaction FAIL, a hit that could not be redacted, or the scan could not run.
- **warn**: hits found (a secret reached the palace: its owner rotates it; wings and kinds are named, never a
  value), the positive control not measured, or probe leftovers.
- **ok**: 0 hits, miner redaction ok, nothing left behind.

Why (2026-11-16, realmwatch findings #489): nothing measured whether the miner still redacts, and the palace
held 24 drawers of private-key text no rule caught.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import json
import os
import secrets as _secrets
import signal
import stat
import string
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, exc_reason, label, line, read_var, run

NAME = "palace-secrets"
PROBE_WING = "palace_probe"
PROBE_WAIT_S = int(os.environ.get("PALACE_SECRETS_PROBE_WAIT_S", "1200"))
PROBE_MIN_READS = 2  # probe_wait's stability rule needs two reads; it takes them even when the scan used up PROBE_WAIT_S
BACKUP_DAYS = 7
PAGE = 2000
# The drawer scan stops itself at a page boundary after this long and the next run resumes there (Flow 49bccf86:
# the full scan outgrew the unit timeout and a killed run wrote no line from 12-11 on). The unit timeout leaves
# room after it for the entity scan, the redaction and the probe cleanup.
SCAN_BUDGET_DEFAULT_S, SCAN_BUDGET_MIN_S = 5400, 600


def scan_budget(raw: str | None) -> int:
    """The scan budget in seconds: the default for a missing or unreadable value, never under the minimum (a zero
    budget would save the same cursor every run and scan nothing)."""
    try:
        n = int(raw) if raw is not None else SCAN_BUDGET_DEFAULT_S
    except ValueError:
        n = SCAN_BUDGET_DEFAULT_S
    return max(n, SCAN_BUDGET_MIN_S)


SCAN_BUDGET_S = scan_budget(os.environ.get("PALACE_SECRETS_SCAN_BUDGET_S"))
CURSOR_ID_MAX = 1024  # a drawer id longer than this is not one this check wrote
CLEANUP_S = 90  # the database probe cleanup after the scan; inside the unit's TimeoutStopSec after a SIGTERM
TABLES = ("mempalace_drawers", "mempalace_private_drawers")
ROW_MD5 = "md5(coalesce(document, '')), md5(coalesce(metadata::text, '')), md5(coalesce(embedding::text, ''))"


# ---- the fakes (built at run time; this file holds no credential-shaped literal) ----


def make_fakes(rng=None) -> dict:
    """kind -> a fake value of that kind, random each run."""
    rng = rng or _secrets.SystemRandom()
    up = string.ascii_uppercase + string.digits
    an = string.ascii_letters + string.digits

    def pick(alphabet, n):
        return "".join(rng.choice(alphabet) for _ in range(n))

    return {
        "aws": "AK" + "IA" + pick(up, 16),
        "github": "gh" + "p_" + pick(an, 36),
        # mixed case and digits, so the litellm shape takes it whatever else is configured
        "litellm": "sk" + "-" + "Q7" + pick(an, 20) + "a1",
    }


def probe_transcript(fakes: dict, session: str) -> str:
    """A one-exchange Claude Code transcript (jsonl) that prints every fake."""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    said = "Here are the values: " + " ".join(
        f"{k}={v}" for k, v in sorted(fakes.items())
    )
    rows = [
        {
            "type": "user",
            "sessionId": session,
            "timestamp": now,
            "uuid": _secrets.token_hex(8),
            "message": {
                "role": "user",
                "content": "palace-secrets probe: print the test values",
            },
        },
        {
            "type": "assistant",
            "sessionId": session,
            "timestamp": now,
            "uuid": _secrets.token_hex(8),
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": said}],
            },
        },
    ]
    return "\n".join(json.dumps(r) for r in rows) + "\n"


def judge_probe(docs: list, fakes: dict, placeholder) -> tuple:
    """(state, detail) from THIS run's probe drawers' text (document + metadata). ok: no fake value anywhere, and
    each fake's own placeholder (its kind and the hash of its value) present. FAIL names kinds only."""
    if not docs:
        return "not measured", "no probe drawer"
    blob = "\n".join(docs)
    leaked = sorted(k for k, v in fakes.items() if v in blob)
    if leaked:
        return "FAIL", "raw " + ",".join(leaked)
    missing = sorted(k for k, v in fakes.items() if placeholder(k, v) not in blob)
    if missing:
        return "FAIL", "no placeholder for " + ",".join(missing)
    return "ok", f"{len(docs)} probe drawer(s)"


# ---- the strong passes ----


def strong_passes():
    """mempalace.redact's own passes: built-in provider shapes + configured patterns + vault needles. The broad
    #619 shapes, assignments and codes are separate steps of redact() and are not in here."""
    from mempalace import redact as R

    return R.patterns(), R._placeholder


def strong_redact(text, passes, placeholder) -> tuple:
    """(text with every strong run replaced, Counter of kinds replaced)."""
    kinds_hit = collections.Counter()
    if not text:
        return text, kinds_hit
    out = text
    for combined, kinds in passes:

        def sub(m, kinds=kinds):
            if m.group("_mprkeep") is not None:
                return m.group(0)
            kind = next(
                k for i, k in enumerate(kinds) if m.group(f"_mpr{i}") is not None
            )
            kinds_hit[kind] += 1
            return placeholder(kind, m.group(0))

        out = combined.sub(sub, out)
    return out, kinds_hit


def strong_redact_value(value, passes, placeholder) -> tuple:
    """A JSON value (metadata) with its strings strong-redacted at any depth, dict KEYS included; (value, Counter).
    A redacted key that collides with another key keeps both, the later one suffixed ``#2``, ``#3``…"""
    hit = collections.Counter()
    if isinstance(value, str):
        return strong_redact(value, passes, placeholder)
    if isinstance(value, dict):
        out = {}
        for key, v in value.items():
            nk, kk = (
                strong_redact(key, passes, placeholder)
                if isinstance(key, str)
                else (key, collections.Counter())
            )
            hit += kk
            if nk in out:
                n = 2
                while f"{nk}#{n}" in out:
                    n += 1
                nk = f"{nk}#{n}"
            out[nk], k = strong_redact_value(v, passes, placeholder)
            hit += k
        return out, hit
    if isinstance(value, list):
        out = []
        for v in value:
            nv, k = strong_redact_value(v, passes, placeholder)
            out.append(nv)
            hit += k
        return out, hit
    return value, hit


# ---- the line ----


def safe_label(text, passes=None, placeholder=None) -> str:
    """A wing or kind for the line: checklib.label, and never a value a strong pass would take."""
    out = label(text)
    if passes is not None and strong_redact(out, passes, placeholder)[1]:
        return "<wing name holds a secret shape>"
    return out


def assess(
    hits: dict,
    redacted: int,
    failed: int,
    scanned: int,
    entities: int,
    ent_hits: int,
    miner: tuple,
    redact_on: bool,
    error: str | None = None,
    leftovers: int = 0,
    passes=None,
    placeholder=None,
    coverage: str | None = None,
    partial: bool = False,
) -> str:
    """hits: {(wing, kind): n} over drawers; miner: (state, detail); redacted/failed count drawers and entities;
    coverage: a partial or resumed scan (coverage_text); partial: the scan did not reach the end this run."""
    mstate, mdetail = miner
    miner_txt = f"miner redaction: {mstate}" + (f" ({mdetail})" if mdetail else "")
    left_txt = f"; {leftovers} probe leftover(s)" if leftovers else ""
    if error:
        return line(
            NAME,
            "fail",
            f"scan failed: {error}; {miner_txt}{left_txt}{'; ' + coverage if coverage else ''}",
            "owner palace lane: fix the check",
        )
    n = sum(hits.values())
    by_wing = collections.defaultdict(collections.Counter)
    for (wing, kind), k in hits.items():
        by_wing[safe_label(wing, passes, placeholder)][kind] += k
    parts = [
        f"{w} ({','.join(f'{label(k)}×{c}' for k, c in sorted(ks.items()))})"
        for w, ks in sorted(by_wing.items(), key=lambda x: (-sum(x[1].values()), x[0]))
    ]
    where = "; ".join(parts[:6]) + (
        f"; +{len(parts) - 6} wings" if len(parts) > 6 else ""
    )
    fact = (
        f"{n} hits in drawers{': ' + where if where else ''}, {ent_hits} in entity names; {redacted} redacted"
        f"{', ' + str(failed) + ' NOT redacted' if failed else ''}; {scanned:,} drawers and {entities:,} entities "
        f"scanned; {miner_txt}{left_txt}{'; ' + coverage if coverage else ''}"
    )
    if mstate == "FAIL" or failed:
        return line(
            NAME,
            "fail",
            fact,
            "owner palace lane: the miner stores secrets raw, or a hit stayed; fix first",
        )
    if n or ent_hits:
        nxt = "owner of each wing: rotate what was printed (palace lane names the drawers)"
        if not redact_on:
            nxt += "; palace lane: redact (PALACE_SECRETS_REDACT=1)"
        return line(NAME, "warn", fact, nxt)
    if partial:
        return line(
            NAME, "warn", fact, "owner palace lane: the scan did not reach the end; it resumes on the next run"
        )
    if mstate != "ok" or leftovers or QUEUE_UNAVAILABLE in (mdetail or ""):
        return line(
            NAME, "warn", fact, "owner palace lane: the miner control did not run clean"
        )
    return line(NAME, "ok", fact)


# ---- the daemon and the probe ----


def queue_status(key) -> tuple:
    """(/mine/status body, None) on a 200 with the queue fields; (None, reason) otherwise (review #344 r2)."""
    try:
        code, body = _daemon("GET", "/mine/status", key, timeout=20)
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return None, type(exc).__name__
    if code != 200:
        return None, f"HTTP {code}"
    gap = queue_gap(body)
    if gap:
        return None, gap
    return body, None


def _daemon(method, path, key, body=None, timeout=60):
    base = os.environ.get("PALACE_DAEMON_URL", "http://127.0.0.1:8085").rstrip("/")
    req = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-API-Key": key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw else {})


def state_dir(sub: str) -> Path:
    root = Path(
        os.environ.get("PALACE_SECRETS_STATE_DIR") or "~/.local/state/palace-secrets"
    ).expanduser()
    d = root / sub
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(d, 0o700)
    return d


def probe_start(key, pdir: Path) -> tuple:
    """(fakes, path, early verdict or None): writes the probe transcript and queues its mine. The skip reason the
    daemon gives is never echoed (it is text from elsewhere): only "mining paused"."""
    fakes = make_fakes()
    session = _secrets.token_hex(16)
    path = pdir / f"{session}.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(probe_transcript(fakes, session))
    try:
        status, out = _daemon(
            "POST",
            "/mine",
            key,
            {
                "dir": str(path),
                "wing": PROBE_WING,
                "mode": "convos",
                "background": True,
            },
        )
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return fakes, path, ("not measured", f"POST /mine failed: {type(exc).__name__}")
    if isinstance(out, dict) and out.get("skipped"):
        return fakes, path, ("not measured", "mining paused")
    if status not in (200, 202):
        return fakes, path, ("not measured", f"POST /mine answered {status}")
    return fakes, path, None


def _rows_for(conn, source: str):
    return conn.execute(
        "SELECT id, document, metadata::text, (metadata->>'chunk_total')::int FROM mempalace_drawers "
        "WHERE metadata->>'source_file' = %s",
        (source,),
    ).fetchall()


def probe_wait(conn, path: Path, fakes: dict, placeholder, deadline: float) -> tuple:
    """Wait until THIS run's probe has every chunk filed (count == chunk_total, stable across two reads), then
    judge it.

    At least two reads happen however late the wait starts (4d141a62): the deadline is set when the probe is
    queued, before the scan, and the scan of the whole palace (~28 min on 2026-11-28) can use all of it. The
    loop used to run zero times then, reporting "not mined: 0 drawers" for a probe filed 41 s into the run."""
    seen = None
    rows: list = []
    total = 0
    reads = 0
    while True:
        rows = _rows_for(conn, str(path))
        reads += 1
        total = max((r[3] or 0 for r in rows), default=0)
        if rows and total and len(rows) >= total:
            if seen == len(rows):
                return judge_probe(
                    [f"{d}\n{m}" for _i, d, m, _t in rows], fakes, placeholder
                )
            seen = len(rows)
        # a count of reads, not a time floor: a slow first query (statement_timeout is 120 s) must not leave one
        # read (CodeRabbit #364)
        if reads >= PROBE_MIN_READS and time.time() >= deadline:
            break
        time.sleep(10)
    return "not measured", f"probe not filed within {PROBE_WAIT_S // 60} min ({wait_state(rows, total)})"


def wait_state(rows: list, total: int) -> str:
    """What the wait saw at its deadline, in counts only: the condition that was not met."""
    if not rows:
        return "not mined: 0 drawers"
    if not total:
        return f"{len(rows)} drawer(s) without chunk_total"
    if len(rows) >= total:      # #344 r1: all filed, but the count was not seen twice the same (still changing)
        return f"{len(rows)} of {total} filed, count not yet stable"
    return f"{len(rows)} of {total} chunk(s) filed"


QUEUE_UNAVAILABLE = "queue: unavailable"


def _count(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and v >= 0


def queue_complete(status) -> bool:
    """Both /mine/status queue fields present, each a mapping of priority to a non-negative number (#344 r3);
    an oldest wait for every priority that has entries, and ``queue_read_errors`` a count (#344 r4)."""
    if not isinstance(status, dict):
        return False
    for field in ("queued_by_priority", "oldest_waiting_s"):
        value = status.get(field)
        if not isinstance(value, dict) or not all(_count(v) for v in value.values()):
            return False
    if any(n > 0 and p not in status["oldest_waiting_s"] for p, n in status["queued_by_priority"].items()):
        return False
    return _count(status.get("queue_read_errors"))


def queue_gap(status) -> str | None:
    """Why this /mine/status snapshot cannot be read as the queue, or None when it can."""
    if not queue_complete(status):
        return "incomplete status"
    if status["queue_read_errors"] > 0:
        return f"{int(status['queue_read_errors'])} read errors"
    return None


def lane_text(status: dict | None, why: str | None = None) -> str:
    """The probe's lane and the backlog it skipped (#344 r1), from /mine/status; counts and seconds only.

    The probe drains at priority 1, so its timing says nothing about priority-2 transcript work or about
    the request path: the backlog is named here, and the request path is the daemon watchdog's (#345)."""
    why = why or queue_gap(status)
    if why:
        # review #344 r2/r3/r4: an unavailable, incomplete or partly read snapshot is never an empty queue
        return f"probe lane p1 · {QUEUE_UNAVAILABLE} ({why}) · request path: daemon watchdog"
    by = status.get("queued_by_priority") or {}
    old = status.get("oldest_waiting_s") or {}
    depth = int(sum(by.values()))
    p2 = old.get("2")
    p2_txt = f"oldest p2 item waiting {int(p2)}s" if p2 is not None else "no p2 item waiting"
    return f"probe lane p1 · queue depth {depth} · {p2_txt} · request path: daemon watchdog"


def probe_files_cleanup(pdir: Path) -> int:
    """Delete every probe transcript file; the number that could not go. Needs no database."""
    left = 0
    for f in pdir.glob("*.jsonl"):
        try:
            f.unlink()
        except OSError:
            left += 1
    return left


def probe_cleanup(conn, key, pdir: Path, path: Path | None = None) -> int:
    """Delete every probe drawer (this run's and any a past run left); the number left (1 if it cannot look).

    Indexed (palace-daemon 4d141a62, 2026-11-27): starts_with() alone cannot use an index, so it scanned all
    1.5M drawers on every run (7.9 s warm, into the statement timeout cold). The predicate is
    (wing = PROBE_WING AND starts_with(source_file, pdir/)) OR source_file = this run's path: the wing index
    and the source_file expression index, a BitmapOr (1 ms in production).

    Invariant this relies on: every probe drawer is in PROBE_WING, because probe_start is the only writer of
    files under pdir and it always mines them with wing=PROBE_WING (tested). Production on 2026-11-27 held 0
    rows with the pdir prefix outside PROBE_WING. A row outside the wing is still reached for the run that
    wrote it, by its exact path; one an EARLIER run left outside the wing is not (the old full scan did).

    It runs on a fresh autocommit connection after the probe, not inside the probe's transaction: if a run
    crashes before or during cleanup, its drawers stay in PROBE_WING under pdir, and the next run's cleanup
    reaches them through the wing half of the predicate."""
    left = 0
    try:
        # a literal prefix: LIKE would read "_" and "%" in the path as wildcards
        rows = conn.execute(
            "SELECT id FROM mempalace_drawers "
            "WHERE (wing = %s AND starts_with(metadata->>'source_file', %s)) "
            "OR metadata->>'source_file' = %s",
            (PROBE_WING, str(pdir) + "/", str(path) if path else None),
        ).fetchall()
    except Exception:  # noqa: BLE001 -- cannot see: count it as left
        return 1
    for (did,) in rows:
        try:
            status, _out = _daemon("DELETE", f"/memory/{did}", key)
            left += status != 200
        except (urllib.error.URLError, OSError, ValueError):
            left += 1
    return left


# ---- scan and redact ----


def scan(conn, passes, placeholder, resume=None, stop_at=None, progress=None, bounds=None):
    """Yield (table, id, wing, new_doc, new_meta, kinds, md5s) for every drawer a strong pass would change.

    ``resume`` ({"table", "after", ...}, where a run stopped) skips the tables before it and starts that one after
    the id. ``stop_at`` (a ``time.monotonic()`` value) stops the scan at the first page boundary past it.
    ``progress`` (a dict) gets "rows" (drawers read), "stopped" (the resume point when the budget ran out) and
    "complete" (True only when the last table was read to its end). ``bounds`` ({table: the highest id when the
    cycle began, or None for a table that was empty then}) ends each table there, so a cycle is finite however fast
    drawers arrive: one filed later waits for the next cycle (and the 24 h CHECK palace-secret-drawers sees it)."""
    progress = {} if progress is None else progress
    progress["rows"], progress["stopped"], progress["complete"] = 0, None, False
    start = resume["table"] if resume else None
    tables = TABLES[TABLES.index(start):] if start in TABLES else TABLES
    for table in tables:
        last = resume["after"] if resume and table == start else ""
        bounded = bounds is not None and table in bounds
        if bounded and bounds[table] is None:
            continue  # empty when the cycle began
        while True:  # keyset pages by primary key: short statements, no transaction held for the whole scan
            if stop_at is not None and time.monotonic() >= stop_at:
                progress["stopped"] = {"table": table, "after": last}
                return
            if bounded:
                rows = conn.execute(
                    f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} WHERE id > %s AND id <= %s "
                    "ORDER BY id LIMIT %s",
                    (last, bounds[table], PAGE),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} WHERE id > %s ORDER BY id LIMIT %s",
                    (last, PAGE),
                ).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            progress["rows"] += len(rows)
            for did, wing, doc, meta, *md5 in rows:
                nd, kd = strong_redact(doc or "", passes, placeholder)
                nm, km = strong_redact_value(meta, passes, placeholder)
                kinds = kd + km
                if kinds:
                    yield table, did, wing, nd, nm, kinds, tuple(md5)
    progress["complete"] = True


def _is_probe_row(row, pdir: Path) -> bool:
    """A scan row (table, id, wing, doc, meta, kinds, md5) whose drawer a probe transcript filed."""
    # only the shared table: the probe cleanup deletes there, so a private row is redacted like any other
    if row[0] != "mempalace_drawers":
        return False
    meta = row[4] if isinstance(row[4], dict) else {}
    return str(meta.get("source_file", "")).startswith(str(pdir) + "/")


def _id_or_none(v) -> bool:
    return v is None or (isinstance(v, str) and len(v) <= CURSOR_ID_MAX)


def high_water(conn) -> dict:
    """{table: its highest drawer id now, or None when it is empty}: the end of a new cycle."""
    return {t: conn.execute(f"SELECT max(id) FROM {t}").fetchone()[0] for t in TABLES}


def load_resume(sdir: Path, redact_on: bool) -> dict | None:
    """Where the last run's scan stopped, or None (start a new cycle): no file, one this run cannot use, or one
    saved in the other mode (a report-only cycle's hits were not redacted, so turning redaction on starts over).
    Opened without following a link and without blocking, and read only when it is a regular file; the state dir
    is 0700, so this guards mistakes, not an owner of that dir."""
    try:
        fd = os.open(sdir / "cursor.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        c = json.loads(os.read(fd, 8 * CURSOR_ID_MAX + 1024))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    if not (
        isinstance(c, dict)
        and c.get("table") in TABLES
        and isinstance(c.get("after"), str)
        and len(c["after"]) <= CURSOR_ID_MAX  # "" is the start of that table
        and c.get("redact") is redact_on
        and isinstance(c.get("hw"), dict)
        and set(c["hw"]) == set(TABLES)
        and all(_id_or_none(v) for v in c["hw"].values())
    ):
        return None
    cycle = c.get("cycle")
    if not (isinstance(cycle, str) and len(cycle) == 10 and cycle[4] == "-" and cycle[7] == "-"):
        cycle = None
    return {"table": c["table"], "after": c["after"], "cycle": cycle, "hw": c["hw"], "redact": redact_on}


def save_resume(sdir: Path, stopped: dict | None, cycle: dict | None = None) -> bool:
    """Keep the scan's stop for the next run, with its cycle (the date it began, the high-water marks, the mode),
    or drop it when the scan reached the end. Written to a fresh, exclusively created temp file (no link
    followed), then renamed. True when the state is on disk."""
    f = sdir / "cursor.json"
    try:
        if stopped is None:
            f.unlink(missing_ok=True)
            return True
        tmp = sdir / f".cursor-{_secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(dict(cycle or {}, table=stopped["table"], after=stopped["after"]), out)
            os.replace(tmp, f)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()
        return True
    except OSError:
        return False


def coverage_text(progress: dict, resume: dict | None, saved: bool) -> str | None:
    """How much of the palace this run's scan covered, in counts and a date only; None for a whole scan in one run.
    ``saved``: whether this run's stop (or the end of a cycle) reached the cursor file."""
    rows = f"{progress.get('rows', 0):,} drawers"
    cycle = (resume or {}).get("cycle")
    since = f" (cycle started {cycle})" if cycle else ""
    if progress.get("complete"):
        if not resume:
            return None
        return f"a resumed scan reached the end after {rows} this run{since}" + (
            "" if saved else "; the end was not saved: the next run resumes from the last saved point"
        )
    if progress.get("stopped"):
        head = f"scan stopped at its {SCAN_BUDGET_S // 60} min budget after {rows}{since}"
        if saved:
            return head + "; the next run resumes there"
        return head + "; this stop was not saved: the next run repeats from the last saved point"
    return f"scan interrupted after {rows}{since}; the next run resumes from the last saved point"


class Terminated(BaseException):
    """SIGTERM (the unit timeout). A BaseException, so no ``except Exception`` on the way (a redaction batch, the
    probe wait) swallows it: it reaches body(), which reports it."""


def _on_term(signum, frame):
    # Once: the finalization that follows records a later SIGTERM instead (_term_seen); SIGKILL still ends it.
    signal.signal(signal.SIGTERM, _term_seen)
    _TERM[0] = True
    raise Terminated()


_TERM = [False]  # a SIGTERM arrived this run


def _term_seen(signum, frame):
    _TERM[0] = True


class CleanupTimeout(BaseException):
    """The database probe cleanup ran past CLEANUP_S."""


def _cleanup_alarm(signum, frame):
    raise CleanupTimeout()


def prune_backups(bdir: Path) -> None:
    cutoff = time.time() - BACKUP_DAYS * 86400
    # .copy: the first version's backup format, pruned the same way
    for old in list(bdir.glob("*.jsonl")) + list(bdir.glob("*.copy")):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def _backup_file(bdir: Path, name: str):
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fd = os.open(
        bdir / f"{stamp}-{name}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    return os.fdopen(fd, "w", encoding="utf-8")


def redact_rows(conn, found, bdir: Path) -> tuple:
    """(redacted, failed). Per table, one transaction: lock the rows, check each is the version the scan judged,
    back up exactly those rows (0600), update them (re-embedded). A mismatch fails the table's batch."""
    from mempalace.backends.postgres import _embed

    done = bad = 0
    by_table = collections.defaultdict(list)
    for row in found:
        by_table[row[0]].append(row)
    for table, rows in by_table.items():
        vectors = list(_embed([r[3] for r in rows]))
        if len(vectors) != len(rows):
            bad += len(rows)
            continue
        want = {r[1]: r for r in rows}
        try:
            with conn.transaction():
                locked = conn.execute(
                    f"SELECT id, document, metadata::text, embedding::text, {ROW_MD5} FROM {table} "
                    "WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                    ([r[1] for r in rows],),
                ).fetchall()
                if len(locked) != len(rows) or any(
                    tuple(lk[4:]) != want[lk[0]][6] for lk in locked
                ):
                    raise RuntimeError("a row changed since the scan")
                with _backup_file(bdir, table) as f:
                    for did, doc, meta, emb, *_m in locked:
                        f.write(
                            json.dumps(
                                {
                                    "id": did,
                                    "document": doc,
                                    "metadata": meta,
                                    "embedding": emb,
                                }
                            )
                            + "\n"
                        )
                    f.flush()
                    os.fsync(f.fileno())
                for (_t, did, _w, nd, nm, _k, _md5), vec in zip(rows, vectors):
                    cur = conn.execute(
                        f"UPDATE {table} SET document = %s, metadata = %s::jsonb, embedding = %s::vector WHERE id = %s",
                        (
                            nd,
                            json.dumps(nm),
                            "[" + ",".join(f"{x:f}" for x in vec) + "]",
                            did,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError("update touched no row")
            done += len(rows)
        except Exception:  # noqa: BLE001 -- the table's batch rolled back; counted and reported
            bad += len(rows)
    return done, bad


def entity_scan(conn, passes, placeholder, redact_on, bdir: Path) -> tuple:
    """(entities scanned, entity names a strong pass would change, renamed, failed). Renames only when redact_on,
    never deletes: a 0600 backup of each vertex's properties first, then compare-and-set on the full properties."""
    conn.execute("LOAD 'age'")
    conn.execute('SET search_path = ag_catalog, "$user", public')
    n = hit = done = bad = 0
    renames = []
    # Entity has no btree on id (only a GIN on properties): stream it once, in single-row mode (no named cursor, no
    # transaction held), rather than page it with a sort per page.
    cur = conn.cursor()
    for vid, props in cur.stream(
        'SELECT id::text, properties::text FROM mempalace_kg."Entity"'
    ):
        n += 1
        try:
            name = json.loads(props).get("name")
        except ValueError:
            continue
        if isinstance(name, str):
            new, k = strong_redact(name, passes, placeholder)
            if k:
                hit += 1
                renames.append((vid, props, new))
    if redact_on and renames:
        with _backup_file(bdir, "entity") as f:
            for vid, props, _new in renames:
                f.write(json.dumps({"id": vid, "properties": props}) + "\n")
            f.flush()
            os.fsync(f.fileno())
        for vid, props, new in renames:
            p = json.loads(props)
            p["name"] = new
            try:
                c = conn.execute(
                    'UPDATE mempalace_kg."Entity" SET properties = %s::agtype '
                    "WHERE id = %s::graphid AND properties::text = %s",
                    (json.dumps(p), vid, props),
                )
                ok = c.rowcount == 1
            except Exception:  # noqa: BLE001 -- counted as not redacted
                ok = False
            done += ok
            bad += not ok
    conn.execute("SET search_path = public")
    return n, hit, done, bad


def body() -> None:
    try:
        import psycopg
    except ImportError as exc:
        emit(
            NAME,
            line(
                NAME,
                "fail",
                f"cannot import {exc.name} (run with the palace-daemon venv)",
            ),
        )
        return
    env_file = Path(
        os.environ.get("PALACE_CHECKS_DSN_FILE") or "~/.config/palace-daemon/env"
    ).expanduser()
    dsn = read_var(env_file, "MEMPALACE_POSTGRES_DSN")
    key = read_var(env_file, "PALACE_API_KEY")
    if not dsn or not key:
        emit(
            NAME,
            line(
                NAME,
                "fail",
                "no DSN or API key in the daemon env file",
                "owner palace lane",
            ),
        )
        return
    redact_on = os.environ.get("PALACE_SECRETS_REDACT") == "1"
    pdir, bdir, sdir = state_dir("probe"), state_dir("backup"), state_dir("scan")
    prune_backups(bdir)
    hits = collections.Counter()
    redacted = failed = scanned = ents = ent_hits = leftovers = 0
    error = None
    passes = placeholder = None
    verdict = ("not measured", "the check stopped first")
    conn = None
    path = None
    resume = progress = None
    saved = terminated = False
    _TERM[0] = False
    signal.signal(signal.SIGTERM, _on_term)
    try:
        passes, placeholder = strong_passes()
        fakes, path, early = probe_start(key, pdir)
        deadline = time.time() + PROBE_WAIT_S
        conn = psycopg.connect(dsn, connect_timeout=20, autocommit=True)
        conn.execute(
            "SET statement_timeout = '120s'"
        )  # per statement; the scan is many short pages
        resume, progress = load_resume(sdir, redact_on), {}
        cycle = {
            "cycle": (resume or {}).get("cycle") or dt.datetime.now(dt.timezone.utc).date().isoformat(),
            "hw": resume["hw"] if resume else high_water(conn),
            "redact": redact_on,
        }
        found = list(
            scan(conn, passes, placeholder, resume, time.monotonic() + SCAN_BUDGET_S, progress, cycle["hw"])
        )
        scanned = progress["rows"]
        for _t, _d, wing, _nd, _nm, kinds, _m in found:
            for kind, k in kinds.items():
                hits[(wing, kind)] += k
        # Judge the probe BEFORE any redaction: redacting its raw drawers first
        # would repair the very control it measures.
        verdict = early or probe_wait(conn, path, fakes, placeholder, deadline)
        if verdict[0] == "ok":
            verdict = ("ok", lane_text(*queue_status(key)))
        ents, ent_hits, e_done, e_bad = entity_scan(
            conn, passes, placeholder, redact_on, bdir
        )
        # probe rows are deleted in the cleanup below, never redacted
        mine = [r for r in found if not _is_probe_row(r, pdir)]
        if redact_on and mine:
            redacted, failed = redact_rows(conn, mine, bdir)
        drawers_failed = failed
        redacted, failed = redacted + e_done, failed + e_bad
        # Only now, and only when every drawer hit was redacted: a run that stops before this point, or leaves a
        # drawer hit in place, keeps the last saved point, so the next run scans that part again and finds it again.
        if not drawers_failed:
            saved = save_resume(sdir, None if progress["complete"] else progress["stopped"], cycle)
    except Terminated:
        terminated, error = True, "stopped by SIGTERM (the unit timeout?)"
    except Exception as exc:  # noqa: BLE001 -- a check reports, it never raises
        error = exc_reason(exc)
    finally:
        # Finalization raises on nothing: a SIGTERM from here on is only recorded, so the cleanup below and the
        # line after it are written (systemd's SIGKILL, TimeoutStopSec after it, still ends the run).
        signal.signal(signal.SIGTERM, _term_seen)
        leftovers = probe_files_cleanup(pdir)  # files first: needs no database
        if conn is not None:
            with contextlib.suppress(
                Exception
            ):  # a broken connection may not close cleanly
                conn.close()
        if terminated or _TERM[0]:
            # Out of time: leave the probe's drawers (if any) to the next run's cleanup, which deletes a past run's
            # leftovers in the probe wing; count them as left.
            leftovers += path is not None
        else:
            # Bounded (CLEANUP_S in all, each statement 30 s), so a SIGTERM during it still leaves time for the line.
            old_alarm = signal.signal(signal.SIGALRM, _cleanup_alarm)
            signal.alarm(CLEANUP_S)
            try:  # a fresh connection: the scan's may be the one that broke
                with psycopg.connect(
                    dsn, connect_timeout=20, autocommit=True, options="-c statement_timeout=30000"
                ) as fresh:
                    leftovers += probe_cleanup(fresh, key, pdir, path)
            except (Exception, CleanupTimeout):  # noqa: BLE001 -- cannot finish: count it as left
                leftovers += 1
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old_alarm)
    emit(
        NAME,
        assess(
            hits,
            redacted,
            failed,
            scanned,
            ents,
            ent_hits,
            verdict,
            redact_on,
            error,
            leftovers,
            passes,
            placeholder,
            coverage_text(progress or {}, resume, saved),
            not (progress and progress.get("complete")),
        ),
    )


def main() -> int:
    return run(NAME, body)


if __name__ == "__main__":
    sys.exit(main())
