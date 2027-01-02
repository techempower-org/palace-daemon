"""
palace-daemon — HTTP/MCP gateway for MemPalace with concurrent access control

Three semaphores govern concurrency (all tunable via PALACE_MAX_CONCURRENCY):
  _read_sem  — up to N concurrent read-only ops (search, query, stats, …)
  _write_sem — up to N//2 concurrent write ops (add, update, kg mutations, …)
  _mine_sem  — one mine job at a time, independent of reads/writes

Roadmap:
  [DONE] Verified Backups: /backup endpoint with integrity_check + smoke test retrieval.
  [DONE] Stability: Auto-detect "Internal Error" during search and trigger index recovery.
  [DONE] Flush: Ensure memories are checkpointed on shutdown and via /flush.
  [DONE] Unified Routing: Ensure all clients (including miners/compactors) use the Daemon API.
  [DONE] Maintenance: Automate _READ_TOOLS sync with upstream mempalace.
"""
import argparse
import asyncio
import hashlib
import hmac
import importlib
import json
import logging
import math
import os
import stat
import re
import subprocess
import tempfile
import sqlite3
import sys
import threading
import concurrent.futures as _futures
import copy
import errno
import fcntl
import fnmatch
import shutil
import signal
import time as _time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

# Hard fail if hnswlib isn't importable. ChromaDB has no error path for
# this — it silently degrades to brute-force on small in-memory batches,
# and the persistence layer (hnswlib.Index.save_index) is unreachable so
# nothing ever gets written to disk. Symptom is "segments stuck in
# partial-flush shape forever" which is brutal to diagnose. See #10.
try:
    import hnswlib  # noqa: F401
except ImportError as _hnsw_err:
    print(
        "FATAL: hnswlib is not importable in this venv. ChromaDB will silently\n"
        "       degrade to brute-force search with NO HNSW persistence.\n"
        "       Install the chroma-maintained binary fork:\n"
        f"         {sys.executable.rsplit('/', 1)[0]}/pip install --no-deps chroma-hnswlib\n"
        "       (Or with uv: uv pip install --python <venv-python> --no-deps chroma-hnswlib)\n"
        f"       Underlying error: {_hnsw_err}",
        file=sys.stderr,
    )
    sys.exit(1)

# The palace path must be in the environment BEFORE mempalace.mcp_server is
# imported: that module builds its MempalaceConfig at import time, and every
# path the daemon derives from it (mine queue, locks, hallways/tunnels files)
# is fixed from then on. Until 2026-09-03 this worked by accident — mcp_server's
# module-scope parser scraped `--palace` out of THIS process's argv. mempalace
# #441 stopped non-entrypoint importers doing that, the daemon silently fell
# back to ~/.mempalace/palace, and its whole mine queue moved paths across a
# restart (140 queued hook mines orphaned). Resolve it explicitly, here.
def _palace_path_from_argv(argv, env):
    """--palace X | --palace=X from argv, else PALACE_PATH / MEMPALACE_PALACE_PATH from env, else None."""
    for i, a in enumerate(argv):
        if a == "--palace" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--palace="):
            return a.split("=", 1)[1]
    return env.get("MEMPALACE_PALACE_PATH") or env.get("PALACE_PATH") or None


_early_palace = _palace_path_from_argv(sys.argv[1:], os.environ)
if _early_palace:
    os.environ["MEMPALACE_PALACE_PATH"] = _early_palace

import mempalace.mcp_server as _mp  # noqa: E402  (after the palace-path export above)
from mempalace import repair as _mp_repair
from mempalace.backends.chroma import quarantine_stale_hnsw

import messages
import rerank as _rerank
# rooms is imported early because the FastAPI dependency factories
# (rooms.wing_filter_dep, rooms.room_validator_dep) are referenced in
# route signatures via Depends() — those signatures are evaluated at
# module-load time, before the explicit #101-12th-slice re-export
# block further down. The re-export block stays where it is to keep
# its documentary intent.
import rooms as _rooms
import remine_tail as _remine_tail
import search_sanitize

# ── Config (env vars override CLI defaults) ───────────────────────────────────

VERSION = "1.10.0"
DEFAULT_HOST = os.getenv("PALACE_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.getenv("PALACE_PORT", "8085"))
DEFAULT_PALACE = os.getenv("PALACE_PATH", "")
API_KEY = os.getenv("PALACE_API_KEY", "")  # read at startup for argparse default; auth checks re-read from env dynamically
PALACE_MAX_CONCURRENCY = int(os.getenv("PALACE_MAX_CONCURRENCY", "4"))
PALACE_MAX_READ_CONCURRENCY = int(os.getenv("PALACE_MAX_READ_CONCURRENCY", str(PALACE_MAX_CONCURRENCY)))
PALACE_MAX_WRITE_CONCURRENCY = int(os.getenv("PALACE_MAX_WRITE_CONCURRENCY", str(max(1, PALACE_MAX_CONCURRENCY // 2))))
# Per-tool ceiling for /mcp. Surfaces a JSON-RPC error envelope instead of an
# indefinite TCP-level hang when an MCP tool stalls (issue #49). Mine and any
# tool listed in _MCP_TIMEOUT_EXEMPT are excluded — they're legitimately long.
# 0 disables the timeout entirely.
PALACE_MCP_TOOL_TIMEOUT_SECONDS = float(os.getenv("PALACE_MCP_TOOL_TIMEOUT_SECONDS", "60"))
# When on (default), /mcp intercepts mempalace_status and mempalace_kg_stats and
# returns from the daemon's direct-SQL fast paths (~100× faster than the upstream
# Python-side aggregations at our production scale). Set to 0 to fall through to
# the slow path — useful when you need the full relationship_types list that the
# fast kg_stats can't enumerate cheaply. Issue #49.
# ── Thread pools (#286) ──────────────────────────────────────────────────────
# The 2026-09-17 outage: seven queued `mempalace_kg_stats` calls sat on the
# SHARED default executor waiting on the KG lock, and /health, /status/fast,
# /search/fast and the systemd watchdog probe all reach that same pool via
# `run_in_executor(None, ...)`. Every one of them blocked for 40 minutes while
# /mine/status — which uses no executor — answered instantly.
#
# /health already carried the comment "Bypass semaphores — health must respond
# even when all slots are busy". It did bypass the semaphores. The executor was
# the resource that ran out, and nothing bypassed that.
#
# Two pools, so tool execution physically cannot starve the liveness paths.
# The watchdog one matters most: a starved pool means systemd stops receiving
# WATCHDOG=1 and SIGABRTs a daemon whose only problem is a slow query.
# Hard ceiling on MCP tool calls in flight. The existing
# PALACE_MCP_TOOL_TIMEOUT_SECONDS bounds the CALLER's wait, not the daemon's
# work: asyncio.wait_for cancels the awaitable while the thread keeps running
# (its own comment says so), so a timed-out call still holds its slot. During
# the 2026-09-17 outage the access log showed no /mcp traffic for the final
# 20 minutes — every caller had gone and the daemon was still executing their
# queued walks. Queueing work for a caller that is already gone is never
# right; past the bound, say "busy" immediately and let the client decide.
PALACE_MCP_TOOL_MAX_INFLIGHT = int(os.getenv("PALACE_MCP_TOOL_MAX_INFLIGHT", "8"))

# The hook's checkpoint save gets its own lane: its own in-flight bound and its
# own threads, outside PALACE_MCP_TOOL_MAX_INFLIGHT and _TOOL_EXECUTOR. On
# 2026-11-04 (12:16-12:37, #323) hung graph reads held all 8 shared slots and
# every lane's diary_write was refused for 20 minutes. Reads can no longer
# take a save's slot or thread; saves are bounded among themselves.
_SAVE_TOOLS = frozenset({"mempalace_diary_write"})
PALACE_MCP_SAVE_MAX_INFLIGHT = int(os.getenv("PALACE_MCP_SAVE_MAX_INFLIGHT", "2"))
# How long the /repair rebuild hold waits for running save workers to finish.
PALACE_EXCLUSIVE_SAVE_DRAIN_SECONDS = float(os.getenv("PALACE_EXCLUSIVE_SAVE_DRAIN_SECONDS", "120"))

PALACE_FAST_EXECUTOR_WORKERS = int(os.getenv("PALACE_FAST_EXECUTOR_WORKERS", "4"))
PALACE_TOOL_EXECUTOR_WORKERS = int(os.getenv("PALACE_TOOL_EXECUTOR_WORKERS", "8"))

# Mutated only from the event loop, so increments and decrements between
# awaits are atomic without a lock.
_tool_inflight = 0
_save_inflight = 0


def _release_tool_slot() -> None:
    """Give back one in-flight slot. Called from the loop thread only."""
    global _tool_inflight
    _tool_inflight = max(0, _tool_inflight - 1)


# Tool work for the watchdog's progress signal (Flow 2e275663): bounded calls submitted and finished.
# Written from the loop thread (submitted) and worker threads (finished), so under a lock.
_work_lock = threading.Lock()
_work = {"submitted": 0, "finished": 0}


def _work_note(key: str) -> None:
    with _work_lock:
        _work[key] += 1


def work_counts() -> tuple[int, int]:
    """(submitted, finished) bounded tool calls since start."""
    with _work_lock:
        return _work["submitted"], _work["finished"]


def _run_tracked(fn, request_dict, box: dict, counted: bool = False):
    """Run ``fn`` in a worker, recording which thread runs it (see _log_overdue_stack). ``counted``: this
    submission counts toward main.work_counts (its own flag, not the box's: review #356 r5)."""
    box["ident"] = threading.get_ident()
    box["started"] = _time.monotonic()  # #284: when the worker began, for queue/compute
    try:
        return fn(request_dict)
    finally:
        box["finished"] = _time.monotonic()  # #284: compute ends here, not when the route resumes
        box["done"] = True
        if counted:
            _work_note("finished")


_OVERDUE_STACK_FRAMES = 30


def _frames_of_this_call(frame, box: dict):
    """``[(file, line, function), ...]`` innermost first, or None if ``frame``
    is not running THIS call: an executor thread runs one task after another,
    so the thread id alone could name the next request's stack."""
    out = []
    f = frame
    while f is not None:
        code = f.f_code
        if code is _run_tracked.__code__:
            return out if f.f_locals.get("box") is box else None
        if len(out) < _OVERDUE_STACK_FRAMES:
            out.append((code.co_filename, f.f_lineno, code.co_name))
        f = f.f_back
    return None


def _log_overdue_stack(tool_name: str, params, box: dict) -> None:
    """Log, once, where a slow-path worker is stuck after its caller timed out (#323).

    The thread cannot be stopped. Each postgres statement is bounded (role
    statement_timeout 30 s), so a call that outlives its caller is in a long
    run of statements, or waiting on a lock or a pool checkout. On 2026-11-04
    nothing said which; this names it for the next hang. Only file:line and
    function names are logged: no source text, no values.
    """
    ident = box.get("ident")
    if ident is None or box.get("done"):
        return  # not started yet, or already finished
    frame = sys._current_frames().get(ident)
    frames = _frames_of_this_call(frame, box) if frame is not None else None
    if not frames or box.get("done"):
        return
    stack = "\n".join(f"  {fn}:{ln} in {name}" for fn, ln, name in reversed(frames))
    _log.warning(
        "slow path overdue: tool=%s args=%s still running after its %gs caller timeout; "
        "worker thread %s, innermost last:\n%s",
        tool_name or "<none>",
        _args_hash(params.get("arguments") if isinstance(params, dict) else None),
        PALACE_MCP_TOOL_TIMEOUT_SECONDS, ident, stack,
    )


def _release_save_slot() -> None:
    """Give back one save-lane slot. Called from the loop thread only."""
    global _save_inflight
    _save_inflight = max(0, _save_inflight - 1)


def _args_hash(arguments) -> str:
    """Short stable digest of a tool call's arguments.

    The daemon log carried nothing that pointed at the outage — py-spy did.
    A tool name alone would not have distinguished one client retrying from
    many clients asking different questions; the hash makes a repeat caller
    visible without logging argument VALUES, which can carry search text.
    Key order is normalized so the same call hashes the same way.
    """
    import hashlib

    try:
        blob = json.dumps(arguments or {}, sort_keys=True, default=str)
    except Exception:
        blob = repr(arguments)
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:8]


_FAST_EXECUTOR = _futures.ThreadPoolExecutor(
    max_workers=max(1, PALACE_FAST_EXECUTOR_WORKERS),
    thread_name_prefix="palace-fast",
)
# /status/source gets its own pool so a slow stat or a 5 s drawer count can
# never queue /health or /status/fast behind it.
_SOURCE_EXECUTOR = _futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="palace-source")
_TOOL_EXECUTOR = _futures.ThreadPoolExecutor(
    max_workers=max(1, PALACE_TOOL_EXECUTOR_WORKERS),
    thread_name_prefix="palace-tool",
)
# The hold gate's lookup of a drawer's wing (_write_hold) has its own threads: it is given up after the tool timeout but
# its thread runs on, and on the default executor each retry would park one more of the threads everything else uses.
_HOLD_EXECUTOR = _futures.ThreadPoolExecutor(
    max_workers=max(1, PALACE_MAX_WRITE_CONCURRENCY),
    thread_name_prefix="palace-hold",
)
# The save lane's own threads (see _SAVE_TOOLS): parked reads in _TOOL_EXECUTOR
# can never leave a diary_write waiting for a thread.
_SAVE_EXECUTOR = _futures.ThreadPoolExecutor(
    max_workers=max(1, PALACE_MCP_SAVE_MAX_INFLIGHT),
    thread_name_prefix="palace-save",
)

PALACE_MCP_FAST_INTERCEPT = os.getenv("PALACE_MCP_FAST_INTERCEPT", "1") not in ("0", "false", "False", "")

# Canonical topic for Stop-hook auto-save checkpoint diary entries.
# Defined here so /silent-save can canonicalize at the daemon boundary
# even when client code drifts. Must match clients/hook.py and
# clients/mempal-fast.py. mempalace's tool_diary_write routes drawers
# with this topic to the dedicated mempalace_session_recovery collection.
CHECKPOINT_TOPIC = "checkpoint"
# Legacy synonyms that older clients (or future buggy ones) might write.
# When /silent-save sees one of these, it rewrites to CHECKPOINT_TOPIC
# and emits a warning log line. The write-side router accepts both.
CHECKPOINT_TOPIC_SYNONYMS = ("auto-save",)

# Read ops: up to PALACE_MAX_READ_CONCURRENCY concurrent.
# Write ops: up to PALACE_MAX_WRITE_CONCURRENCY concurrent.
# Set PALACE_MAX_WRITE_CONCURRENCY=1 to serialise writes (mitigates MemPalace
# issue #1161 — HNSW num_threads not persisted in ChromaDB 1.5.x).
# Mine jobs: exclusive semaphore independent of reads/writes so a long mine
# doesn't starve normal traffic.
_read_sem = asyncio.Semaphore(PALACE_MAX_READ_CONCURRENCY)
_write_sem = asyncio.Semaphore(PALACE_MAX_WRITE_CONCURRENCY)
# Saves (_SAVE_TOOLS) take their own semaphore, so other writes holding both
# _write_sem permits cannot keep a diary_write from reaching its lane (#323).
_save_sem = asyncio.Semaphore(max(1, PALACE_MCP_SAVE_MAX_INFLIGHT))
_mine_sem = asyncio.Semaphore(1)

# Repair state — when in_progress is True, /silent-save queues instead of writing.
# The fast-path check is lock-free (single-assignment dict); _repair_lock serializes
# start/end transitions and prevents overlapping repairs.
_repair_state: dict[str, Any] = {"in_progress": False, "mode": None, "started_at": None, "rebuilds": 0}
_repair_lock = asyncio.Lock()


def _begin_repair(mode: str) -> None:
    """Mark a repair begun (the caller holds _repair_lock). ``rebuilds`` counts rebuild starts and never goes
    back: the watchdog compares it across a probe and between ticks, so a rebuild that began and ended where
    it never looked still clears the pinned-memory history (review #356 r3)."""
    _repair_state["in_progress"] = True
    _repair_state["mode"] = mode
    _repair_state["started_at"] = datetime.now().isoformat()
    if mode == "rebuild":
        _repair_state["rebuilds"] = _repair_state.get("rebuilds", 0) + 1

_log = logging.getLogger("palace-daemon")

# Each log record has the Postgres DSN and each spelling of its password replaced before any logger filter
# or handler sees it, and each line a standard handler formats is redacted again as text, lastResort and
# uvicorn's included (log_redaction.py says why, and lists what is not covered). The provider looks up
# postgres.postgres_dsn when a record is made, so a test's patch of it applies.
import log_redaction as _log_redaction  # noqa: E402
import postgres as _postgres_module  # noqa: E402

_log_redaction.install(lambda: _postgres_module.postgres_dsn())

# ── Crash-loop detection (#101 eighth slice) ───────────────────────────────
# Lives in crash_loop.py now. main.py keeps the `_`-prefixed names alive via
# re-export so the lifespan handler and /health endpoint keep working
# unchanged. The module-level STARTUP_MONOTONIC is captured at crash_loop's
# import time, which happens during main.py's load — so the auto-recovery
# clock still measures daemon process uptime as expected.
from crash_loop import (  # noqa: E402
    CRASH_LOOP_DIR as _CRASH_LOOP_DIR,
    CRASH_LOOP_RECOVERY as _CRASH_LOOP_RECOVERY,
    CRASH_LOOP_THRESHOLD as _CRASH_LOOP_THRESHOLD,
    CRASH_LOOP_WINDOW as _CRASH_LOOP_WINDOW,
    RESTART_HISTORY_PATH as _RESTART_HISTORY_PATH,
    STARTUP_MONOTONIC as _STARTUP_MONOTONIC,
    crash_loop_state as _crash_loop_state,
    record_restart as _record_restart,
)

# Optional settle margin after the deterministic chroma client close in the
# /mine lock-and-reopen choreography. close_palace() releases chromadb's
# Rust-side SQLite file lock synchronously, so 0.0 is correct for normal
# palaces; this is only a safety knob for very large palaces. (#29)
PALACE_CHROMA_FLUSH_SECONDS = float(os.getenv("PALACE_CHROMA_FLUSH_SECONDS", "0.0"))


# ── Rebuild progress capture (#101 tenth slice) ────────────────────────────
# The stdout-capturing buffer + regex parsers live in rebuild_progress.py now.
# main.py re-exports under the original `_`-prefixed names so the /repair
# handler and any external operators reading the public surface keep working.
import contextlib  # noqa: E402,F401  — kept in main's namespace; other paths use it
import time as _time  # noqa: E402,F401  — used elsewhere in main

from rebuild_progress import (  # noqa: E402
    REBUILD_RE_FOUND as _REBUILD_RE_FOUND,
    REBUILD_RE_REFILED as _REBUILD_RE_REFILED,
    REBUILD_RE_STAGED as _REBUILD_RE_STAGED,
    RebuildProgressBuffer as _RebuildProgressBuffer,
    capture_rebuild_progress as _capture_rebuild_progress,
    make_rebuild_progress_state as _make_rebuild_progress_state,
)


# ── Systemd watchdog / sd_notify (#101 slice) ───────────────────────────────
# The three helpers live in sd_watchdog.py now (named to avoid shadowing the
# pip `watchdog` package that watcher.py imports). main.py keeps the
# `_`-prefixed names alive via re-export so the lifespan startup and existing
# tests (tests/test_watchdog_rebuild.py patches `main._sd_notify` /
# `main._mp._get_collection` and mutates `main._repair_state`) keep working
# unchanged. `watchdog_loop` resolves those names through `main` at call time
# via a lazy `import main`, so the patches/mutations stay visible.
from sd_watchdog import (  # noqa: E402
    sd_notify as _sd_notify,
    startup_keepalive as _startup_keepalive,
    watchdog_tick as _watchdog_tick,
    watchdog_interval as _watchdog_interval,
    watchdog_loop as _watchdog_loop,
)


async def _warn_if_hnsw_threads_unset() -> None:
    """Warn if hnsw:num_threads != 1 after a collection reopen.

    ChromaDB 1.5.x does not persist HNSW metadata across reopens (MemPalace
    issue #1161). After any cache clear the collection silently reverts to
    parallel inserts, risking SIGSEGV under concurrent writes.

    No-op when MEMPALACE_BACKEND != "chroma" — the HNSW thread-pinning warning
    is a chroma-only concern. Without this gate, postgres-backed daemons see
    confusing "MemPalace issue #1161" log noise that doesn't apply. (#14)
    """
    if getattr(_mp._config, "backend", "chroma") != "chroma":
        return
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _mp.handle_request, {
            "jsonrpc": "2.0", "id": "hnsw-check", "method": "ping", "params": {}
        })
        col = _mp._collection_cache
        meta = (col and getattr(col, "_collection", None) and
                getattr(col._collection, "metadata", None)) or {}
        threads = meta.get("hnsw:num_threads")
        if threads != 1:
            _log.warning(
                "HNSW num_threads=%s after collection reopen — parallel inserts active. "
                "Concurrent writes risk SIGSEGV. See MemPalace issue #1161. "
                "Upgrade to mempalace >=3.3.4 when available.",
                threads,
            )
    except Exception:
        pass


# Tools that only read state — everything else is treated as a write.
# Synced against mempalace 3.3.5 (mempalace/mcp_server.py tool_* functions).
_READ_TOOLS = {
    "mempalace_check_duplicate",
    "mempalace_diary_read",
    "mempalace_find_tunnels",
    "mempalace_follow_tunnels",
    "mempalace_get_aaak_spec",
    "mempalace_get_drawer",
    "mempalace_get_taxonomy",
    "mempalace_graph_stats",
    "mempalace_hook_settings",
    "mempalace_kg_query",
    "mempalace_kg_stats",
    "mempalace_kg_timeline",
    "mempalace_list_drawers",
    "mempalace_list_rooms",
    "mempalace_list_tags",
    "mempalace_list_tunnels",
    "mempalace_list_wings",
    "mempalace_memories_filed_away",
    "mempalace_search",
    "mempalace_status",
    "mempalace_traverse",
    "mempalace_walk_palace",
}

# Tools exempt from PALACE_MCP_TOOL_TIMEOUT_SECONDS because they're
# legitimately long-running (a mine can take minutes on a large palace).
# Anything not in this set, including writes, is bounded — a hung MCP call
# producing no response is strictly worse than a JSON-RPC timeout error.
_MCP_TIMEOUT_EXEMPT = {
    "mempalace_mine",  # subprocess that scans an entire repo
}


# Valid /mine request values, shared by the live endpoint and the rebuild
# drain replay. Kept module-level so the two paths can't drift — a previous
# local redefinition let "session" mode diverge, silently dropping queued
# session mines on drain (Copilot finding on jphein/palace-daemon#5).
_MINE_VALID_MODES = {"convos", "projects", "session"}
_MINE_VALID_EXTRACTS = {"exchange", "general"}


# ── Auth helpers (#101 ninth slice) ────────────────────────────────────────
# Strict header check + /viz session cookie helpers live in auth.py now.
# main.py keeps the `_`-prefixed names alive via re-export so the route
# handlers, lifespan, and existing tests keep working unchanged.
#
# The PALACE_VIZ_SESSION_TTL_SECONDS / PALACE_VIZ_COOKIE_SECURE constants
# live in auth.py too — the one test that patches the TTL was updated to
# patch `auth.PALACE_VIZ_SESSION_TTL_SECONDS` rather than `main.*`.
from auth import (  # noqa: E402
    PALACE_VIZ_COOKIE_SECURE,
    PALACE_VIZ_SESSION_TTL_SECONDS,
    VIZ_COOKIE_NAME as _VIZ_COOKIE_NAME,
    check_auth as _check_auth,
    check_viz_auth as _check_viz_auth,
    mint_viz_token as _mint_viz_token,
    valid_viz_token as _valid_viz_token,
)


# ── Path-map translation (#101 eleventh slice) ─────────────────────────────
# Lives in path_map.py now. main.py keeps the `_`-prefixed names alive via
# re-export so the /mine, /silent-save, watcher translator, and existing
# tests in test_path_translation.py / test_mine_*.py keep working unchanged.
from path_map import (  # noqa: E402
    PATH_MAP_USE_ENV as _PATH_MAP_USE_ENV,
    parse_path_map as _parse_path_map,
    translate_client_path as _translate_client_path,
)


def _sem_for(request_dict: dict) -> asyncio.Semaphore:
    method = request_dict.get("method", "")
    if method == "ping":
        return _read_sem
    # JSON-RPC params can be null or a positional list; only the dict form
    # carries a tool name. Treat everything else as a write so we err on the
    # side of holding the write semaphore for malformed requests.
    params = request_dict.get("params")
    tool_name = params.get("name", "") if isinstance(params, dict) else ""
    if tool_name in _SAVE_TOOLS:
        return _save_sem
    return _read_sem if tool_name in _READ_TOOLS else _write_sem


def _drop_chroma_client(close: bool = True) -> None:
    """Drop the daemon's chroma client caches; optionally release the Rust lock.

    Both the mcp-local caches (``_client_cache``/``_collection_cache``) and the
    pooled ``ChromaBackend._clients`` handle reference the same PersistentClient,
    so dropping the caches alone does not release chromadb's Rust-side SQLite
    file lock — that lock is held until ``PersistentClient.close()`` runs.

    close=True routes the release through ``close_palace()`` (→ ``_close_client()``
    → ``client.close()``) for a *deterministic* lock release. This is required
    before handing the palace to an external writer (the /mine subprocess): a
    bare cache drop would leave the daemon's stale client locking the path when
    the subprocess opens its own client, reproducing the dual-client log-store
    corruption this guards against (#29). Must not be the leaky
    ``_force_chroma_cache_reset()`` (mempalace#262), which only pops the dict.

    close=False keeps the legacy cache-only drop for shutdown, where the process
    is exiting and the OS reclaims the lock regardless.
    """
    _mp._collection_cache = None
    _mp._client_cache = None
    if close:
        from mempalace.palace import get_backend
        get_backend("chroma").close_palace(_mp._config.palace_path)


async def _auto_repair():
    """Trigger index recovery and reload the mempalace client."""
    loop = asyncio.get_running_loop()
    palace_path = _mp._config.palace_path
    moved = await loop.run_in_executor(None, quarantine_stale_hnsw, palace_path)
    if moved:
        _log.warning("AUTO-REPAIR: Quarantined %d stale HNSW segments. Reloading client.", len(moved))
        # Cache-only drop: we lazily reopen on the next request, and quarantine
        # already moved the bad segments aside — no external writer involved,
        # so no need to force the Rust lock release here.
        _drop_chroma_client(close=False)
        await _warn_if_hnsw_threads_unset()
        return len(moved)
    _log.info("AUTO-REPAIR: No stale segments found during scan.")
    return 0


# ── Exclusive palace context (for rebuild) ───────────────────────────────────

@asynccontextmanager
async def _exclusive_palace():
    """Acquire every semaphore slot — no daemon-mediated work runs until release.

    Used by /repair mode=rebuild, which deletes and recreates the collection
    (backend-level, outside the ChromaCollection flock). Any in-flight write
    would race with the delete/create and be lost. Holding every slot makes
    sure nothing daemon-mediated is mid-flight when the rebuild starts.
    """
    read_slots = PALACE_MAX_CONCURRENCY
    write_slots = max(1, PALACE_MAX_CONCURRENCY // 2)
    save_slots = max(1, PALACE_MCP_SAVE_MAX_INFLIGHT)
    r_held = 0
    w_held = 0
    s_held = 0
    m_held = False
    try:
        for _ in range(read_slots):
            await _read_sem.acquire()
            r_held += 1
        for _ in range(write_slots):
            await _write_sem.acquire()
            w_held += 1
        # Saves are writes too: a diary_write must not race the rebuild.
        for _ in range(save_slots):
            await _save_sem.acquire()
            s_held += 1
        # A save whose caller timed out has given its permit back while its
        # thread may still be writing; the lane's in-flight count is held until
        # the THREAD finishes, so wait for it to drain (release callbacks run on
        # this loop while we sleep). A save that never finishes fails the
        # rebuild instead of racing it.
        deadline = asyncio.get_running_loop().time() + PALACE_EXCLUSIVE_SAVE_DRAIN_SECONDS
        while _save_inflight > 0:
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(
                    f"exclusive hold: {_save_inflight} save worker(s) still running after "
                    f"{PALACE_EXCLUSIVE_SAVE_DRAIN_SECONDS:g}s"
                )
            await asyncio.sleep(0.05)
        await _mine_sem.acquire()
        m_held = True
        yield
    finally:
        if m_held:
            _mine_sem.release()
        for _ in range(s_held):
            _save_sem.release()
        for _ in range(w_held):
            _write_sem.release()
        for _ in range(r_held):
            _read_sem.release()


# ── Pending-writes queue (held during rebuild) ───────────────────────────────

def _pending_writes_path() -> str:
    """Location of the jsonl queue that holds silent-saves during rebuild."""
    palace_path = _mp._config.palace_path
    parent = os.path.dirname(palace_path.rstrip("/")) or os.path.expanduser("~")
    return os.path.join(parent, "palace-daemon-pending.jsonl")


# Held across one append (and the cut that undoes a failed one): /silent-save appends from a worker thread, so without
# it a cut could take a save accepted after the failed write. The drain holds it to put a batch back and to rename.
_PENDING_WRITES_LOCK = threading.Lock()
# One drain of the queued saves at a time: two would share ``.processing``.
_pending_writes_drain_lock = asyncio.Lock()


def _line_bytes(line) -> bytes:
    return line if isinstance(line, bytes) else line.encode("utf-8")


def _append_pending_writes(path: str, chunks: list) -> "tuple[int, bool, OSError | None]":
    """Append ``chunks`` (each one or more whole lines) to the pending-writes file, each synced before the next.

    A chunk whose write or fsync fails is cut off again, so it is wholly in the file or not in it. Returns how many
    chunks are in, whether the failed one was cut off (True when nothing failed), and the error. An append after
    somebody's half line starts a new line, so only that half line is lost to the drain (F1 on pd#464)."""
    done = 0
    try:
        # unbuffered: a buffered write that failed to flush would be written again by close(), after the cut
        with _PENDING_WRITES_LOCK, open(path, "a+b", buffering=0) as f:
            for chunk in chunks:
                data = _line_bytes(chunk)
                pos = f.seek(0, os.SEEK_END)
                if pos:
                    f.seek(pos - 1)
                    if f.read(1) != b"\n":
                        data = b"\n" + data
                try:
                    if f.write(data) != len(data):
                        raise OSError(errno.ENOSPC, "short write")
                    os.fsync(f.fileno())
                except OSError as e:
                    try:
                        f.truncate(pos)
                    except OSError as cut:
                        _log.warning("pending writes: a failed append could not be cut off (%s)", cut)
                        return done, False, e
                    return done, True, e
                done += 1
    except OSError as e:
        return done, True, e
    return done, True, None


async def _enqueue_pending_write(payload: dict) -> None:
    """Append a silent-save payload to the pending-writes queue (off-loop)."""
    path = _pending_writes_path()
    line = json.dumps({"payload": payload, "enqueued_at": datetime.now().isoformat()})

    _, _, err = await asyncio.to_thread(_append_pending_writes, path, [line + "\n"])
    if err is not None:
        raise err


# Ceiling on a single-file projects-mode mine. The point of mining one file
# is that it is over in seconds; a 50 MB text file chunks into the same
# long lock-hold the feature exists to avoid, and is far more likely to be a
# vendored data dump than a document someone edited. Well under mempalace's
# own 500 MB MAX_FILE_SIZE, which bounds a whole-tree walk, not one file.
_MINE_MAX_SINGLE_FILE_BYTES = 50 * 1024 * 1024


def _mineable_text_suffixes() -> frozenset:
    """Suffixes the miner will actually read as text.

    Sourced from mempalace's own ``READABLE_EXTENSIONS`` so the daemon cannot
    accept a file the miner then silently drops — one whitelist, not two that
    drift. Imported lazily: module scope here runs before the palace path is
    resolved (see ``_palace_path_from_argv``), and this is only needed when a
    projects-mode file actually arrives.
    """
    try:
        from mempalace.miner import READABLE_EXTENSIONS

        return frozenset(str(suffix).lower() for suffix in READABLE_EXTENSIONS)
    except Exception as e:
        _log.warning(
            "mempalace.miner.READABLE_EXTENSIONS unavailable (%s); "
            "falling back to a minimal suffix set", e
        )
        return frozenset({".md", ".txt", ".rst", ".py", ".json", ".jsonl", ".yaml", ".yml"})


def _mineable_path_problem(path: Path, mode: str = "convos") -> "str | None":
    """Return ``None`` when ``path`` may be mined in ``mode``, else the reason.

    A directory is always mineable. A single ``.jsonl`` conversation file is
    mineable in every mode: Stop/PreCompact hooks used to post a transcript's
    *parent directory*, so every checkpoint re-mined the whole project
    (measured 2026-09-03: one such mine ran 6h holding the palace write lock —
    mempalace#414/#426).

    Projects mode additionally accepts a single non-transcript regular file,
    which is what makes a targeted re-index possible: refreshing one edited
    ``CLAUDE.md`` should not mean walking a 111 MB tree. Three guards survive —
    the suffix has to be one the miner reads as text, it must not be ``.jsonl``
    (which the whitelist contains on purpose, for tree walks, but which
    projects mode would file as prose rather than as exchanges), and the file
    has to be under ``_MINE_MAX_SINGLE_FILE_BYTES``.

    Returning the reason rather than a bool is what lets the 400 body name the
    actual problem; a caller that only wants the verdict uses
    :func:`_is_mineable_path`.
    """
    if path.is_dir():
        return None
    if not path.is_file():
        return "not a directory or a regular file"

    suffix = path.suffix.lower()
    if mode != "projects":
        if suffix == ".jsonl":
            return None
        return (
            f"mode {mode!r} mines a directory or a single .jsonl transcript; "
            f"{suffix or 'a suffixless file'} is neither "
            "(use mode 'projects' to mine one document)"
        )

    if suffix == ".jsonl":
        # `.jsonl` IS in READABLE_EXTENSIONS — deliberately, so a tree walk
        # keeps picking transcripts up (mempalace's test_miner_jsonl_visibility)
        # — so the suffix whitelist below would admit a NAMED transcript here.
        # The mempalace CLI then exits 2 (mempalace#455), which on the
        # background path surfaces only in the daemon log. Mirror that refusal
        # at the gate, in the CLI's own words, so the caller gets a 400 that
        # names the mode that works. This is the missing half of the pair: the
        # branch above tells a convos-mode caller to use projects.
        return (
            "projects mode files a .jsonl as prose, not as exchanges — use mode "
            "'convos' (`--mode convos`: one drawer per exchange) or mode 'session' "
            "(one manifest drawer per file)"
        )
    if suffix not in _mineable_text_suffixes():
        return f"suffix {suffix or '<none>'} is not a text extension the miner reads"
    try:
        size = path.stat().st_size
    except OSError as e:
        return f"stat failed: {e.strerror or e}"
    if size > _MINE_MAX_SINGLE_FILE_BYTES:
        return (
            f"{size / (1024 * 1024):.1f} MB exceeds the "
            f"{_MINE_MAX_SINGLE_FILE_BYTES // (1024 * 1024)} MB single-file mine limit"
        )
    return None


# Sweep directories the memory-sync hook posts. A handful of small memory
# files should not trigger a whole-wing derived-graph rebuild. Matched with
# fnmatch (whose ``*`` crosses separators) so it holds regardless of the home
# prefix the path was translated into on this host.
_MEMORY_SWEEP_GLOB = "*/.claude/projects/*/memory"


def _stderr_excerpt(stderr: "bytes | None", limit: int = 600) -> str:
    """The most informative bounded slice of a failed mine's stderr.

    A head cut is the wrong end for argparse, which prints the usage block
    first and the actual reason last. Version skew is the case that matters:
    an older mempalace rejects a flag the daemon now passes with
    ``error: unrecognized arguments: --no-tunnels`` at roughly offset 556,
    so the previous ``stderr[:300]`` showed boilerplate and hid the cause
    (#474). Prefer the last ``error:`` line; otherwise keep the tail.
    """
    if not stderr:
        return ""
    text = stderr.decode(errors="replace").strip()
    if not text:
        return ""
    for line in reversed(text.splitlines()):
        if "error:" in line.lower():
            return line.strip()[:limit]
    return text[-limit:]


@contextlib.contextmanager
def _needle_seed():
    """Yield ``(pass_fds, env)`` that hand this daemon's redact needles to ONE mine child (Flow 3a002409).

    Each ``mempalace mine`` child used to fetch every vault needle itself (``bw get``, serially, 30 s
    limit each); under a re-mine burst one fetch took ~8 s and some passed 30 s, so a child with no last
    good value failed closed and filed nothing. The daemon's refresher already holds good values.
    mempalace's ``needle_seed_fd()`` returns the read end of a pipe that already holds them (its write end
    closed); the child gets that one fd through ``pass_fds`` and its number in the env, reads it once at
    import and closes it. No value is in an argv, an env, a file or a log. This end is closed as soon as
    the spawn returns. A mempalace without the seed (no ``NEEDLE_SEED_VERSION`` 1), or one that fails to
    make it, yields ``((), {})``: the child fetches as before.
    """
    fd = None
    env_name = None
    try:
        from mempalace import redact

        if getattr(redact, "NEEDLE_SEED_VERSION", None) == 1:
            env_name = redact.NEEDLE_SEED_ENV
            fd = redact.needle_seed_fd()
    except Exception as exc:  # noqa: BLE001 -- a seed is an optimisation; the child can still fetch
        _log.warning("mine needle seed not made (%s); the child fetches", type(exc).__name__)
        fd = None
    try:
        yield ((fd,), {env_name: str(fd)}) if fd is not None else ((), {})
    finally:
        if fd is not None:
            os.close(fd)


# What a mine child may inherit from the daemon (Flow 3a002409, lead ruling on #360): an allowlist, so a vault
# session, an API key or a needle value in the daemon's environment never reaches a mine. The miner needs its
# MEMPALACE_* settings (backend, DSN, KG flags), PALACE_KG_* tuning, and PALACE_DAEMON_STRICT so that a config
# file's daemon_url never routes the child's writes back into this daemon. ORT_DISABLE_TELEMETRY keeps ONNX
# Runtime's 1DS telemetry off in the child, whose embedder loads it (the unit sets it; row 1a2944a5).
_MINE_ENV_NAMES = frozenset({
    "PATH", "HOME", "LANG", "LANGUAGE", "TZ", "USER", "LOGNAME", "TMPDIR",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
    "BITWARDENCLI_APPDATA_DIR", "MALLOC_ARENA_MAX", "NO_COLOR", "ORT_DISABLE_TELEMETRY",
    "PALACE_DAEMON_URL", "PALACE_DAEMON_STRICT",
})
_MINE_ENV_PREFIXES = ("LC_", "MEMPALACE_", "PALACE_KG_", "HF_", "CUDA_", "OMP_")
# Dropped even when allowlisted: a credential-shaped name.
_MINE_ENV_DENY = re.compile(r"TOKEN|SECRET|KEY|PASSWORD|PASSWD|CREDENTIAL|SESSION|AUTH", re.I)


def _mine_child_env(extra: dict | None = None) -> dict:
    """The environment for one mine child: the allowlisted names from ``os.environ``, never a
    credential-shaped name, never a value that holds a redact needle, plus ``extra`` (the phase file and
    the seed fd, which the daemon sets itself)."""
    needles: list[str] = []
    try:
        from mempalace import redact

        held = getattr(redact, "_vault_values", None)
        if isinstance(held, dict):
            needles = [v for v, _t in list(held.values()) if isinstance(v, str) and len(v.strip()) >= 6]
    except Exception:  # noqa: BLE001 -- the name filter still applies
        needles = []
    env = {}
    for name, value in os.environ.items():
        if name not in _MINE_ENV_NAMES and not name.startswith(_MINE_ENV_PREFIXES):
            continue
        if _MINE_ENV_DENY.search(name) or any(n in value for n in needles):
            continue
        env[name] = value
    env.update(extra or {})
    return env


# How long a mine spawn waits for the refresher's first good pass after a start (Sen 2026-11-28 11:2x). The
# first pass of 5 needles took ~55 s under load (11-28 11:16:31-11:17:25); past this bound the mine spawns
# anyway and fetches its own needles (the fail-safe), and no later spawn waits again.
NEEDLE_WAIT_S = 120.0
# POST /mine with a source adapter waits this long for the palace lock (mempalace mine --wait-lock), as the
# hourly call-records timer did when it ran the mine itself.
SOURCE_MINE_WAIT_LOCK_S = 600
_needle_wait = {"done": False}


def _needles_ready() -> bool | None:
    """True when this daemon holds a value for every configured needle, False when one is still missing,
    None when there is nothing to wait for (a mempalace without the seed, no needles configured, or the
    state cannot be read)."""
    try:
        from mempalace import redact

        if getattr(redact, "NEEDLE_SEED_VERSION", None) != 1:
            return None
        alive = getattr(redact, "_refresher_alive", None)
        if not (callable(alive) and alive()):  # no refresher of ours: nothing will fill the values
            return None
        status = redact.vault_status()
    except Exception:  # noqa: BLE001 -- unreadable: do not hold mines back on it
        return None
    if not status:
        return None
    return all(age is not None for _label, age in status)


async def _await_needles() -> None:
    """Hold a mine spawn until the refresher's first good pass, bounded by NEEDLE_WAIT_S, once per process:
    a mine spawned right after a restart otherwise gets no seed and fetches every needle itself (11-28
    11:16:20, pid 3383252: 5 vault calls). A locked vault costs one bounded wait, not one per queued mine."""
    if _needle_wait["done"]:
        return
    deadline = _time.monotonic() + NEEDLE_WAIT_S
    while True:
        ready = await asyncio.to_thread(_needles_ready)
        if ready is not False:
            break
        if _time.monotonic() >= deadline:
            _log.warning(
                "mine spawn: the redact needles are not all held after %.0f s; mines fetch their own", NEEDLE_WAIT_S
            )
            break
        await asyncio.sleep(1.0)
    _needle_wait["done"] = True


async def _spawn_mine(cmd: list[str], extra_env: dict | None = None):
    """Every mine child is started here: low priority, an allowlisted environment, and the daemon's redact
    needles handed over through one inherited pipe (``_needle_seed``), whose fd is closed here as soon as
    the spawn returns or raises. Right after a start it first waits for the refresher (``_await_needles``)."""
    await _await_needles()
    with _needle_seed() as (seed_fds, seed_env):
        return await asyncio.create_subprocess_exec(
            *_low_priority(cmd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_mine_child_env({**(extra_env or {}), **seed_env}),
            pass_fds=seed_fds,
        )


def _low_priority(cmd: list[str]) -> list[str]:
    """Prefix a mine argv with ``ionice -c3 nice -n 10``.

    Mines are background bookkeeping. On familiar (2026-10-20 22:40) a drain
    mine of a 20k-chunk transcript ran while the NVMe was 80-90% busy, and
    realm.db on the same disk held a write lock for 16.7 s. At best-effort
    ``-c2 -n7`` they still read 30-48 MB/s with io PSI at 50-60% (2026-12-12
    09:25), so they run in the idle class. Only the mine and backfill children (backfill_routes): the daemon's
    own /search and API reads stay best-effort. On familiar (kernel 7.0, read
    2026-12-12) every disk runs mq-deadline, which honours the class and, with
    ``prio_aging_expire`` = 10000 ms, promotes an idle request that has waited
    that long, so best-effort traffic cannot hold a mine back indefinitely. That
    is mitigation, not a completion bound, and another scheduler (none, kyber)
    may ignore the class. Both tools exec
    the command, so the child pid (the one the drainer tracks and terminates)
    stays the mine's. Most of a mine's I/O happens inside postgres, which this
    doesn't reach; it covers the mine's own reads, writes and CPU.
    ``PALACE_MINE_LOW_PRIORITY=0`` turns it off. A missing tool is skipped.
    """
    if os.environ.get("PALACE_MINE_LOW_PRIORITY", "1").strip() == "0":
        return cmd
    prefix: list[str] = []
    ionice = shutil.which("ionice")
    if ionice:
        prefix += [ionice, "-c3"]
    nice = shutil.which("nice")
    if nice:
        prefix += [nice, "-n", "10"]
    return prefix + cmd


_floor_warned_at = [0.0]  # monotonic time of the last low-disk drain warning


def _mine_pause_problem() -> "str | None":
    """Why the drain should hold queued mines: the bench lock or PALACE_DISABLE_AUTOMINE, or ``None``.

    The same switches a POST /mine honours. Checked per entry, so setting the lock
    stops a drain pass between two mines (a mine already running finishes)."""
    disabled, why = _automine_disabled()
    if disabled:
        return f"mining disabled ({why})"
    active, why = _bench_lock_active()
    if active:
        return f"bench-active.lock present ({why})"
    return None


def _mine_disk_floor_problem() -> "str | None":
    """Why mining should wait for disk space, or ``None`` when it can go ahead.

    Mines grow the palace's postgres on the host disk. On familiar
    (2026-10-21 02:50) root was at 95% with 13 GB free, and the files changing
    were the palace DB's. Below ``PALACE_MINE_MIN_FREE_GB`` (default 8) free on
    ``PALACE_MINE_FREE_PATH`` (default the DB's host mount, else ``/``), the
    drain requeues instead of spawning, and a blocking ``/mine`` is skipped.
    A floor of 0 turns the check off. If neither path can be stat'ed, mining
    goes ahead.
    """
    raw = os.environ.get("PALACE_MINE_MIN_FREE_GB", "8").strip()
    try:
        floor = float(raw)
    except ValueError:
        floor = 8.0
    if floor <= 0:
        return None
    for path in (os.environ.get("PALACE_MINE_FREE_PATH", "/var/lib/mempalace-db"), "/"):
        try:
            st = os.statvfs(path)
        except OSError:
            continue
        free_gb = st.f_bavail * st.f_frsize / 1024**3
        if free_gb < floor:
            return f"{free_gb:.1f} GB free on {path} is under the {floor:g} GB mining floor"
        return None
    return None


def _mem_available_bytes(path: str = "/proc/meminfo") -> "int | None":
    """MemAvailable in bytes, or ``None`` when it cannot be read."""
    try:
        with open(path, encoding="ascii") as fh:
            for row in fh:
                if row.startswith("MemAvailable:"):
                    return int(row.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


_MEMORY_FLOOR_DEFAULT_GB = 4.0
_memory_floor_warned: "set[str]" = set()


def _mine_memory_floor_gb() -> float:
    """``PALACE_MINE_MIN_AVAIL_GB`` as a finite number of GB >= 0; 0 means off.

    Anything else (not a number, NaN, an infinity, a negative) keeps the 4 GB
    default and is named once in a warning: NaN compares false against every
    reading and would turn the floor off without a word, inf would hold every
    mine for good, and only 0 is documented as off."""
    raw = os.environ.get("PALACE_MINE_MIN_AVAIL_GB", "").strip()
    if not raw:
        return _MEMORY_FLOOR_DEFAULT_GB
    try:
        floor = float(raw)
    except ValueError:
        floor = math.nan
    if math.isfinite(floor) and floor >= 0:
        return floor
    if raw not in _memory_floor_warned:
        _memory_floor_warned.add(raw)
        _log.warning(
            "PALACE_MINE_MIN_AVAIL_GB=%r is not a finite number >= 0; using the %g GB default",
            raw[:40], _MEMORY_FLOOR_DEFAULT_GB,
        )
    return _MEMORY_FLOOR_DEFAULT_GB


def _mine_memory_floor_problem() -> "str | None":
    """Why mining should wait for memory, or ``None`` when it can go ahead.

    A mine child of a large transcript holds over a gigabyte, and its postgres
    backend about as much again. On the palace host (2026-12-20 09:45) a Stop-hook
    drain mine of a 133 MB transcript took 1.4 GB plus a 1.3 GB backend with
    3.3 GB available, and the host began killing other jobs. Below
    ``PALACE_MINE_MIN_AVAIL_GB`` (default 4) of MemAvailable the drain requeues
    instead of spawning, like the disk floor. 0 turns it off; an unreadable
    /proc/meminfo lets the mine go ahead."""
    floor = _mine_memory_floor_gb()
    if floor == 0:
        return None
    avail = _mem_available_bytes()
    if avail is None:
        return None
    avail_gb = avail / 1024**3
    if avail_gb < floor:
        return f"{avail_gb:.1f} GB available is under the {floor:g} GB mining memory floor"
    return None


def _tunnels_for_target(path: Path, requested: "bool | None" = None) -> bool:
    """Whether this mine should rebuild the wing's derived graph.

    The post-mine block (topic tunnels, hallways, entity tunnels) costs
    O(wing), not O(change) — measured on the palace host, a 31-file memory
    sweep spent 29+ min of CPU and 1.6-4.1 GB RSS there while holding the
    exclusive mine lock, with twelve more sweeps queued behind it
    (mempalace#474). Targets that are obviously small should not pay it.

    ``requested`` is the caller's ``tunnels`` field and is TRI-STATE on
    purpose. ``True``/``False`` are honoured exactly — a caller who asked for
    tunnels gets them even on one file, and a caller who declined gets no
    rebuild even on a big tree. ``None`` (omitted) means "you decide", and
    only then does the automatic rule apply: skip for a single file and for a
    ``.claude/projects/*/memory`` sweep, compute otherwise.

    A plain ``bool`` defaulting to True could not support this: it cannot
    distinguish "the caller wants tunnels" from "the caller said nothing", so
    the automatic rule would silently do less than an explicit request asked
    for — the same failure shape as accepting a flag and ignoring it.
    """
    if requested is not None:
        return bool(requested)
    try:
        if path.is_file():
            return False
    except OSError:
        return True
    if fnmatch.fnmatch(str(path).rstrip("/"), _MEMORY_SWEEP_GLOB):
        return False
    return True


def _is_mineable_path(path: Path, mode: str = "convos") -> bool:
    """Bool form of :func:`_mineable_path_problem` — see it for the rules."""
    return _mineable_path_problem(path, mode) is None


def _pending_mines_path() -> str:
    """Location of the jsonl queue that holds /mine requests during rebuild.

    Separate from the silent-save queue because mines are fire-and-forget
    subprocess invocations rather than diary writes — replayed via the
    same /mine subprocess pattern, not _do_silent_save_write.
    """
    palace_path = _mp._config.palace_path
    parent = os.path.dirname(palace_path.rstrip("/")) or os.path.expanduser("~")
    return os.path.join(parent, "palace-daemon-pending-mines.jsonl")


@contextlib.contextmanager
def _pending_mines_lock(path: str):
    """One flock shared by every appender and both renames of the pending file.

    The rename-then-read claim protects a POST whose ``open()`` happens AFTER
    the rename — it lands in a fresh ``pending``. It never protected one that
    was already open: ``_enqueue_pending_mine`` appends from a worker thread,
    and a thread that opened the file before the rename and wrote after the
    read+remove lost its line (reproduced deterministically in review of
    #293). The base ran that window once per pass; the rolling claim runs it
    ``cap`` times per pass, so it is closed rather than documented. Held for
    microseconds: one append, or one rename.
    """
    fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _append_pending_mine_line(path: str, line: str) -> None:
    """Append one queue line under the same lock the drainer's renames take."""
    with _pending_mines_lock(path), open(path, "a", encoding="utf-8") as f:
        f.write(line if line.endswith("\n") else line + "\n")


async def _enqueue_pending_mine(payload: dict) -> None:
    """Append a /mine request payload to the pending-mines queue (off-loop)."""
    path = _pending_mines_path()
    line = json.dumps({"payload": payload, "enqueued_at": datetime.now().isoformat()})
    await asyncio.to_thread(_append_pending_mine_line, path, line)


# mempalace's palace flock is exclusive and non-blocking: a CLI mine that
# finds it held prints this and exits non-zero. Seen from the drainer that is
# contention with an external mine (sweep / manual), not a failed replay.
_LOCK_HELD_MARKER = b"is held by PID"
_LOCK_REQUEUE_MAX = 30  # ~ up to 30 * delay of waiting before giving up
_LOCK_REQUEUE_DELAY_S = 20

# How many deduped targets one drain pass may replay before returning.
#
# The drain used to rename the WHOLE pending file into a single .processing
# batch and replay it sequentially: measured 2026-09-10, 884 entries in one
# pass after a restart, and every /mine posted during it waited hours. The
# cap bounds a pass so entries posted meanwhile get a turn on the next one.
#
# Applied AFTER dedup, deliberately. A captured production queue (142 lines,
# 2026-09-03) held 28 distinct (dir, wing, mode) targets — a cap counting raw
# lines would have spent the batch on 20 copies of one transcript.
_DRAIN_BATCH_DEFAULT = 20

# Largest batch an operator may ask for. Without a ceiling the override is
# a way to silently REMOVE the cap — `MEMPALACE_DRAIN_BATCH=99999999999999`
# parses fine, exceeds any real queue, and restores exactly the
# whole-file-in-one-pass behaviour this function exists to prevent. A
# too-large value is clamped rather than rejected: the operator asked for
# "as many as possible", and that is the biggest answer that is still a cap.
_DRAIN_BATCH_MAX = 500


def _drain_batch_size() -> int:
    """Deduped targets per drain pass; ``MEMPALACE_DRAIN_BATCH`` overrides.

    Read per call rather than at import so an operator can retune a busy
    daemon without a restart (the value is only consulted between passes).
    A missing, unparseable or non-positive value falls back to the default —
    a typo must not turn the cap off — and anything above
    ``_DRAIN_BATCH_MAX`` is clamped to it, because an unbounded override is
    the same failure wearing a plausible number.
    """
    raw = os.environ.get("MEMPALACE_DRAIN_BATCH", "").strip()
    if not raw:
        return _DRAIN_BATCH_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        _log.warning("drain-mine: ignoring non-numeric MEMPALACE_DRAIN_BATCH=%r", raw)
        return _DRAIN_BATCH_DEFAULT
    if value <= 0:
        _log.warning("drain-mine: ignoring non-positive MEMPALACE_DRAIN_BATCH=%r", raw)
        return _DRAIN_BATCH_DEFAULT
    if value > _DRAIN_BATCH_MAX:
        _log.warning(
            "drain-mine: clamping MEMPALACE_DRAIN_BATCH=%r to the %d ceiling",
            raw,
            _DRAIN_BATCH_MAX,
        )
        return _DRAIN_BATCH_MAX
    return value


# Modes whose mines are small: a memory dir or a single document, seconds of
# work. Everything else here is a whole-transcript re-mine, which is the long
# one. Ordering by mode rather than by path shape because a `.jsonl`
# transcript is also "a single file" — the distinction that matters is what
# the mine costs, and that tracks the mode.
_DRAIN_SMALL_MODES = frozenset({"projects"})
# Wings whose mines are small whatever their mode: CHECK palace-secrets' miner control files a two-line
# transcript into palace_probe and waits for it. Queued behind whole-transcript re-mines it was not filed
# within its 20 min on 2026-11-18/19, so the check reported "not measured" instead of a result. The check's own
# transcript in this wing ranks -1, ahead of even the 5-pass escape (Flow 31d7d1dc); other entries in it rank 1:
# see _drain_entry_priority.
_DRAIN_SMALL_WINGS = frozenset({"palace_probe"})

# A low-priority entry deferred this many passes outranks everything.
#
# Priority without a bound is starvation. Today's mix makes that unlikely —
# the small class was 2 of 142 entries in the captured queue — but "unlikely
# given the current mix" is a premise that expires quietly, and an unbounded
# deferral is not a thing to leave resting on it.
_DRAIN_PRIORITY_ESCAPE_DEFERRALS = 5


# The drain's duty cycle (2026-12-24 00:26: the palace-mine-lag drawer lookup, 1.0 s between
# pieces, ran past its 20 s statement timeout while the drain mined big transcripts in pieces
# back to back, about 30 an hour after a restart against 10-13 the day before). The mine
# children already run at idle I/O priority (_low_priority), but most of a piece's reads are
# postgres's, which that priority does not govern. So after a mine of at least
# _DRAIN_COOLDOWN_MIN_MINE_S the drain rests ratio x that mine's time (at most
# _DRAIN_COOLDOWN_MAX_S) before it takes its next entry: at the default ratio 1 a mine of up
# to 120 s is followed by a rest as long, and a longer one by 120 s (capped relief, not a
# general duty-cycle bound). The rest is owed as a deadline, so it carries into the next pass
# and never trails the last mine, and it is taken outside the mine semaphore: a live /mine
# never waits on it. MEMPALACE_DRAIN_COOLDOWN_RATIO (0 to 4; 0 turns it off).
_DRAIN_COOLDOWN_RATIO_DEFAULT = 1.0
_DRAIN_COOLDOWN_RATIO_MAX = 4.0
_DRAIN_COOLDOWN_MIN_MINE_S = 10.0
_DRAIN_COOLDOWN_MAX_S = 120.0
_drain_cooldown_until = 0.0  # a _drain_now() deadline; 0 = nothing owed

# The rest is keyed to the piece's I/O BURST, not its wall time (Sen 2026-12-24 06:33, Flow
# 8846ed23; read-back #1 06:19-06:30: the slow lookups came with blks_read bursts, +607,831
# blocks in one 25 s window beside a 5.47 s lookup, while inside the biggest piece, an 879 MiB
# transcript, they stayed at 0.95-1.66 s). So the drain reads pg_stat_database.blks_read for
# the palace database before and after each mine. The rest is keyed to the RATE of the window's
# reads, not their total (Sen 08:17: a 300 s piece that reads 510k blocks evenly must not rest
# 51 s): the window earns an allowance of _DRAIN_BURST_QUIET_BLOCKS_PER_S (5,000 blocks of 8 KiB =
# about 40 MB/s, under the 607,831 blocks in 25 s, about 24k/s, that came with the slow lookup,
# and over the 510k in 300 s, about 1.7k/s, that did not) for every second it spans, and only the
# blocks above it count: rest = ratio x (blocks - allowance) / _DRAIN_BURST_BLOCKS_PER_S (10,000
# blocks = about 80 MB/s, the rate the 00:31 burst read at: about as long as the disk spent on the
# excess), at most _DRAIN_COOLDOWN_MAX_S. An excess under _DRAIN_BURST_MIN_BLOCKS (about 800 MB)
# earns no rest. The window spans the mine and the wait from its end to the read after, so blocks
# read in that wait get their allowance too. The counter is the database's, so a window counts every
# backend's reads, not only the mine's: that is the load the other readers wait behind. It is
# an approximate load heuristic, not measured disk time: blks_read counts postgres buffer misses
# (the OS cache may serve them), and backends publish their counts periodically, so a busy
# backend's reads can land in the next window (xreview r1 on #445). When either read fails (no
# DSN, postgres down, a timeout, an earlier read still running, a stats reset between them) the
# mine's wall time decides, as before, and the debug log says so.
#
# Where the reads happen (xreview r1 on #445): the read before sits inside _mine_sem just before
# the spawn, so a wait for the slot never counts another mine's reads. The read after is NOT
# taken where the mine returns, which would add a cancellation point between a finished mine and
# the handling of its result (a cancel there would drop a piece owed that only memory holds). The
# mine leaves its measurement pending, and the next turn of the loop settles it inside the same
# try whose cancel handler writes what memory holds, or the end of the pass settles it once
# everything is on disk. A measurement older than _DRAIN_BURST_SETTLE_MAX_S is dropped (the
# wall-time rest stands): a window that long measures more than the mine.
_DRAIN_BURST_BLOCKS_PER_S = 10_000.0
_DRAIN_BURST_QUIET_BLOCKS_PER_S = 5_000.0
_DRAIN_BURST_MIN_BLOCKS = 100_000
_DRAIN_BURST_SETTLE_MAX_S = 30.0
# One read: connect_timeout and statement_timeout bound the usual stalls, the await is bounded by
# _DRAIN_BLKS_READ_TIMEOUT_S, and the thread it runs on is a daemon thread: a read still running
# (a stall no timeout reached) makes the next read unmeasured instead of starting another thread,
# and never holds up the process's exit. "Still running" ends when the thread's work ends, a moment
# before its hand-off to the loop: a new read may start while the old thread only finishes that
# hand-off, which does nothing more than deliver (or drop, to a cancelled or closed waiter).
# The window is an average: a burst then quiet inside one window is judged as the whole window.
_DRAIN_BLKS_READ_TIMEOUT_S = 4.0
_DRAIN_BLKS_READ_SQL = (
    "SELECT blks_read, stats_reset::text FROM pg_stat_database WHERE datname = current_database()"
)
_drain_burst_pending = None  # (counter read before, mine ended, mine seconds) until settled
_drain_blks_running = None  # a threading.Event of the read thread in flight; set when it ends


def _drain_now() -> float:
    return _time.monotonic()


async def _drain_rest(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _drain_lines_not_on_disk(proc_path: str, lines: list) -> list:
    """The lines of ``lines`` that ``proc_path`` does not hold, for a cancel to quarantine.

    Recovery puts back whatever ``.processing`` still holds, so a cancel that also quarantined those
    lines would leave two copies (Flow 1ff03802): the malformed lines a pass parsed stay in the file it
    read until the deferral write or a boundary rewrites it, and either rewrite can fail and leave the
    old file (``_write_processing`` logs an OSError and goes on; xreview r1 on #441). So the file is the
    judge, not the attempt. A file that cannot be read or decoded keeps every line: a double, never a
    loss (xreview r2 on #441: a decode error raised here would make the handler skip both writes)."""
    try:
        with open(proc_path, encoding="utf-8") as f:
            held = {ln.rstrip("\n") for ln in f}
    except (OSError, UnicodeError):
        return list(lines)
    return [ln for ln in lines if ln.rstrip("\n") not in held]


def _quarantine_path(proc_path: str) -> str:
    """A quarantine file name beside ``proc_path`` that no earlier quarantine holds.

    Names were to the second, so a second quarantine in the same second replaced the first file and its lines
    were lost (Flow 87320cb0). The first in a second keeps that name, so whatever globs or sorts ``.failed-*``
    sees no change; later ones add ``-001``, ``-002`` …, which sort after it in the order written up to ``-999``
    (``-1000`` is still a new name, but sorts before ``-101``: xreview r1 on #444). Each drain
    is one coroutine of this one process and quarantines its own ``proc_path``, so no other writer can take
    the name between this check and the rename."""
    return _aside_path(proc_path + ".failed-")


def _aside_path(prefix: str) -> str:
    """``prefix`` plus the second, and ``-001``, ``-002`` … when an earlier file holds that name (see
    ``_quarantine_path``)."""
    base = prefix + datetime.now().strftime("%Y%m%d%H%M%S")
    qpath, n = base, 0
    while os.path.lexists(qpath):
        n += 1
        qpath = f"{base}-{n:03d}"
    return qpath


def _drain_write_pass_lines(path: str, proc_path: str, failed_lines: list, requeue_lines: list) -> bool:
    """Write what a drain pass holds only in memory: failed lines to a quarantine file beside ``proc_path``, entries
    owed again (a lock-held retry, the next piece) appended to the live queue (appends coexist with new /mine posts).
    Clears both lists; True when anything was requeued. The end of a pass calls it, and so does a cancel during the
    rest (xreview r2 on #438), which would otherwise lose them: ``.processing`` holds neither."""
    if failed_lines:
        qpath = _quarantine_path(proc_path)
        _atomic_write_lines(qpath, failed_lines)
        _log.warning("drain-mine: %d entries quarantined at %s", len(failed_lines), qpath)
        failed_lines.clear()
    requeued = bool(requeue_lines)
    if requeued:
        with open(path, "a", encoding="utf-8") as f:
            for ln in requeue_lines:
                f.write(ln + "\n")
        requeue_lines.clear()
    return requeued


def _drain_cooldown_ratio() -> float:
    raw = os.environ.get("MEMPALACE_DRAIN_COOLDOWN_RATIO", "")
    try:
        ratio = float(raw)
    except ValueError:
        return _DRAIN_COOLDOWN_RATIO_DEFAULT
    if not math.isfinite(ratio) or ratio < 0 or ratio > _DRAIN_COOLDOWN_RATIO_MAX:
        return _DRAIN_COOLDOWN_RATIO_DEFAULT
    return ratio


def _drain_cooldown_s(mine_seconds: float) -> float:
    """The rest a mine of ``mine_seconds`` earns: none for a short (or unmeasurable) mine."""
    if not math.isfinite(mine_seconds) or mine_seconds < _DRAIN_COOLDOWN_MIN_MINE_S:
        return 0.0
    return min(_DRAIN_COOLDOWN_MAX_S, _drain_cooldown_ratio() * mine_seconds)


def _drain_burst_cooldown_s(blks_before, blks_after, mine_seconds: float, window_seconds=None) -> float:
    """The rest a mine earns from the blocks its window read above the quiet rate; its wall time only
    when unmeasured.

    ``blks_before``/``blks_after`` are (blks_read, stats_reset) around the mine, or None when a read
    failed. A different stats_reset (xreview r1 on #445: a reset followed by enough reads would
    look like a plain delta) or a counter that went backwards is unmeasured too. ``window_seconds``
    is the time between the two reads (the mine's own time when None); one that is not a finite
    number at least the mine's time is unmeasured as well."""
    def _read(v):
        return v if (isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], int)
                     and not isinstance(v[0], bool)) else None
    before, after = _read(blks_before), _read(blks_after)
    window = mine_seconds if window_seconds is None else window_seconds
    if (before is None or after is None or before[1] != after[1] or after[0] < before[0]
            or not isinstance(window, (int, float)) or isinstance(window, bool) or not math.isfinite(window)
            or not math.isfinite(mine_seconds) or window < max(mine_seconds, 0.0)):
        return _drain_cooldown_s(mine_seconds)
    excess = (after[0] - before[0]) - _DRAIN_BURST_QUIET_BLOCKS_PER_S * window
    if excess < _DRAIN_BURST_MIN_BLOCKS:
        return 0.0
    return min(_DRAIN_COOLDOWN_MAX_S, _drain_cooldown_ratio() * excess / _DRAIN_BURST_BLOCKS_PER_S)


def _drain_lines_not_superseded(files: tuple, lines: list) -> list:
    """The owed ``lines`` whose target no line in ``files`` names, for a cancel to requeue.

    Called after the pass popped those entries, so a line on the live queue or in ``.processing`` for the same
    ``_dedup_key`` is a newer request for it (or, after a failed rewrite, the entry's own line, which recovery
    puts back). The next pass's dedup keeps the line later in the file, so appending the older one would let
    it win. A file or line that cannot be read supersedes nothing: a double, never a loss.

    ``files`` are read oldest first: ``.processing`` before the live queue, whose lines were posted after the claim
    that filled ``.processing`` (CodeRabbit 5063513799 on #447: read the other way, an older claimed request B
    replaced a newer live request C, and the carrier ran B's payload).

    A dropped line's earned priority is not lost (CodeRabbit on #447): when its ``drain_deferrals`` is higher than
    the newer request's, a copy of the NEWER request carrying that count is appended in its place. The next pass's
    dedup keeps the last line's payload and the group's highest count, so the newer request runs, with the count.
    A continuation's ``pieces`` is carried the same way (review 6518012864): the rest of a transcript mined in pieces
    resumes at once on the newer request instead of waiting out the fresh-request interval, and the piece cap
    counts on from where it was. Recovery puts ``.processing`` back before the live queue, so the carrier stays last.

    A re-mine pass line (``origin`` ``"remine"``, pd#403) on disk never supersedes an owed line someone requested:
    the owed line is compared with the last NON-remine line for its key, and is kept only when every disk line for
    the key is a re-mine line, so the hook's extract and limit run (Oracle r1 L3 and r2 on #447). The newer request
    a line is dropped against, and a carrier copies, is that last non-remine line when there is one."""
    queued: dict = {}  # key -> the last disk line for it
    requested: dict = {}  # key -> the last disk line for it that is not a re-mine line
    for name in files:
        try:
            with open(name, encoding="utf-8") as f:
                held = f.readlines()
        except (OSError, UnicodeError):
            continue
        for ln in held:
            key = _owed_line_key(ln)
            if key is not None:
                queued[key] = ln
                if _line_origin(ln) != _INFERRED_ORIGIN:
                    requested[key] = ln
    kept = []
    carried: dict = {}  # key -> (deferrals, pieces, carrier line)
    for ln in lines:
        key = _owed_line_key(ln)
        if key is None or key not in queued:  # a line it cannot key is kept: a raise would skip the write
            kept.append(ln)
            continue
        if key not in requested and _line_origin(ln) != _INFERRED_ORIGIN:
            kept.append(ln)  # appended after the re-mine lines, and #403's dedup prefers it either way round
            continue
        newer_line = requested.get(key, queued[key])
        before = carried.get(key, (0, 0, None))
        earned = max(_line_deferrals(ln), _line_deferrals(newer_line), before[0])
        pieces = max(_line_pieces(ln), _line_pieces(newer_line), before[1])
        if earned > _line_deferrals(newer_line) or pieces > _line_pieces(newer_line):
            newer = json.loads(newer_line)
            if earned > _line_deferrals(newer_line):
                newer["drain_deferrals"] = earned
            if pieces > _line_pieces(newer_line):
                newer["pieces"] = pieces
            carried[key] = (earned, pieces, json.dumps(newer))
    kept.extend(line for _earned, _pieces, line in carried.values())
    return kept


# The ``origin`` of a line the re-mine tail pass queued (pd#403's ``_REMINE_ORIGIN``): an inferred request.
_INFERRED_ORIGIN = "remine"


def _line_origin(line: str):
    """A queue line's ``origin``, or None."""
    try:
        entry = json.loads(line)
        return entry.get("origin") if isinstance(entry, dict) else None
    except Exception:  # noqa: BLE001 - an origin it cannot read is none
        return None


def _line_deferrals(line: str) -> int:
    """A queue line's ``drain_deferrals`` as an int; 0 for anything else."""
    return _line_count(line, "drain_deferrals")


def _line_pieces(line: str) -> int:
    """A queue line's ``pieces`` (a continuation's piece count) as an int; 0 for anything else."""
    return _line_count(line, "pieces")


def _line_count(line: str, field: str) -> int:
    try:
        value = json.loads(line).get(field, 0)
        return value if type(value) is int and value > 0 else 0
    except Exception:  # noqa: BLE001 - a count it cannot read is no count
        return 0


def _owed_line_key(line: str):
    """``_dedup_key`` of a queue line, or None when the line is not JSON, not an entry with a payload dict, or
    its key cannot go in a set (a list or object as a payload value)."""
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):  # too deep to parse is unreadable too (xreview r1 on #447)
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("payload"), dict):
        return None  # only a real payload dict: [] / "" / 0 / false / null are not an empty one (CodeRabbit on #447)
    key = _dedup_key(entry)
    try:
        hash(key)
    except TypeError:
        return None
    return key


def _drain_write_owed_on_cancel(path: str, proc_path: str, failed_lines: list, requeue_lines: list) -> None:
    """A drain pass is being cancelled: what earlier entries owe lives only in memory until the end of the pass,
    so write it before the cancel goes on (xreview r2 on #438). Any error from that write is logged, never
    allowed to turn the cancel into an exception the pass would swallow (Flow b35f6598: not only an OSError).

    The filter and the append run under the appenders' lock (CodeRabbit on #447): a /mine POST for the same target
    that landed between them would sit before the older owed line, which would then win. A lock that cannot be
    taken is logged and the write goes on without it: an unlocked write risks that order, a skipped one loses work.
    An error raised as the lock is released (flock LOCK_UN, the close) is logged too (Oracle r1 on #447)."""
    try:
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(_pending_mines_lock(path))
            except Exception:  # noqa: BLE001
                _log.exception("drain-mine: pending-mines lock unavailable on cancel; writing without it")
            try:
                # Oldest file first: a live-queue line is newer than its .processing copy (CodeRabbit 5063513799).
                requeue_lines[:] = _drain_lines_not_superseded((proc_path, path), requeue_lines)
            except Exception:  # noqa: BLE001 -- the filter only drops doubles: on any error write them all
                _log.exception("drain-mine: superseded filter failed on cancel; every owed line is written")
            try:
                _drain_write_pass_lines(
                    path, proc_path, _drain_lines_not_on_disk(proc_path, failed_lines), requeue_lines
                )
            except Exception:  # noqa: BLE001
                _log.exception("drain-mine: owed entries not written on cancel")
    except Exception:  # noqa: BLE001 -- only the lock's release can raise here
        _log.exception("drain-mine: pending-mines lock release failed on cancel")


def _drain_blks_read_sync():
    """(blks_read, stats_reset) of pg_stat_database for the palace database, or None (no DSN, any error)."""
    try:
        dsn = _postgres_dsn()  # inside: an error from the DSN lookup is logged by class only too
        if not dsn:
            return None
        import psycopg2

        conn = psycopg2.connect(dsn, connect_timeout=2)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '2s'")
                cur.execute(_DRAIN_BLKS_READ_SQL)
                row = cur.fetchone()
        finally:
            conn.close()
        if not row or row[0] is None:
            return None
        return (int(row[0]), row[1])
    except Exception as e:  # noqa: BLE001 (no error of this read may stop the drain); the class only: a DSN can ride in its text
        _log.debug("drain-mine: blks_read unread (%s); the wall-time rest applies", type(e).__name__)
        return None


async def _drain_blks_read():
    """``_drain_blks_read_sync`` on a daemon thread, at most one at a time; None on a timeout or while one runs."""
    global _drain_blks_running
    if _drain_blks_running is not None and not _drain_blks_running.is_set():
        _log.debug("drain-mine: an earlier blks_read still runs; the wall-time rest applies")
        return None
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    ended = threading.Event()

    def _deliver(value):
        if not fut.done():
            fut.set_result(value)

    def _work():
        try:
            value = _drain_blks_read_sync()
        except BaseException:  # noqa: BLE001 (the sync read catches its own; this is the thread's last guard)
            value = None
        finally:
            ended.set()
        try:
            loop.call_soon_threadsafe(_deliver, value)
        except RuntimeError:  # the loop closed meanwhile: nobody waits
            pass

    try:
        threading.Thread(target=_work, name="drain-blks-read", daemon=True).start()
    except Exception as exc:  # noqa: BLE001 (no thread to be had: unmeasured, and no marker that never fires)
        _log.warning("drain-mine: blks_read thread did not start (%s); the wall-time rest applies", type(exc).__name__)
        return None
    _drain_blks_running = ended  # only once it runs (a thread already done leaves it set, which reads as idle)
    try:
        return await asyncio.wait_for(fut, _DRAIN_BLKS_READ_TIMEOUT_S)
    except asyncio.TimeoutError:
        _log.debug("drain-mine: blks_read timed out; the wall-time rest applies")
        return None


async def _drain_settle_burst() -> None:
    """Turn the last mine's pending measurement into its rest: read the counter again and key the
    rest to the blocks between. Cleared first, so a cancel during the read leaves the wall-time
    rest that the mine's end already set; a measurement older than _DRAIN_BURST_SETTLE_MAX_S is
    dropped the same way."""
    global _drain_burst_pending, _drain_cooldown_until
    pending, _drain_burst_pending = _drain_burst_pending, None
    if pending is None:
        return
    blks_before, ended, mine_seconds = pending
    if _drain_now() - ended > _DRAIN_BURST_SETTLE_MAX_S:
        return
    blks_after = await _drain_blks_read()
    # the bound again: the read above can last _DRAIN_BLKS_READ_TIMEOUT_S, past the check before it (Flow 12411088)
    if _drain_now() - ended > _DRAIN_BURST_SETTLE_MAX_S:
        return
    window = mine_seconds + (_drain_now() - ended)  # the before read sat just before the spawn
    _drain_cooldown_until = ended + _drain_burst_cooldown_s(blks_before, blks_after, mine_seconds, window)


def _probe_state_dir() -> str:
    """CHECK palace-secrets' probe dir, as the check computes it (palace_secrets.py state_dir("probe")): the
    check runs as the daemon's user with the same HOME. Read per call, no disk access."""
    root = os.environ.get("PALACE_SECRETS_STATE_DIR") or "~/.local/state/palace-secrets"
    return os.path.normpath(os.path.join(os.path.expanduser(root), "probe"))


def _is_probe_transcript(payload: dict) -> bool:
    """The check's own miner control: wing palace_probe and a dir that is one ``.jsonl`` directly under the probe
    dir, written as probe_start writes it (an absolute, normalised path: no ``..``, ``.`` or doubled slash)."""
    if payload.get("wing") not in _DRAIN_SMALL_WINGS:
        return False
    d = payload.get("dir")
    if not isinstance(d, str) or not os.path.isabs(d) or os.path.normpath(d) != d:
        return False
    head, name = os.path.split(d)
    return name.endswith(".jsonl") and name != ".jsonl" and head == _probe_state_dir()


def _drain_entry_priority(entry: dict) -> int:
    """Sort key for one queue entry; lower runs first.

    -1 the check's probe transcript, 0 an entry deferred _DRAIN_PRIORITY_ESCAPE_DEFERRALS passes, 1 a small
    mode or another palace_probe entry, 2 the rest, 3 the re-mine tail.
    """
    payload = entry.get("payload") or {}
    # Flow 31d7d1dc: ahead of the escape. At 1 the probe sorted behind every escaped entry (0), so 20 or more
    # of them filled a pass ahead of it and a deep backlog could outlast the check's PROBE_WAIT_S. Only the
    # check's own transcript (a .jsonl directly under its probe dir) ranks -1: any key holder can file wing
    # palace_probe, and when every such entry ranked -1 a flood of them kept escaped entries out of every pass
    # (pd#482 Oracle r1: 25 of them + 5 escaped, batch 20, 0 escaped taken). The residual: a key holder who
    # posts dirs under the probe dir still ranks -1; such a mine reads a file there or fails at once, and a
    # palace_probe drawer whose source file is under the probe dir is deleted by the check's next cleanup.
    if _is_probe_transcript(payload):
        return -1
    if int(entry.get("drain_deferrals", 0) or 0) >= _DRAIN_PRIORITY_ESCAPE_DEFERRALS:
        return 0
    # The re-mine tail pass (Flow b459078a) fills idle time: behind every hook entry, still under the
    # escape hatch above, so it cannot starve.
    if entry.get("origin") == _REMINE_ORIGIN:
        return 3
    if payload.get("wing") in _DRAIN_SMALL_WINGS:
        return 1
    return 1 if payload.get("mode", "convos") in _DRAIN_SMALL_MODES else 2


def _split_drain_batch(entries: list) -> tuple:
    """Split ``[(line, entry), ...]`` into (this pass, deferred).

    The batch comes back in priority order — that IS the replay order — and
    the deferred remainder in its original file order, so appending it back
    keeps older entries ahead of anything posted since.
    """
    cap = _drain_batch_size()
    order = sorted(
        range(len(entries)),
        key=lambda i: (_drain_entry_priority(entries[i][1]), i),
    )
    batch = [entries[i] for i in order[:cap]]
    if len(entries) <= cap:
        return batch, []
    taken = set(order[:cap])
    deferred = [entries[i] for i in range(len(entries)) if i not in taken]
    return batch, deferred


# --- skip a re-mine whose source has not moved (daemon#260 item 3) --------
#
# Every checkpoint re-queues the live session's transcript. Replaying one
# whose bytes have not changed since the last SUCCESSFUL mine re-reads,
# re-chunks and re-embeds identical content while holding the palace write
# lock. The witness is (mtime, size), recorded here rather than in mempalace:
# this is the daemon's own scheduling bookkeeping, not palace data.
#
# The witness is captured BEFORE the mine spawns, so it records the state the
# mine read. That ordering is the whole correctness of this: taken afterwards,
# bytes appended by a live session DURING the mine land in the witness without
# having been read, and the next checkpoint skips them — silently, on the
# PreCompact/final save that is likeliest to race a session's last writes.
# Captured first, a concurrent append costs one redundant mine instead.
#
# Stated bound — it is not content identity. An in-place edit preserving both
# mtime and size would be missed. Transcripts are append-only, so that is not
# a shape they take; anything that needs certainty should not be routed
# through the queue's dedup either.
_MINED_STATE_MAX_ENTRIES = 2000


def _mined_state_path() -> str:
    """Sibling of the pending-mines queue; JSON keyed by ``<path>::<mode>``."""
    return os.path.join(
        os.path.dirname(_pending_mines_path()), "palace-daemon-mined-state.json"
    )


def _load_mined_state() -> dict:
    """Read the last-mined witnesses. Any problem reads as "nothing known".

    Bookkeeping that cannot be read must fail toward doing the work, never
    toward skipping it: a corrupt state file costs one redundant mine, a
    state file trusted while broken costs a silently stale palace.
    """
    try:
        with open(_mined_state_path(), encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _prune_mined_state(state: dict) -> dict:
    """Bound the file: it gains a key per transcript and they never stop.

    Only runs once the map is large, so the common pass does no extra stats.
    Entries whose file is gone go first; if that is not enough, the oldest
    recorded mtimes go.
    """
    if len(state) <= _MINED_STATE_MAX_ENTRIES:
        return state
    alive = {}
    for key, value in state.items():
        source = key.rsplit("::", 1)[0]
        try:
            if os.path.exists(source):
                alive[key] = value
        except OSError:
            continue
    if len(alive) <= _MINED_STATE_MAX_ENTRIES:
        return alive
    ranked = sorted(alive.items(), key=lambda kv: float((kv[1] or {}).get("mtime") or 0))
    return dict(ranked[len(ranked) - _MINED_STATE_MAX_ENTRIES :])


def _save_mined_state(state: dict) -> None:
    """Write the witnesses atomically; a failure is logged, never raised.

    The temp file is ``mkstemp``-named rather than a fixed ``<path>.tmp``
    sibling (#275). Two writers sharing one temp name can truncate each
    other's half-written JSON and then ``os.replace`` the wreckage into
    place; a unique name per call makes that impossible for free.

    Latent rather than live today, and verified before being called a fix:
    the daemon runs as a single process (`python main.py`, no uvicorn
    ``--workers``; ``PALACE_MAX_CONCURRENCY`` is an in-process semaphore),
    and this function contains no ``await``, so two saves cannot interleave
    inside one event loop. The exposure is a second process — a future
    worker count above one, or a post-rebuild drain in a separate
    interpreter. Worst case was a truncated file, which
    :func:`_load_mined_state` already tolerates by treating it as "nothing
    known" and re-mining, so this closes a narrow window rather than a leak.

    A unique temp name brings one new obligation the fixed name did not
    have: it must be removed when the write or the replace fails, or a
    failing daemon litters the palace directory with them.
    """
    path = _mined_state_path()
    try:
        directory = os.path.dirname(path) or "."
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".mined-state-", suffix=".tmp")
        # Ownership of the descriptor transfers to the file object, so the
        # wrap gets its own try: if os.fdopen itself raises, nothing has
        # taken the fd and it leaks (measured: fd delta 1 per failure, no
        # stray file — the unlink below was already correct). Closing it in
        # the outer handler instead would risk a double close once fdopen
        # HAS succeeded, and a double close can land on an unrelated
        # descriptor that has since reused the number.
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        try:
            with handle as f:
                json.dump(_prune_mined_state(state), f)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except OSError:
        _log.exception("drain-mine: could not persist mined-state at %s", path)


def _mined_state_key(directory: str, mode: str) -> str:
    return f"{directory}::{mode}"


def _source_witness(directory: str) -> "dict | None":
    """``{"mtime", "size"}`` for a FILE, else ``None``.

    (and ``"ino"``). ``None`` means "no opinion", which callers must treat as "mine it":
    directories are excluded because a directory's mtime says nothing about
    what changed inside it, and a path this host cannot stat may still be
    one the miner can reach through ``PALACE_DAEMON_PATH_MAP``.
    """
    try:
        stat = os.stat(directory)
    except OSError:
        return None
    if not os.path.isfile(directory):
        return None
    # ``ino`` too (Flow b459078a): a rename into place keeps neither inode nor, usually, size and mtime,
    # but when it does keep both, the inode is the only sign the file was replaced.
    return {"mtime": stat.st_mtime, "size": stat.st_size, "ino": stat.st_ino}


_TRANSCRIPT_MODES = frozenset({"convos", "session"})
_deferral_logged_at: dict = {}  # target key -> monotonic time of its last "deferring" log line
_cap_skip_logged_at: dict = {}  # target key -> monotonic time of its last over-cap warning


_MINE_CHUNK_BYTES_DEFAULT = 50 * 1024 * 1024
# Pieces of one entry requeued before the drain stops and says so: a 4 GiB
# transcript (the miner's cap) at the default chunk is 82 pieces.
_PARTIAL_REQUEUE_MAX = 200


def _mine_chunk_bytes() -> int:
    """``PALACE_MINE_CHUNK_BYTES``: a convos source larger than this is mined in
    pieces of about this many new bytes (``mempalace mine --max-new-bytes``).
    0 turns it off; anything but a whole number >= 0 keeps the 50 MB default."""
    raw = os.environ.get("PALACE_MINE_CHUNK_BYTES", "").strip()
    if not raw.isdigit():
        return _MINE_CHUNK_BYTES_DEFAULT
    return int(raw)


def _miner_takes_max_new_bytes() -> bool:
    """Whether the installed mempalace has the bounded read behind
    ``--max-new-bytes``. The mine child runs this same venv's mempalace, and an
    older one exits 2 on the unknown flag, which would fail every large mine."""
    try:
        import mempalace.jsonl_checkpoint as _jc
    except Exception:
        return False
    return callable(getattr(_jc, "read_bounded", None))


def _miner_confines_preview_checkpoints() -> bool:
    """Whether the installed mempalace keeps a preview's checkpoints where ``MEMPALACE_MINE_CHECKPOINT_DIR`` says
    (Flow b2dc41c2): the fork's ``mempalace.jsonl_checkpoint.checkpoint_dir()`` reads it, and no PyPI release has
    the module (docs/mine-preview-wheel-matrix.md). The preview child runs this same venv's mempalace, as for
    ``_miner_takes_max_new_bytes``. ``importlib`` so the module is looked up by its full name."""
    try:
        _jc = importlib.import_module("mempalace.jsonl_checkpoint")
    except Exception as e:  # the 409 is the caller's report; the cause goes to the journal (palace-daemon#169)
        _log.warning("mine preview refused: mempalace.jsonl_checkpoint did not import: %s: %s", type(e).__name__, e)
        return False
    return callable(getattr(_jc, "checkpoint_dir", None))


_STAT_HERE = object()  # _oversized_for_drain's default: no witness was captured, stat the file now


def _oversized_for_drain(directory: str, mode: str, witness: "dict | None | object" = _STAT_HERE) -> bool:
    """Whether a mine of ``directory`` is one the drain cuts into pieces: a convos mine of one FILE over
    ``PALACE_MINE_CHUNK_BYTES``, with a miner that has the bounded read. The drain's own test, in one place.
    ``witness``: the drain passes the stat it took before spawning, so its decision describes what the mine
    reads; a captured None (that stat found nothing) is no, with no second stat (xreview r2 on #436). /mine
    passes none and the file is stat'ed here."""
    chunk = _mine_chunk_bytes()
    if mode != "convos" or chunk <= 0:
        return False
    if witness is _STAT_HERE:
        witness = _source_witness(directory)
    return witness is not None and witness.get("size", 0) > chunk and _miner_takes_max_new_bytes()


def _phase_partial_files(phase_file: str | None) -> int:
    """Files the mine cut short (the phase file's ``partial_files``); 0 when the
    record has no such count (an older miner, an unbounded mine)."""
    rec = _read_mine_phase(phase_file)
    value = rec.get("partial_files") if rec else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def _mine_min_interval_s(mode: str = "convos") -> float:
    """The re-mine debounce for ``mode``, in seconds; 0 turns it off.

    ``convos``: ``PALACE_MINE_MIN_INTERVAL_S`` (default 1800).
    ``session``: ``PALACE_MINE_SESSION_MIN_INTERVAL_S`` (default 21600, 6 h). Each Stop
    queues one transcript in both modes, and a session mine re-reads the whole file to
    rewrite a single manifest drawer (familiar, 2026-12-12: a 479 MB transcript read
    twice ~40 s apart, about once an hour). No code reads the manifest's ``ended_at`` or
    ``exchanges`` as liveness (searched 2026-12-12: palace-daemon, memorypalace,
    plan.realm.watch, realmwatch, dreamteam, lexicon, status, raven, ~/.claude
    scripts and hooks). This throttles session re-mines to at most one per interval; it
    is not a freshness bound (backlog and mine time add to the lag), and a deferred
    entry stays queued. A non-numeric, infinite or NaN value falls back to the default:
    ``inf`` would defer a mined transcript forever.
    """
    if mode == "session":
        name, default = "PALACE_MINE_SESSION_MIN_INTERVAL_S", 21600.0
    else:
        name, default = "PALACE_MINE_MIN_INTERVAL_S", 1800.0
    raw = os.environ.get(name, str(int(default))).strip()
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return max(0.0, value)


def _drain_recently_mined(directory: str, mode: str, state: dict) -> "float | None":
    """Seconds until this transcript may be re-mined, or ``None`` when it can run now.

    A live session appends to its transcript all day, and every checkpoint re-queues it.
    On familiar (2026-10-21) the drainer spawned 381 mines in 13 h, 45 of them of one
    33,443-chunk transcript, a few 20-30 s apart. Each re-mine refreshes every chunk's
    metadata with a non-HOT UPDATE that writes all eight drawer indexes (HNSW included),
    which was most of the NVMe load (mempalace#575). So a transcript mined less than
    ``PALACE_MINE_MIN_INTERVAL_S`` ago waits; it is requeued, never dropped, so the
    newest exchanges land at most one interval late. ``projects`` mines (memory dirs)
    are small and high priority, and are never deferred.
    """
    if mode not in _TRANSCRIPT_MODES:
        return None
    interval = _mine_min_interval_s(mode)
    if interval <= 0:
        return None
    recorded = state.get(_mined_state_key(directory, mode))
    if not isinstance(recorded, dict):
        return None
    at = recorded.get("mined_at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    wait = interval - (_time.time() - at)
    return wait if wait > 0 else None


def _drain_should_skip_unchanged(directory: str, mode: str, state: dict) -> bool:
    """True when this exact source was already mined successfully, unchanged."""
    witness = _source_witness(directory)
    if witness is None:
        return False
    recorded = state.get(_mined_state_key(directory, mode))
    if not isinstance(recorded, dict):
        return False
    if recorded.get("size") != witness["size"] or recorded.get("mtime") != witness["mtime"]:
        return False
    # The inode is compared only while the re-mine tail pass is on (Oracle r1 on pd#403): off, the check is
    # main's, so an identical copy re-delivered under a new inode is skipped as before. A witness written
    # before ``ino`` was recorded matches on size and mtime alone.
    if not _remine_tail.config_from_env().enabled:
        return True
    recorded_ino = recorded.get("ino")
    return not isinstance(recorded_ino, int) or recorded_ino == witness["ino"]


# ── #293: the claim is a bounded ROLLING priority queue, not a frozen batch ──
#
# #261 sorts projects-mode entries first, but only at the moment a batch is
# claimed, and a pass is serial and non-preemptible. Measured 2026-09-18 on the
# deployed daemon: a claim of 20 at 05:35, seven `docs/specs` mines POSTed at
# 07:12 (1h37m later), zero of them in flight, one transcript mine still running
# at 427 s, and the queue growing 178 -> 181 in 37 min. A priority-1 arrival
# waited a FULL PASS — a ≥2.2 h floor — behind re-mines it outranks.
#
# So priority is re-evaluated at every mine boundary instead of once per pass.
#
# ABSORB BY REPLACEMENT, NEVER BY ADDITION. The budget for a pass is still
# `_drain_batch_size()` entries total; a boundary may only swap a not-yet-run
# entry for a better arrival, never grow the pass. Without that the cap stops
# bounding anything and "at most one pass" becomes unbounded.
# `arrivals_absorbed_this_pass` counts from the current pass's start and is
# snapshotted into `arrivals_absorbed_last_pass` when the pass ends. The
# drainer loops back-to-back on a never-empty queue, so a single counter that
# reset at pass start only ever read "this pass so far" and the finished pass's
# total was never observable.
_DRAIN_BOUNDARY_STATE = {
    "last_boundary_merge_at": None,
    "arrivals_absorbed_this_pass": 0,
    "arrivals_absorbed_last_pass": 0,
}


# Drain-mine heartbeat (techempower-org/mempalace#548). On 2026-09-18 a
# drainer-spawned transcript mine sat for 11 h 26 m at ~0 % CPU, 3 GB RSS and
# idle DB connections, held the drainer's only slot all night, and left no log
# line anywhere: the mine logs nothing until it exits, and the drainer only
# waited on communicate(). This makes a running mine observable. It never kills
# anything: the wait is not understood yet, and killing a mine mid-write is
# worse than waiting for it.
#   * every MEMPALACE_DRAIN_HEARTBEAT_S (default 300) an INFO line: target,
#     elapsed, CPU seconds since the previous beat. A mine whose elapsed climbs
#     while its CPU delta stays near zero is the #548 idle class.
#   * once, past MEMPALACE_DRAIN_MINE_BUDGET_S (default 3600), a WARNING.
#   * /mine/status reports the live mine as `active_mine`.
#   * the mine is spawned with MEMPALACE_MINE_PHASE_FILE pointing at a private
#     file it rewrites with its current phase and counts (mempalace#548 ask 1).
#     Each beat reads it, so the line says WHERE an idle mine is waiting
#     (normalize, chunk, file, hallways ...), not just that it is. A mempalace
#     too old to write the file leaves it absent and the beat says "phase ?".
_ACTIVE_MINE_STATE: dict = {}
# The last drain mine whose communicate() RETURNED, whatever its exit code
# (mempalace#618: the Hearth memory card's "last mine"). Set by
# _communicate_with_heartbeat at that point, from the same target and phase file
# the beat reads. A wrapper that is cancelled, or a communicate() that raises,
# writes nothing: the previous record stays. `drawers_added` is the mine's own
# last phase record's `drawers_filed` (the convos miner writes it at `done`);
# None when the mine wrote no such record. In memory only: None until the first
# mine ends after a restart.
_LAST_MINE_STATE: dict = {}
_MINE_PHASE_ENV = "MEMPALACE_MINE_PHASE_FILE"


def _new_mine_phase_file() -> str:
    """A path for one mine's phase file, inside a fresh private directory.

    The directory is mkdtemp's (0700, unpredictable name), so no other local
    user can pre-plant a symlink at the file or at the mine's ``.tmp`` sibling
    -- a bare name in the shared tmpdir could be raced. The mine creates the
    file; :func:`_drop_mine_phase_file` removes the whole directory.
    """
    return os.path.join(tempfile.mkdtemp(prefix="drain-mine-phase-"), "phase.json")


def _drop_mine_phase_file(path: str) -> None:
    """Remove the private directory :func:`_new_mine_phase_file` made.

    Only a directory carrying that prefix is removed: given any other path
    this touches nothing. Without the check, a path whose parent is a shared
    directory would rmtree that directory -- a test perturbation that put
    the file straight in the tmpdir did exactly that to /tmp (2026-10-14).
    """
    parent = os.path.dirname(path)
    if os.path.basename(parent).startswith("drain-mine-phase-"):
        shutil.rmtree(parent, ignore_errors=True)


def _read_mine_phase(path: str | None) -> dict | None:
    """The mine's last phase record, or None when absent or unreadable."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("phase"), str) else None


def _describe_mine_phase(rec: dict | None) -> str:
    if rec is None:
        return "phase ?"
    text = f"phase {rec['phase']}"
    try:
        text += f" for {int(_time.time() - float(rec['since']))}s"
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    if "file" in rec and "files_total" in rec:
        text += f", file {rec['file']}/{rec['files_total']}"
    if "chunks" in rec:
        text += f", {rec['chunks']} chunks"
    return text


def _stack_dump_advice(pid: int, rec: dict | None, phase_file: str | None) -> str:
    """How to get the stack of the running mine ``pid`` (docs/ops/stuck-mine.md).

    A mine that armed its own dump says so in its phase record, and SIGUSR1 then writes every thread's stack next to
    the phase file. In a mine that did not arm it, SIGUSR1's default action ends the process, so the signal is
    advised only for a record of this pid that names this mine's own file. The reader acts later than this is
    written, when the mine may be gone and its pid another process's: the advice says to look again first.
    """
    armed = (
        rec is not None
        and phase_file is not None
        and rec.get("pid") == pid
        and rec.get("stack_signal") == "SIGUSR1"
        and rec.get("stack_file") == f"{phase_file}.stack"
    )
    if armed:
        return (
            f"its own signal: read /mine/status again and, only while active_mine still shows pid {pid} and "
            f"stack_file {phase_file}.stack, `kill -USR1 {pid}` (that pid only, never its process group), then read "
            "the stack_file before the mine ends"
        )
    return f"`py-spy dump --pid {pid}`"


def _env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        _log.warning("drain-mine: ignoring non-numeric %s=%r", name, raw)
        return default
    if value <= 0:
        _log.warning("drain-mine: ignoring non-positive %s=%r", name, raw)
        return default
    return value


def _proc_cpu_seconds(pid: int) -> float | None:
    """utime + stime of a live process from /proc, or None if unreadable."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            stat = f.read()
        fields = stat[stat.rindex(")") + 2:].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def _record_last_mine(target: str, started_at: str, started: float, rc, phase_file: str | None) -> None:
    """Replace _LAST_MINE_STATE with the mine that just ended (mempalace#618)."""
    phase = _read_mine_phase(phase_file)
    added = phase.get("drawers_filed") if phase else None
    _LAST_MINE_STATE.clear()
    _LAST_MINE_STATE.update({
        "source": target,
        "started_at": started_at,
        "at": datetime.now().isoformat(timespec="seconds"),
        "elapsed_s": int(_time.monotonic() - started),
        "rc": rc,
        "drawers_added": added if isinstance(added, int) and not isinstance(added, bool) else None,
        "phase": phase.get("phase") if phase else None,
    })


async def _communicate_with_heartbeat(proc, target: str, phase_file: str | None = None):
    """proc.communicate(), plus a heartbeat and a one-shot budget warning."""
    beat = _env_seconds("MEMPALACE_DRAIN_HEARTBEAT_S", 300.0)
    budget = _env_seconds("MEMPALACE_DRAIN_MINE_BUDGET_S", 3600.0)
    started = _time.monotonic()
    started_at = datetime.now().isoformat(timespec="seconds")
    _ACTIVE_MINE_STATE.clear()
    _ACTIVE_MINE_STATE.update(
        {"target": target, "pid": proc.pid, "started_at": started_at,
         "elapsed_s": 0, "cpu_s": None, "over_budget": False}
    )
    communicate = asyncio.ensure_future(proc.communicate())
    last_cpu = _proc_cpu_seconds(proc.pid)
    warned = False
    try:
        while True:
            done, _ = await asyncio.wait({communicate}, timeout=beat)
            if done:
                result = communicate.result()
                _record_last_mine(target, started_at, started, proc.returncode, phase_file)
                return result
            elapsed = _time.monotonic() - started
            cpu = _proc_cpu_seconds(proc.pid)
            delta = None if cpu is None or last_cpu is None else cpu - last_cpu
            last_cpu = cpu if cpu is not None else last_cpu
            phase = _read_mine_phase(phase_file)
            _ACTIVE_MINE_STATE.update(
                {"elapsed_s": int(elapsed), "cpu_s": None if cpu is None else round(cpu, 1),
                 "phase": phase}
            )
            _log.info(
                "drain-mine: still running %s (pid %s) after %dm; %s CPU s since last beat; %s",
                target, proc.pid, int(elapsed // 60),
                "?" if delta is None else f"{delta:.1f}",
                _describe_mine_phase(phase),
            )
            if not warned and elapsed >= budget:
                warned = True
                _ACTIVE_MINE_STATE["over_budget"] = True
                _log.warning(
                    "drain-mine: %s (pid %s) is over its %dm budget at %dm, %s CPU s in total; "
                    "%s; not killed: dump its stack with %s (#548)",
                    target, proc.pid, int(budget // 60), int(elapsed // 60),
                    "?" if cpu is None else f"{cpu:.0f}",
                    _describe_mine_phase(phase), _stack_dump_advice(proc.pid, phase, phase_file),
                )
    finally:
        if not communicate.done():
            communicate.cancel()
        _ACTIVE_MINE_STATE.clear()


def _entry_pieces(entry: dict) -> int:
    """An entry's ``pieces`` (a continuation's piece count) as an int; 0 for anything else, a bool included."""
    value = entry.get("pieces", 0)
    return value if type(value) is int and value > 0 else 0


def _carry_pieces(kept: dict, dropped: dict) -> None:
    """A dedup keeps the newest entry of a target; it keeps the group's highest ``pieces`` too, as it does
    ``drain_deferrals`` (Oracle delta2 L1 on #447). Recovery puts ``.processing`` before the live queue, so a
    continuation there is followed by a same-target repost, which wins; without this its ``pieces`` was lost, the
    rest of the transcript waited out the fresh-request interval and the piece cap restarted."""
    p = _entry_pieces(dropped)
    if p > _entry_pieces(kept):
        kept["pieces"] = p


def _dedup_key(entry: dict) -> tuple:
    payload = entry.get("payload") or {}
    return (payload.get("dir"), payload.get("wing"), payload.get("mode", "convos"))


def _rebalance_claim(
    owned: list, budget: int, path: str, proc_path: str, held: list = ()
) -> tuple:
    """Merge newly queued entries into the remaining claim and re-sort.

    ``owned`` is the not-yet-run remainder, in run order. ``held`` is
    everything the pass has ALREADY set aside to defer — the initial
    over-cap remainder plus every earlier boundary's displaced entries.
    Returns ``(new_owned, absorbed, displaced)``. Displaced entries are
    handed to the caller to defer ONCE at the end of the pass — see the note
    below on why writing them here corrupts #261's starvation accounting.

    ``.processing`` is rewritten to everything the pass still HOLDS — the
    remainder, ``held``, and this boundary's displaced — so a restart
    mid-pass recovers all of it (#244). The first cut of this wrote only
    ``keep + displaced``: the initially deferred set and earlier boundaries'
    displaced lived in the caller's memory until pass end, and a restart
    inside a ≥2.2 h pass would have lost every one of them (review of #293,
    reproduced: cap 2, six queued, cancel during mine 2 → four lost on the
    head, zero on the base). ``held`` on disk is what makes "written once at
    pass end" safe; without it that rule trades a counter bug for data loss.
    """
    if budget <= 0:
        _write_processing(proc_path, list(owned) + list(held))
        return [], 0, list(owned)

    arrivals: list = []
    merge_path = proc_path + ".merge"
    try:
        # Atomic, and under the appenders' lock: a /mine POST that opens after
        # the rename goes to a fresh `path` and is picked up by the NEXT
        # boundary; one that opened before it holds the lock until its line is
        # written, so the rename waits for it instead of orphaning it.
        with _pending_mines_lock(path):
            os.rename(path, merge_path)
    except OSError:
        merge_path = None
    if merge_path:
        try:
            with open(merge_path, encoding="utf-8") as f:
                for ln in f:
                    if not ln.strip():
                        continue
                    try:
                        e = json.loads(ln)
                    except (json.JSONDecodeError, RecursionError):
                        # RecursionError: a line nested past the parser's depth (Flow 8588c7cd). Uncaught it left
                        # this loop after the rename, and the finally below removed every arrival with it.
                        continue
                    if not isinstance(e, dict):
                        # `"str"`, `[]`, `42`, `null` parse but are not entries;
                        # `_dedup_key` would raise, the outer handler would end
                        # the pass, and the merge file is already gone — taking
                        # every valid arrival in the batch with it.
                        continue
                    arrivals.append((ln, e))
        except OSError:
            arrivals = []
        finally:
            try:
                os.remove(merge_path)
            except OSError:
                pass

    # Dedup arrivals against the claim and against each other, newest wins but
    # the HIGHEST deferral count survives — same rule the pass-level dedup uses,
    # so a target that keeps being reposted while being deferred still escapes.
    owned = list(owned)
    by_key: dict = {}
    owned_at: dict = {}
    for i, (_ln, e) in enumerate(owned):
        by_key[_dedup_key(e)] = e
        owned_at[_dedup_key(e)] = i
    unique_arrivals: list = []
    arrival_at: dict = {}
    for ln, e in reversed(arrivals):
        k = _dedup_key(e)
        prior = by_key.get(k)
        if prior is not None:
            d = max(int(e.get("drain_deferrals", 0) or 0), int(prior.get("drain_deferrals", 0) or 0))
            if prior.get("origin") == _REMINE_ORIGIN and e.get("origin") != _REMINE_ORIGIN:
                # A request someone made replaces the re-mine pass's inferred one: its extract, tunnels and
                # limit are what run (CodeRabbit on pd#403), whether the re-mine line is owned or a newer
                # arrival in the same boundary (Oracle r1 L1). The highest deferral count still survives.
                if d:
                    e["drain_deferrals"] = d
                if k in owned_at:
                    owned[owned_at[k]] = (ln, e)
                else:
                    unique_arrivals[arrival_at[k]] = (ln, e)
                by_key[k] = e
                continue
            if d > int(prior.get("drain_deferrals", 0) or 0):
                prior["drain_deferrals"] = d
            _carry_pieces(prior, e)
            continue
        by_key[k] = e
        arrival_at[k] = len(unique_arrivals)
        unique_arrivals.append((ln, e))
    unique_arrivals.reverse()

    combined = list(owned) + unique_arrivals
    order = sorted(
        range(len(combined)),
        key=lambda i: (_drain_entry_priority(combined[i][1]), i),
    )
    keep_idx = order[:budget]
    keep = [combined[i] for i in keep_idx]
    displaced = [combined[i] for i in range(len(combined)) if i not in set(keep_idx)]
    # NOT written back here. A deferral written mid-pass is re-absorbed by the
    # NEXT boundary — which re-increments its counter every boundary, so a
    # backlog entry reaches #261's escape threshold within one pass and starts
    # outranking the very projects mines this change exists to promote. Caught
    # by #260's own tests. Deferrals are accumulated and written ONCE, at the
    # end of the pass; `.processing` carries ALL of them meanwhile — `held`
    # from earlier plus this boundary's — so a crash still recovers them
    # (#244). `processing` in /mine/status therefore legitimately exceeds the
    # cap mid-pass: it is the remainder plus every deferral the pass holds.
    _write_processing(proc_path, keep + list(held) + displaced)

    owned_ids = {id(e) for _ln, e in owned}
    absorbed = sum(1 for _ln, e in keep if id(e) not in owned_ids)
    _DRAIN_BOUNDARY_STATE["last_boundary_merge_at"] = datetime.now().isoformat(timespec="seconds")
    _DRAIN_BOUNDARY_STATE["arrivals_absorbed_this_pass"] += absorbed
    return keep, absorbed, displaced


def _defer_entries(entries: list, path: str) -> None:
    """Hand entries back to the live queue with the deferral counter bumped."""
    if not entries:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            for _ln, entry in entries:
                carried = dict(entry)
                carried["drain_deferrals"] = int(carried.get("drain_deferrals", 0) or 0) + 1
                f.write(json.dumps(carried) + "\n")
    except OSError:
        _log.warning("drain-mine: could not defer %d entr(ies) back to the queue", len(entries))


def _atomic_write_lines(path: str, lines) -> None:
    """Write ``lines`` (str or bytes) to ``path`` all or nothing: a temp file in the same directory, fsync, then rename.

    The watchdog (#345) can abort the daemon at any instruction; an in-place ``open(path, "w")`` killed
    mid-write leaves a truncated file the next start reads as the whole truth. A rename is atomic on one
    filesystem, so a kill leaves either the old file or the new one (and at most a stray ``.tmp``)."""
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            for ln in lines:
                data = _line_bytes(ln)
                f.write(data if data.endswith(b"\n") else data + b"\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


# The fields both dedups carry into the kept entry (``_carry_pieces``, the deferral max).
_CARRIED_COUNTS = ("pieces", "drain_deferrals")


def _processing_line(line: str, entry: dict) -> str:
    """The line ``.processing`` holds for an entry: the entry as the dedup left it (CodeRabbit 5064316594 on #447).

    Both dedups carry the group's highest ``pieces`` and ``drain_deferrals`` into the kept entry; writing its
    original line dropped them, and a cancel or restart before the target ran lost the counts. An entry the dedup did
    not change keeps its original bytes.

    The carried fields are compared by type too (Oracle delta4 Info, CodeRabbit 5064671443): ``true == 1`` and
    ``1.0 == 1``, so a count the carry raised from ``true`` to 1 compared equal and its old line, which reads back as
    0, was written. When the fallback serialization fails (a line nested near the limit parses in the dedup and fails
    ``json.dumps`` a few frames deeper: CodeRabbit 5064671445), the original line is kept: a ``RecursionError`` here
    escaped ``_write_processing`` after ``_rebalance_claim`` had removed ``.merge``."""
    try:
        old = json.loads(line)
        if old == entry and all(type(old.get(k)) is type(entry.get(k)) for k in _CARRIED_COUNTS):
            return line
    except (ValueError, RecursionError, AttributeError):
        pass
    try:
        return json.dumps(entry)
    except (ValueError, TypeError, RecursionError):
        _log.warning("drain-mine: an entry could not be serialized; .processing keeps its original line")
        return line


def _write_processing(proc_path: str, entries: list) -> None:
    """``.processing`` must describe exactly what the pass still owes (#244)."""
    try:
        _atomic_write_lines(proc_path, [_processing_line(ln, entry) for ln, entry in entries])
    except OSError:
        _log.warning("drain-mine: could not rewrite %s", proc_path)


def _recover_orphaned_processing(path: str, proc_path: str) -> int:
    """Fold a leftover ``.processing`` batch back into the live queue.

    A daemon restart (or crash) mid-drain leaves the renamed batch behind;
    the next drain's rename-then-read would then fail forever and every
    queued hook mine in that batch would be stranded (observed 2026-09-03:
    a 202-queued transcript sat in ``.processing`` across a restart).
    Returns the number of lines recovered.

    Exact only once the capped drain has finished BOTH of its writes: a
    crash between appending the deferred remainder to the live queue and
    rewriting ``.processing`` down to the in-flight batch leaves the
    deferred entries in both files, and recovery folds back the copies that
    are already queued. The next pass's dedup collapses them — duplication,
    never loss, which is the direction this has to fail in.

    The batch goes back BEFORE the live queue, not after it (CodeRabbit 5063513799 on #447): a live line was posted
    after the claim that filled ``.processing``, and the next pass's dedup keeps the LAST line of a target, so
    appending let an older claimed request (and a cancel's carrier ahead of it) lose to its own stale copy. The
    rewrite is atomic and runs under the appenders' lock, so a POST lands before it or after it, never inside. A lock
    that cannot be taken falls back to appending: the order may then be wrong, but no line is lost.
    """
    if not os.path.isfile(proc_path):
        return 0
    try:
        with open(proc_path, encoding="utf-8") as f:
            lines = [ln for ln in f.readlines() if ln.strip()]
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(_pending_mines_lock(path))
                locked = True
            except Exception:  # noqa: BLE001 -- without the lock a rewrite could drop a racing POST: append
                _log.exception("drain-mine: pending-mines lock unavailable on recovery; appending the batch")
                locked = False
            if not locked:
                with open(path, "a", encoding="utf-8") as f:
                    f.writelines(ln if ln.endswith("\n") else ln + "\n" for ln in lines)
            elif lines:
                try:
                    with open(path, encoding="utf-8") as f:
                        live = [ln for ln in f.readlines() if ln.strip()]
                except FileNotFoundError:
                    live = []
                _atomic_write_lines(path, lines + live)
        os.remove(proc_path)
        if lines:
            _log.info("drain-mine: recovered %d orphaned entr%s from %s", len(lines),
                      "y" if len(lines) == 1 else "ies", proc_path)
        return len(lines)
    except OSError:
        _log.exception("drain-mine: could not recover orphaned batch %s", proc_path)
        return 0


# Flow 9f55e3a0 (Oracle delta4 L1 on #447): a drain whose recovery leaves ``.processing`` behind claims nothing,
# since the claim would rename the live queue over the orphaned batch. A failure that clears (EMFILE) costs one pass;
# one that persists (EACCES, EIO, an outside change) stopped every mine, one warning every 20 s for up to ~55 h.
# After this many passes in a row the batch is renamed aside to ``.processing.orphan-<ts>``, kept like a quarantine,
# and the drain claims. /mine/status shows the count while it climbs, and the last file set aside.
# The threshold counts passes, not time: at the drain's cadence about a minute of a persistent fault. Setting a batch
# aside is the one case that gives up replay: its queued mines run only when an operator re-queues them, so the
# ERROR line and /mine/status name the file (Oracle r1 nit a on #472).
_ORPHAN_PROCESSING_PASSES = 3
_MINE_PROCESSING_WEDGE: dict = {
    "stuck_passes": 0,
    "stuck_since": None,
    "last_orphan": None,
    "last_orphaned_at": None,
}


def _set_aside_stuck_processing(proc_path: str) -> bool:
    """Count one more pass that found ``proc_path`` after recovery; True once it has been renamed aside.

    Below the threshold, or when the rename fails, the drain claims nothing this pass."""
    wedge = _MINE_PROCESSING_WEDGE
    wedge["stuck_passes"] += 1
    if wedge["stuck_since"] is None:
        wedge["stuck_since"] = datetime.now().isoformat(timespec="seconds")
    if wedge["stuck_passes"] < _ORPHAN_PROCESSING_PASSES:
        # Recovery failed (EMFILE opening the live queue once the lock was open, an unreadable batch): the claim
        # would rename the live queue over the orphaned batch and lose it (CodeRabbit 5064316599 on #447).
        _log.warning("drain-mine: %s is still there after recovery (%d of %d passes); no claim this pass",
                     proc_path, wedge["stuck_passes"], _ORPHAN_PROCESSING_PASSES)
        return False
    orphan = _aside_path(proc_path + ".orphan-")
    try:
        os.rename(proc_path, orphan)
    except OSError:
        _log.exception("drain-mine: %s could not be recovered for %d passes nor set aside; no claim this pass",
                       proc_path, wedge["stuck_passes"])
        return False
    _log.error("drain-mine: %s could not be recovered for %d passes; set aside at %s (kept, not replayed): "
               "the queue moves on", proc_path, wedge["stuck_passes"], orphan)
    wedge["last_orphan"] = os.path.basename(orphan)
    wedge["last_orphaned_at"] = datetime.now().isoformat(timespec="seconds")
    return True


async def _drain_pending_mines() -> int:
    """Replay queued /mine requests after a rebuild completes.

    Same rename-then-read pattern as _drain_pending_writes — concurrent
    /mine POSTs landing during the drain go to a fresh pending file.
    Each entry is replayed by spawning the same subprocess the live
    /mine endpoint would, gated by _mine_sem. Failed entries are
    quarantined to a timestamped .failed-* file.
    """
    global _drain_cooldown_until, _drain_burst_pending
    path = _pending_mines_path()
    proc_path = path + ".processing"
    _recover_orphaned_processing(path, proc_path)
    if os.path.lexists(proc_path) and not _set_aside_stuck_processing(proc_path):
        return 0
    _MINE_PROCESSING_WEDGE["stuck_passes"] = 0
    _MINE_PROCESSING_WEDGE["stuck_since"] = None
    if not os.path.isfile(path):
        return 0
    try:
        with _pending_mines_lock(path):
            os.rename(path, proc_path)
    except OSError:
        return 0
    count = 0
    _DRAIN_BOUNDARY_STATE["arrivals_absorbed_this_pass"] = 0
    failed_lines: list[str] = []
    requeue_lines: list[str] = []
    # Only rc==0 replays write into this, so a failed mine never suppresses
    # its own retry; each write is flushed immediately (see below).
    mined_state = _load_mined_state()
    try:
        with open(proc_path, encoding="utf-8") as f:
            lines = [ln for ln in f.readlines() if ln.strip()]
        # Dedup queued mines by (dir, wing, mode) — re-mining the same dir
        # is the goal, not running it N times. A storm of hook fires during
        # rebuild may have queued the same target dozens of times; one
        # successful drain replay covers them all.
        seen: dict = {}
        unique_entries: list = []
        for line in reversed(lines):  # keep newest of each (dir, wing, mode)
            try:
                entry = json.loads(line)
                payload = entry.get("payload", {})
                key = (payload.get("dir"), payload.get("wing"), payload.get("mode", "convos"))
                deferrals = int(entry.get("drain_deferrals", 0) or 0)
                if key in seen:
                    # Keep the newest entry but the HIGHEST deferral count of
                    # the group: a target that keeps being re-posted while it
                    # keeps being deferred is exactly the one starving, and
                    # taking the newest copy's count would reset its claim to
                    # the escape hatch on every repost.
                    kept = seen[key]
                    if kept.get("origin") == _REMINE_ORIGIN and entry.get("origin") != _REMINE_ORIGIN:
                        # Except over a re-mine pass's line: an older request someone made wins over the
                        # inferred one (CodeRabbit on pd#403).
                        entry["drain_deferrals"] = max(deferrals, int(kept.get("drain_deferrals", 0) or 0))
                        idx = next(i for i, (_l, e) in enumerate(unique_entries) if e is kept)
                        unique_entries[idx] = (line, entry)
                        seen[key] = entry
                        continue
                    if deferrals > int(kept.get("drain_deferrals", 0) or 0):
                        kept["drain_deferrals"] = deferrals
                    _carry_pieces(kept, entry)
                    continue
                seen[key] = entry
                unique_entries.append((line, entry))
            except (json.JSONDecodeError, AttributeError, RecursionError):
                # RecursionError: a line nested past the parser's depth (Flow 8588c7cd).
                # AttributeError: valid JSON that is not an object (`42`,
                # `null`, `[]`). Uncaught it ended the pass with `.processing`
                # left in place — and recovery re-queued the same line, so the
                # drainer stalled on it forever. Quarantine it like bad JSON.
                failed_lines.append(line)
        # Replay in original order
        unique_entries.reverse()

        # Cap the pass and order it, then hand the remainder straight back to
        # the live queue so /mine posts landing during this pass share the
        # next one instead of waiting out the whole backlog (daemon#260).
        unique_entries, deferred_entries = _split_drain_batch(unique_entries)
        # Held, not written (#293): a deferral written now is re-absorbed by the
        # first boundary merge and re-deferred at every one after, inflating its
        # counter until it escapes. Written once when the pass ends; carried in
        # .processing until then so a crash recovers it.
        pass_deferred: list = list(deferred_entries)
        if deferred_entries:
            _write_processing(proc_path, unique_entries + deferred_entries)
            _log.info(
                "drain-mine: replaying %d of %d queued target(s); %d deferred to the next pass",
                len(unique_entries),
                len(unique_entries) + len(deferred_entries),
                len(deferred_entries),
            )
        # Module-level _MINE_VALID_* sets, shared with the live /mine
        # endpoint — apply them on replay too so a queue entry can't smuggle
        # through a value the live endpoint would reject, and the two paths
        # can't drift (Copilot findings on jphein/palace-daemon#4 and #5).
        # #293: rolling claim. `finally` (not the loop tail) because the body
        # below `continue`s on several validation paths, and a boundary merge
        # they skipped would let a priority-1 arrival wait behind them.
        owned = list(unique_entries)
        _cap = _drain_batch_size()
        consumed = 0
        floor_logged = _time.monotonic() - _floor_warned_at[0] < 300  # one line per 5 min
        while owned:
            # The duty cycle: the rest an earlier long mine earned, taken before
            # this entry is popped (a cancel here leaves it in .processing, which
            # the last boundary wrote) and before every floor, pause and lock
            # check below (xreview r1 on #438: a 120 s rest must not outrun the
            # disk floor). Outside _mine_sem: a live /mine never waits on it.
            try:
                # the last mine's read after, where a cancel is handled (below)
                await _drain_settle_burst()
                owed = _drain_cooldown_until - _drain_now()
                if owed > 0:
                    await _drain_rest(min(owed, _DRAIN_COOLDOWN_MAX_S))
            except asyncio.CancelledError:
                _drain_write_owed_on_cancel(path, proc_path, failed_lines, requeue_lines)
                raise
            line, entry = owned.pop(0)
            consumed += 1
            cancelling = False
            try:
                # Low disk, the bench lock, or PALACE_DISABLE_AUTOMINE: put the
                # entry back for a later pass instead of spawning. Not
                # quarantined; it runs once the pause ends. The lock and the
                # switch used to stop only new POST /mine and the watcher, so
                # queued mines kept running behind them (2026-11-17: 71,717
                # drawers wiped after the lock was set).
                floor_problem = _mine_disk_floor_problem() or _mine_memory_floor_problem() or _mine_pause_problem()
                if floor_problem:
                    requeue_lines.append(json.dumps(entry))
                    if not floor_logged:
                        _log.warning("drain-mine: pausing, %s; entries requeued", floor_problem)
                        floor_logged = True
                        _floor_warned_at[0] = _time.monotonic()
                    continue
                payload = entry["payload"]
                raw_dir = payload.get("dir")
                if not isinstance(raw_dir, str) or not raw_dir:
                    _log.warning("drain-mine: skipping entry — invalid 'dir'")
                    continue
                # A re-mine tail entry already holds the daemon-side path (it came from the witness
                # map, which records translated paths); every other entry is in the client's namespace.
                if entry.get("origin") == _REMINE_ORIGIN:
                    directory = raw_dir
                else:
                    directory = _translate_client_path(raw_dir)
                dir_path = Path(directory)
                # Same path-shape gate as /mine (absolute + no traversal).
                if not dir_path.is_absolute() or ".." in dir_path.parts:
                    _log.warning(
                        "drain-mine: skipping %s — non-absolute or contains '..'", raw_dir
                    )
                    continue
                wing = payload.get("wing", "general")
                mode = payload.get("mode", "convos")
                # Mode is validated BEFORE the filesystem gate because the
                # gate's answer depends on it (projects mode accepts one
                # document, convos/session only a .jsonl), and a cheap
                # membership test should not run after a stat anyway.
                if mode not in _MINE_VALID_MODES:
                    _log.warning("drain-mine: skipping %s — invalid mode %r", directory, mode)
                    continue
                problem = _mineable_path_problem(dir_path, mode)
                if not problem and entry.get("origin") == _REMINE_ORIGIN and not _is_regular_file(directory):
                    # A re-mine refreshes ONE witnessed transcript; it never becomes a directory mine, whatever
                    # replaced the file after it was queued (CodeRabbit on pd#403).
                    problem = "a re-mine entry that is no longer one regular file"
                if problem:
                    _log.warning("drain-mine: skipping %s — %s", directory, problem)
                    continue
                if _drain_should_skip_unchanged(directory, mode, mined_state):
                    # Unchanged since its last successful mine: re-embedding
                    # identical bytes is the whole cost with none of the
                    # benefit, and it holds the palace write lock (#260).
                    _log.info(
                        "drain-mine: skipping %s (%s) — unchanged since last successful mine",
                        directory,
                        mode,
                    )
                    continue
                # A piece under way (an entry requeued after a partial mine) is
                # not a new Stop: it continues without waiting out the interval.
                pieces = entry.get("pieces", 0)
                pieces = pieces if isinstance(pieces, int) and not isinstance(pieces, bool) else 0
                wait = None if pieces > 0 else _drain_recently_mined(directory, mode, mined_state)
                if wait is not None:
                    requeue_lines.append(json.dumps(entry))
                    key = _mined_state_key(directory, mode)
                    if _time.monotonic() - _deferral_logged_at.get(key, -1e9) >= 600:
                        _deferral_logged_at[key] = _time.monotonic()
                        _log.info(
                            "drain-mine: deferring %s (%s): mined recently, next in %ds",
                            directory, mode, int(wait),
                        )
                    continue
                extract = payload.get("extract")
                if extract is not None and extract not in _MINE_VALID_EXTRACTS:
                    _log.warning(
                        "drain-mine: skipping %s — invalid extract %r", directory, extract
                    )
                    continue
                limit = payload.get("limit")
                if limit is not None:
                    try:
                        limit = int(limit)
                    except (TypeError, ValueError):
                        _log.warning(
                            "drain-mine: skipping %s — invalid limit %r", directory, limit
                        )
                        continue
                over = (
                    _instruments.transcript_over_cap(directory)
                    if mode in _TRANSCRIPT_MODES else None
                )
                if over is not None:
                    # The miner skips a file over its cap and still exits 0,
                    # so spawning it only records a mine that read nothing
                    # (a 601 MB transcript, 2026-11-04). Say so instead, and
                    # leave no witness so the file mines once the cap allows.
                    key = _mined_state_key(directory, mode)
                    if _time.monotonic() - _cap_skip_logged_at.get(key, -1e9) >= 3600:
                        _cap_skip_logged_at[key] = _time.monotonic()
                        _log.warning(
                            "drain-mine: NOT mining %s (%s): %d MB is over the miner's "
                            "%d MB cap, so its new content is not reaching the palace",
                            directory, mode, over[0] // (1024 * 1024),
                            over[1] // (1024 * 1024),
                        )
                    continue
                # Stat BEFORE spawning: the witness has to describe what this
                # mine READ, not what it left behind. A session appending while
                # its checkpoint mine runs would otherwise have those bytes
                # baked into the witness without the mine ever seeing them, and
                # the next checkpoint would find the file "unchanged" and skip
                # the tail. Captured here, a concurrent append costs one
                # redundant mine instead of a silently missing tail.
                pre_mine_witness = _source_witness(directory)
                mempalace_bin = os.path.join(os.path.dirname(sys.executable), "mempalace")
                cmd = [mempalace_bin, "mine", directory, "--mode", mode, "--wing", wing]
                # Re-apply optional fields the original /mine accepted but
                # the prior drain dropped silently (Copilot finding on #4).
                if extract:
                    cmd += ["--extract", extract]
                if limit:
                    cmd += ["--limit", str(limit)]
                chunk = _mine_chunk_bytes()
                if _oversized_for_drain(directory, mode, pre_mine_witness):
                    # Mined in pieces: this mine parses about `chunk` new bytes
                    # and checkpoints there; a partial result is requeued below.
                    cmd += ["--max-new-bytes", str(chunk)]
                if not _tunnels_for_target(dir_path, payload.get("tunnels")):
                    cmd += ["--no-tunnels"]
                    _log.info(
                        "drain-mine: %s — skipping the derived-graph rebuild "
                        "(tunnels=%r)", directory, payload.get("tunnels"),
                    )
                async with _mine_sem:
                    # Again, now the slot is ours: a lock or switch set while this
                    # entry waited for the semaphore holds it too (xreview #334 r1).
                    # The check narrows the window to the spawn itself; a mine
                    # that has started runs to its end.
                    late_pause = _mine_pause_problem() or _mine_memory_floor_problem()
                    if late_pause:
                        requeue_lines.append(json.dumps(entry))
                        _log.warning("drain-mine: pausing, %s; entry requeued", late_pause)
                        continue
                    # The needle wait first (up to NEEDLE_WAIT_S after a start): reads other
                    # backends make during it are not this mine's. Then the read before.
                    await _await_needles()
                    blks_before = await _drain_blks_read()
                    # And once more after those waits, just before the spawn: a lock set
                    # while the read waited holds this mine (CodeRabbit on #445). A narrower
                    # window, not a handshake: a lock set after this check still lets
                    # this one spawn run.
                    late_pause = _mine_pause_problem() or _mine_memory_floor_problem()
                    if late_pause:
                        requeue_lines.append(json.dumps(entry))
                        _log.warning("drain-mine: pausing, %s; entry requeued", late_pause)
                        continue
                    phase_file = _new_mine_phase_file()
                    try:
                        proc = await _spawn_mine(cmd, {_MINE_PHASE_ENV: phase_file})
                    except BaseException:
                        # A failed spawn (missing binary, ENOMEM) would
                        # otherwise leak the private directory.
                        _drop_mine_phase_file(phase_file)
                        raise
                    # Track for lifespan shutdown cleanup (#136 problem B).
                    # active_mines may be None during the at-startup drain
                    # call (before lifespan startup completes); the post-
                    # rebuild /repair drain has it populated.
                    active_mines = getattr(app.state, "active_mines", None)
                    if active_mines is not None:
                        active_mines.add(proc)
                    partial_files = 0
                    mine_started = _drain_now()
                    try:
                        stdout, stderr = await _communicate_with_heartbeat(
                            proc, directory, phase_file
                        )
                        partial_files = _phase_partial_files(phase_file)
                    finally:
                        ended = _drain_now()
                        # the wall-time rest stands when the mine raised or was
                        # cancelled (no await in a finally a cancel runs through)
                        _drain_cooldown_until = ended + _drain_cooldown_s(ended - mine_started)
                        if active_mines is not None:
                            active_mines.discard(proc)
                        _drop_mine_phase_file(phase_file)
                        _instruments.invalidate_source(directory)
                        _STATUS_SNAPSHOT.invalidate()
                # A mine that returned: the blocks its window read decide its rest,
                # settled by the next turn of the loop or the end of the pass (no
                # await here: see _DRAIN_BURST_SETTLE_MAX_S's comment).
                _drain_burst_pending = (blks_before, ended, ended - mine_started)
                if proc.returncode == 0 and partial_files:
                    # A prefix was filed and checkpointed; the rest is owed. No
                    # witness (the source is not mined yet), and the entry goes
                    # back on the queue, never dropped or quarantined.
                    count += 1
                    if pieces + 1 <= _PARTIAL_REQUEUE_MAX:
                        entry["pieces"] = pieces + 1
                        requeue_lines.append(json.dumps(entry))
                        _log.info(
                            "drain-mine: %s mined in part (piece %d); requeued for the rest",
                            directory, pieces + 1,
                        )
                    else:
                        _log.warning(
                            "drain-mine: %s still partial after %d pieces; not requeued, "
                            "the next mine of it continues from its checkpoint",
                            directory, pieces + 1,
                        )
                elif proc.returncode == 0:
                    count += 1
                    if pre_mine_witness is not None:
                        mined_state[_mined_state_key(directory, mode)] = {
                            **pre_mine_witness, "mined_at": _time.time(),
                            # What was ASKED, so the re-mine tail pass (Flow b459078a) can queue
                            # this file again the same way after its session has ended.
                            **_witness_request(payload),
                        }
                        # Flushed HERE, after each successful mine, not once
                        # at the end of the pass. The end-of-pass version was
                        # sized against a pass I assumed took seconds; a real
                        # pass runs 20 transcript mines and was measured at
                        # 24+ minutes, so a restart mid-pass discarded up to
                        # 20 witnesses and the file did not appear at all
                        # until the first pass finished. Still only costing
                        # redundant re-mines, but a needless cost the wave's
                        # own final deploy would have paid.
                        #
                        # Affordable at N=1, measured rather than assumed:
                        # saving a full 2000-key map is 6.2 ms (279 KB) and
                        # the prune scan 2.7 ms, against ~70 s per mine —
                        # about 0.009% of the work it is protecting.
                        _save_mined_state(mined_state)
                elif _LOCK_HELD_MARKER in (stderr or b""):
                    # An external CLI mine (a sweep, a manual `mempalace mine`)
                    # holds the palace flock. That is contention, not failure:
                    # put the entry back for the next drain pass instead of
                    # quarantining it — otherwise every hook ingest that lands
                    # during a sweep is silently lost.
                    tries = int(entry.get("lock_retries", 0)) + 1
                    if tries <= _LOCK_REQUEUE_MAX:
                        entry["lock_retries"] = tries
                        requeue_lines.append(json.dumps(entry))
                        _log.info(
                            "drain-mine: palace lock held by another process; requeued %s (try %d)",
                            directory,
                            tries,
                        )
                    else:
                        _log.warning("drain-mine: giving up on %s after %d lock retries", directory, tries)
                        failed_lines.append(line)
                        _remine_hold_failed(entry)
                else:
                    _log.warning(
                        "drain-mine: replay returned %s for %s\n  stderr: %s",
                        proc.returncode,
                        directory,
                        _stderr_excerpt(stderr),
                    )
                    failed_lines.append(line)
                    _remine_hold_failed(entry)
            except asyncio.CancelledError:
                # A cancel between the pop and the mine's result (the slot wait, the
                # needle wait, the read before, the spawn, the mine itself: every await
                # in this block comes before its outcome is recorded) leaves the entry
                # owed. It goes back on the queue; the boundary below then rewrites
                # .processing without it (Flow ab227c3c; xreview r4 on #445).
                requeue_lines.append(json.dumps(entry))
                cancelling = True
                raise
            except Exception:
                _log.exception("drain-mine: entry replay raised")
                failed_lines.append(line)
                _remine_hold_failed(entry)
            finally:
                try:
                    # Budget is entries CONSUMED, matching #261's "deduped targets
                    # per drain pass" — a boundary may swap what is left, never add
                    # to it, so a pass still runs at most `_cap` entries.
                    owned, _absorbed, _displaced = _rebalance_claim(
                        owned, _cap - consumed, path, proc_path, pass_deferred
                    )
                    pass_deferred.extend(_displaced)
                    if _absorbed:
                        _log.info(
                            "drain-mine: boundary absorbed %d higher-priority arrival(s); "
                            "%d entr(ies) still owed this pass",
                            _absorbed,
                            len(owned),
                        )
                except Exception:
                    if not cancelling:
                        raise
                    # never in place of the cancel (xreview r5 on #445): an error
                    # here would replace it, and the pass's except Exception would
                    # swallow it, so the drainer ran on through a shutdown
                    _log.exception("drain-mine: boundary failed during a cancel; the cancel goes on")
                finally:
                    if cancelling:
                        # After the boundary rewrite, so what .processing holds is
                        # what it will hold: a line it no longer holds is written here
                        # (xreview r4 on #445: decided before, a malformed line
                        # dropped by the rewrite was in neither place).
                        _drain_write_owed_on_cancel(path, proc_path, failed_lines, requeue_lines)
        if pass_deferred:
            _defer_entries(pass_deferred, path)
            _log.info(
                "drain-mine: %d entr(ies) deferred to the next pass", len(pass_deferred)
            )
        if _drain_write_pass_lines(path, proc_path, failed_lines, requeue_lines):
            await asyncio.sleep(_LOCK_REQUEUE_DELAY_S)
        os.remove(proc_path)
        # the pass's last mine: everything is on disk now, so a cancel here loses nothing
        await _drain_settle_burst()
    except Exception:
        _log.exception("drain-mine: read failed; leaving %s in place", proc_path)
    finally:
        _DRAIN_BOUNDARY_STATE["arrivals_absorbed_last_pass"] = _DRAIN_BOUNDARY_STATE[
            "arrivals_absorbed_this_pass"
        ]
    return count


_mine_drain_task: "asyncio.Task | None" = None
# set by the post-repair pass: the background loop stops at its next pass boundary (CodeRabbit on #449)
_mine_drain_yield = False


def _kick_mine_drain() -> None:
    """Ensure one background task is draining the pending-mines queue.

    Background /mine requests append to the queue and return 202; this
    starts a drainer if none is running. The drainer loops because entries
    that arrive while a batch is processing land in a fresh queue file
    (rename-then-read), and stops when the queue is empty. Serialised on
    _mine_sem like every other mine, so it never races a live /mine.
    """
    global _mine_drain_task
    if _mine_drain_task is not None and not _mine_drain_task.done():
        return

    async def _loop():
        try:
            for _ in range(10_000):  # bound: never spin forever on a stuck queue
                if _mine_drain_yield:
                    return  # the post-repair pass is waiting for this boundary
                if _repair_state.get("in_progress") and _repair_state.get("mode") == "rebuild":
                    return  # the post-repair drain takes over
                drained = await _drain_pending_mines()
                if not os.path.isfile(_pending_mines_path()):
                    return
                if drained == 0:
                    # nothing claimed or nothing due (a pass that cannot rename the queue returns at once):
                    # pace the next try, never spin (CodeRabbit on #449)
                    await asyncio.sleep(_LOCK_REQUEUE_DELAY_S)
        except Exception:
            _log.exception("mine-drain: background drainer raised")

    _mine_drain_task = asyncio.get_running_loop().create_task(_loop())


async def _drain_pending_mines_alone() -> int:
    """One drain pass that no other pass overlaps (Flow cc518ac8): wait out the background drainer (it checks for a
    rebuild only between passes, so a pass begun before one runs on), then run the pass AS the drainer task, so a
    /mine kick meanwhile sees it running and starts nothing. Two passes at once would share ``.processing``. A kick
    that returned meanwhile left its entry queued, so when the pass ends with the queue still there it starts the
    background drainer, one pass at a time as before (CodeRabbit on #449). The drainer is asked to stop at its next
    pass boundary, so this waits out one pass, never the whole loop: a debounced entry keeps the loop going for
    hours (CodeRabbit on #449)."""
    global _mine_drain_task, _mine_drain_yield
    _mine_drain_yield = True
    try:
        while _mine_drain_task is not None and not _mine_drain_task.done():
            try:
                await asyncio.shield(_mine_drain_task)
            except Exception:  # noqa: BLE001 (the drainer logs its own failure; this pass still runs)
                pass
    finally:
        _mine_drain_yield = False
    task = asyncio.get_running_loop().create_task(_drain_pending_mines())
    _mine_drain_task = task
    try:
        return await task
    finally:
        if os.path.isfile(_pending_mines_path()):
            _kick_mine_drain()


# ── Flow b459078a: re-mine a transcript's tail after its session ends ─────────
#
# A producer, not a second miner: the pass appends stale transcripts to the pending-mines queue and the
# drain mines them under every rule it has. Pure selection logic is in remine_tail.py.
_REMINE_ORIGIN = "remine"
_REMINE_STATE = _remine_tail.PassState()
_REMINE_STATUS: dict = {}
_remine_task: "asyncio.Task | None" = None

# The fields of a /mine request the drain records in a witness (the caller's own values, as asked).
_WITNESS_REQUEST_FIELDS = ("wing", "extract", "tunnels", "limit")  # limit: a re-mine keeps the caller's bound


def _witness_request(payload: dict) -> dict:
    return {k: payload[k] for k in _WITNESS_REQUEST_FIELDS if payload.get(k) is not None}


# A hook does not post a transcript under this size (mempalace hooks_cli._ingest_transcript).
_HOOK_MIN_TRANSCRIPT_BYTES = 100


def _remine_path_problem(path: str, mode: str) -> "str | None":
    """The gates a hook mine of ``path`` would meet, checked again at queue time; ``None`` = may queue.

    Being in the witness map once is not enough: a rule can change after the file was mined. These are
    the hook's transcript validator (suffix, no traversal, at least 100 bytes), the gates POST /mine and
    the drain apply (absolute, no traversal, ``_mineable_path_problem`` for the mode), and the miner's own
    single-file skips (a symlink, a non-regular file). There is no path-based private-path guard in the
    daemon or the miner to apply (searched 2026-12-16); private content is routed by the miner's content
    markers inside the mine, which a re-mine runs unchanged.
    """
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        return "non-absolute or contains '..'"
    if p.suffix.lower() not in (".jsonl", ".json"):
        return f"suffix {p.suffix or '<none>'} is not a transcript"
    if p.is_symlink():
        return "a symlink (the miner skips those)"
    problem = _mineable_path_problem(p, mode)
    if problem:
        return problem
    try:
        if p.stat().st_size < _HOOK_MIN_TRANSCRIPT_BYTES:
            return f"under {_HOOK_MIN_TRANSCRIPT_BYTES} bytes (a hook does not post those)"
    except OSError as e:
        return f"stat failed: {e.strerror or e}"
    return None


def _is_regular_file(path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _remine_hold_failed(entry) -> None:
    """A re-mine entry's mine failed: its backoff runs from now (CodeRabbit on pd#403). Never raises."""
    try:
        if not isinstance(entry, dict) or entry.get("origin") != _REMINE_ORIGIN:
            return
        payload = entry.get("payload") or {}
        path, mode = payload.get("dir"), payload.get("mode", "convos")
        if isinstance(path, str) and isinstance(mode, str):
            _remine_tail.hold_failed(_REMINE_STATE, path, mode, _remine_tail.config_from_env())
    except Exception:  # noqa: BLE001 - bookkeeping; the failure itself is already recorded
        _log.exception("remine: could not hold a failed entry")


def _remine_over_cap(path: str) -> bool:
    return _instruments.transcript_over_cap(path) is not None


def _remine_wing_lookup(path: str) -> tuple:
    """``(wing, None)`` when every drawer of ``path`` is in one wing, else ``(None, reason)``.

    For a witness written before the drain recorded the wing. Two indexed lookups on ``source_file``
    (mempalace#567): one drawer's wing, then any drawer of the same file in another wing. Never a guess.
    """
    try:
        col = _mp._get_collection()
        if col is None:
            return None, "no_wing"
        first = col.get(where={"source_file": path}, limit=1, include=["metadatas"])
        metas = first.get("metadatas") or []
        wing = (metas[0] or {}).get("wing") if metas else None
        if not isinstance(wing, str) or not wing:
            return None, "no_wing"
        other = col.get(
            where={"$and": [{"source_file": path}, {"wing": {"$ne": wing}}]},
            limit=1,
            include=["metadatas"],
        )
        if other.get("ids"):
            return None, "wing_ambiguous"
        return wing, None
    except Exception as e:
        _log.warning("remine: wing lookup failed for %s: %s", path, e)
        return None, "no_wing"


def _queue_is_busy() -> bool:
    """True while hook mines are queued or a drain is running: the pass only fills idle time."""
    path = _pending_mines_path()
    for p in (path, path + ".processing"):
        try:
            if os.path.getsize(p) > 0:
                return True
        except OSError:
            continue
    task = _mine_drain_task
    return task is not None and not task.done()


async def _remine_pass(cfg: "_remine_tail.Config | None" = None) -> dict:
    """One pass: queue the transcripts whose tail never reached the palace. Returns its status."""
    cfg = cfg or _remine_tail.config_from_env()
    status: dict = {"enabled": cfg.enabled, "interval_s": cfg.interval_s, "last_pass_at": _time.time()}
    # The status carries a fixed code, never the reason's text: a disk-floor or bench-lock reason can name a path
    # (CodeRabbit on pd#403). The text goes to the log.
    paused = None
    floor = _mine_disk_floor_problem()
    pause = None if floor else _mine_pause_problem()
    if floor:
        paused = "disk_floor"
    elif pause:
        paused = "mining_paused"
    elif _repair_state.get("in_progress") and _repair_state.get("mode") == "rebuild":
        paused = "rebuild"
    if paused:
        _log.info("remine: pass skipped, %s", floor or pause or "a rebuild is in progress")
        status["skipped_reason"] = f"paused: {paused}"
    elif _queue_is_busy():
        status["skipped_reason"] = "queue busy"
    if "skipped_reason" in status:
        _REMINE_STATUS.clear()
        _REMINE_STATUS.update(status)
        return status
    state = await asyncio.to_thread(_load_mined_state)
    # One read slot for the selection: its legacy-wing lookups open the collection, and _exclusive_palace takes
    # every read slot, so it never runs while a lookup does (CodeRabbit on pd#403; it matters for a Chroma palace).
    async with _read_sem:
        targets, counters = await asyncio.to_thread(
            _remine_tail.select,
            state,
            cfg,
            _REMINE_STATE,
            problem=_remine_path_problem,
            over_cap=_remine_over_cap,
            wing_lookup=_remine_wing_lookup,
        )
    path = _pending_mines_path()
    appended: list = []
    try:
        await _remine_append(path, targets, appended)
    finally:
        # What was written is held and drained even when a later append failed: the next pass would find the
        # queue non-empty and skip as "queue busy", stranding it (CodeRabbit on pd#403).
        _remine_tail.hold(_REMINE_STATE, appended, cfg)
        if appended:
            _kick_mine_drain()
    targets = appended
    if targets:
        _log.info(
            "remine: queued %d transcript tail(s) (%d stale of %d scanned)",
            len(targets), counters["stale"], counters["scanned"],
        )
    status.update(counters)
    _REMINE_STATUS.clear()
    _REMINE_STATUS.update(status)
    return status


async def _remine_append(path: str, targets: list, appended: list) -> None:
    """Append one queue line per target, recording each in ``appended`` once it is written."""
    for t in targets:
        payload = {"dir": t.path, "wing": t.wing, "mode": t.mode}
        for k in ("extract", "tunnels", "limit"):
            if t.record.get(k) is not None:
                payload[k] = t.record[k]
        line = json.dumps(
            {"payload": payload, "enqueued_at": datetime.now().isoformat(), "origin": _REMINE_ORIGIN}
        )
        await asyncio.to_thread(_append_pending_mine_line, path, line)
        appended.append(t)


async def _remine_loop(cfg: "_remine_tail.Config") -> None:
    """Every ``cfg.interval_s``, one pass. The first runs one interval after startup, never at boot."""
    while True:
        await asyncio.sleep(cfg.interval_s)
        try:
            await _remine_pass(cfg)
        except Exception:
            _log.exception("remine: pass raised; the next one runs on schedule")


def _start_remine_task() -> "asyncio.Task | None":
    """Start the pass when ``PALACE_REMINE_TAIL=1``; otherwise no task exists at all."""
    global _remine_task
    cfg = _remine_tail.config_from_env()
    _REMINE_STATUS.clear()
    _REMINE_STATUS.update({"enabled": cfg.enabled, "interval_s": cfg.interval_s})
    if not cfg.enabled:
        return None
    _remine_task = asyncio.get_running_loop().create_task(_remine_loop(cfg))
    _log.info(
        "remine: tail pass on (every %ds, quiet %ds, at most %d files / %d MiB a pass)",
        int(cfg.interval_s), int(cfg.quiet_s), cfg.max_files, cfg.max_bytes // (1024 * 1024),
    )
    return _remine_task


def _requeue_pending_writes(path: str, lines: list) -> list:
    """Append owed saves to the pending file one line at a time, so a failure part-way leaves a known confirmed prefix.
    The rest goes to ``<path>.requeue``, behind what an earlier failure left there; the next drain puts it back
    (``_recover_pending_requeue``). Returns the lines that could not be kept in either file, for the quarantine: never
    the confirmed prefix (CodeRabbit 5063201136 on #464).

    A line is in one of the two files, with one exception: when its append failed AND could not be cut off again, it
    may be in both, and the recovery skips it there (F2 on pd#464)."""
    lines = [ln if ln.endswith(b"\n") else ln + b"\n" for ln in map(_line_bytes, lines)]
    # append: a /silent-save that queued during this drain already wrote to a fresh pending file
    done, _, err = _append_pending_writes(path, lines)
    if err is not None:
        _log.warning("drain: requeue stopped after %d of %d entries (%s)", done, len(lines), err)
    rest = lines[done:]
    if not rest:
        return []
    rpath = path + ".requeue"
    try:
        earlier = []
        if os.path.isfile(rpath):
            # bytes: a line that is not UTF-8 is kept as it is and costs no other line (oracle delta6 L1 on #464)
            with open(rpath, "rb") as f:
                earlier = [ln for ln in f.read().split(b"\n") if ln.strip()]
        _atomic_write_lines(rpath, earlier + rest)
        _log.warning("drain: %d owed saves kept in %s for the next drain", len(rest), rpath)
        return []
    except OSError as e:
        _log.warning("drain: recovery file %s not written (%s); quarantining %d entries", rpath, e, len(rest))
        return rest


def _confirm_pending_lines(path: str, owed: set) -> set:
    """Which of the ``owed`` lines (bytes, no newline) the pending file holds, once they are on disk. Raises OSError.

    They may be there from an append whose fsync failed, and after a failed fsync the next one can answer success
    without writing anything (the kernel has marked the pages clean). So the bytes up to the last owed line are written
    again in place, then synced; what a /silent-save appended behind them is not touched (CodeRabbit 5064066203 on
    #464)."""
    if not os.path.isfile(path):
        return set()
    with _PENDING_WRITES_LOCK, open(path, "r+b", buffering=0) as f:
        data = f.read()
        found, end, pos = set(), 0, 0
        for ln in data.split(b"\n"):
            pos += len(ln) + 1
            if ln in owed:
                found.add(ln)
                end = pos
        if found:
            f.seek(0)
            head = data[:end]
            if f.write(head) != len(head):
                raise OSError(errno.EIO, "short write")
            os.fsync(f.fileno())
    return found


def _recover_pending_requeue(path: str) -> bool:
    """Put ``<path>.requeue`` (owed saves a failed requeue could not append) back on the pending file, all of it or
    none, and remove it once the append is synced. A line already in the pending file (byte for byte; each carries its
    own ``enqueued_at``) is skipped once it is confirmed on disk, so a recovery cut short is not appended twice.

    False: the drain must not run now, because the pending file may hold lines ``.requeue`` still owes. Filing them
    would leave nothing for the next recovery to compare with, and it would file them again (F2 on pd#464). That is
    also the answer when ``.requeue`` cannot be read: what it owes is unknown (CodeRabbit 5064066202). The saves stay
    in the pending file until it can be read."""
    rpath = path + ".requeue"
    if not os.path.isfile(rpath):
        return True
    try:
        with open(rpath, "rb") as f:
            owed = [ln for ln in f.read().split(b"\n") if ln.strip()]
    except OSError as e:
        _log.warning("drain: %s could not be read (%s); nothing is drained now", rpath, e)
        return False
    try:
        present = _confirm_pending_lines(path, set(owed))
    except OSError as e:
        _log.warning("drain: the pending file could not be read and synced (%s); nothing is drained now", e)
        return False
    # bytes: a line that is not UTF-8 goes back with the others, and the drain quarantines it alone
    missing = [ln + b"\n" for ln in owed if ln not in present]
    if missing:
        _, cut, err = _append_pending_writes(path, [b"".join(missing)])
        if err is not None:
            _log.warning("drain: %s could not be put back on the pending file (%s); it stays for the next drain", rpath, err)
            # cut off: the pending file holds none of the missing lines. A skipped one it does hold is still in both.
            return cut and not present
    try:
        os.remove(rpath)
    except OSError as e:
        _log.warning("drain: %s was put back but not removed (%s); nothing is drained now", rpath, e)
        return False
    return True


def _recover_orphaned_writes(path: str, proc_path: str) -> bool:
    """Put a ``.processing`` that an interrupted drain left behind back on the pending file, ahead of what was queued
    since (Flow 847f94a1). A line the pending file already holds (a drain cut off after its requeue) is not added again.

    ``.processing`` stays: the pending file now holds all of it, and the rename that starts the drain replaces it.
    False: it could not be put back, so the drain must not run, because that rename would lose it."""
    if not os.path.isfile(proc_path):
        return True
    try:
        # the lock: a save appended between the read and the replace would be lost
        with _PENDING_WRITES_LOCK:
            with open(proc_path, "rb") as f:
                left = [ln for ln in f.read().split(b"\n") if ln.strip()]
            queued = []
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    queued = [ln for ln in f.read().split(b"\n") if ln.strip()]
            have = set(queued)
            missing = [ln for ln in left if ln not in have]
            if missing:
                _atomic_write_lines(path, missing + queued)
    except OSError as e:
        _log.warning("drain: %s could not be put back on the pending file (%s); nothing is drained now", proc_path, e)
        return False
    if missing:
        _log.warning("drain: put back %d queued saves an interrupted drain left in %s", len(missing), proc_path)
    return True


async def _drain_pending_writes() -> int:
    """Replay queued silent-saves after a rebuild completes, one drain at a time.

    Rename-then-read so a concurrent /silent-save appending after the rename
    lands in a fresh pending file, not the one we're draining. Each entry is
    replayed under _write_sem to honour _do_silent_save_write's contract.
    Failed entries are quarantined to a timestamped file so the next drain
    pass doesn't replay successful saves.

    ``.processing`` holds what the drain still owes: it is rewritten after each entry that is settled, and a drain
    that is cut off leaves it for the next one (``_recover_orphaned_writes``). A crash between a write and that
    rewrite files the one entry twice, never loses one.
    """
    async with _pending_writes_drain_lock:
        return await _drain_pending_writes_once()


async def _drain_pending_writes_once() -> int:
    path = _pending_writes_path()
    proc_path = path + ".processing"
    if not _recover_orphaned_writes(path, proc_path):
        return 0
    if not _recover_pending_requeue(path) or not os.path.isfile(path):
        return 0
    try:
        # the lock: an append that opened the file before the rename would land in .processing after the read below
        # and go with it (Flow 0bae99f0)
        with _PENDING_WRITES_LOCK:
            os.rename(path, proc_path)
    except OSError:
        return 0
    count = 0
    failed_lines: list[bytes] = []
    requeue_lines: list[bytes] = []
    try:
        with open(proc_path, "rb") as f:
            lines = [ln for ln in f.read().split(b"\n") if ln.strip()]
        owed = dict(enumerate(lines))
        for i, line in enumerate(lines):
            settled = False
            try:
                entry = json.loads(line.decode("utf-8"))
                async with _write_sem:
                    result = await _do_silent_save_write(entry["payload"])
                if result.get("success"):
                    count += 1
                    settled = True
                elif result.get("held") and result.get("keep_queued"):
                    # an unreadable hold or an all-wings one refuses every wing, this one included: the save was accepted
                    # (queued: true) and is still owed, so it goes back to the pending file, not to the
                    # quarantine (never replayed) and not away (CodeRabbit 5062884878 on #464)
                    _log.warning("drain: queued save kept for the next drain: %s", result.get("error"))
                    requeue_lines.append(line)
                elif result.get("held"):
                    # dropped, not quarantined: a quarantine is one more copy of the text the hold keeps out;
                    # the transcript stays the source to re-mine once the hold is lifted
                    _log.warning("drain: queued save dropped: %s", result.get("error"))
                    settled = True
                else:
                    _log.warning("drain: replay failed: %s", result.get("error"))
                    failed_lines.append(line)
            except Exception:
                _log.exception("drain: entry replay raised")
                failed_lines.append(line)
            if settled:
                del owed[i]
                try:
                    _atomic_write_lines(proc_path, owed.values())
                except OSError as e:
                    _log.warning("drain: %s could not be rewritten (%s); a crash now files a save twice", proc_path, e)
        if requeue_lines:
            failed_lines.extend(_requeue_pending_writes(path, requeue_lines))
        if failed_lines:
            qpath = _quarantine_path(proc_path)
            _atomic_write_lines(qpath, failed_lines)
            _log.warning("drain: %d entries quarantined at %s", len(failed_lines), qpath)
        os.remove(proc_path)
    except Exception:
        _log.exception("drain: read failed; leaving %s in place", proc_path)
    return count


def _canonical_topic(topic) -> str:
    """Canonicalize a Stop-hook checkpoint topic at the daemon boundary.

    Synonyms become ``CHECKPOINT_TOPIC`` with a warning log so client-side
    drift is visible. Any other string is left as-is — the caller may
    have legitimately used a non-checkpoint topic name on this diary
    write (e.g. "musings", "decisions") and we shouldn't clobber that.

    Non-string inputs (``None``, numbers, lists from a malformed JSON
    payload) collapse to ``CHECKPOINT_TOPIC`` with a warning, rather
    than leaking through to ``tool_diary_write`` and turning a bad
    client request into an internal type error.
    """
    if not isinstance(topic, str):
        _log.warning(
            "silent-save: non-string topic %r (%s); coercing to %r",
            topic, type(topic).__name__, CHECKPOINT_TOPIC,
        )
        return CHECKPOINT_TOPIC
    if topic in CHECKPOINT_TOPIC_SYNONYMS:
        _log.warning(
            "silent-save: rewriting non-canonical checkpoint topic %r → %r",
            topic, CHECKPOINT_TOPIC,
        )
        return CHECKPOINT_TOPIC
    return topic


def _session_id_or_empty(value) -> str:
    """A save's session id for tool_diary_write: the id, or "" (not stored) for none or the "unknown" fallback."""
    value = (value or "").strip() if isinstance(value, str) else ""
    return "" if value == "unknown" else value


def _silent_save_wing(raw) -> str:
    """The wing a /silent-save write hands tool_diary_write: normalized the same way /memory POST does, so its
    diary entries are reachable by the same wing filter post-#175 (pre-fix: wing="Palace_Daemon" was stored as
    "Palace_Daemon" and /search?wing=Palace_Daemon missed it). An empty wing stays empty: /silent-save's handler
    warns on empty rather than coercing to "unknown". The hold gate checks this value, never an earlier one."""
    raw = raw if isinstance(raw, str) else ""
    return _normalize_wing_slug(raw) if raw else ""


async def _do_silent_save_write(payload: dict) -> dict:
    """Write a diary checkpoint via tool_diary_write in an executor.

    Caller is expected to hold _write_sem. Returns mempalace's raw dict
    (typically {"success": True, "entry_id": ...} or {"success": False, "error": ...}).
    """
    # A hold naming this wing (ruling (a) on da26f153): checked here as well as in /silent-save, because the
    # rebuild drain replays queued saves through this function (Oracle r1 on #459) and a save queued before the
    # hold was written must not be filed into the held wing on replay.
    wing = _silent_save_wing(payload.get("wing"))
    agent_name = payload.get("agent_name", "session-hook")
    # The gate sees the wing exactly as it is handed to tool_diary_write, after the last normalization (Oracle r1
    # M1 on #464: SilentSaveBody slugs once and this function again, and the slug strips one wing_ per pass, so
    # "Wing Wing Money" passed a gate on the once-slugged wing_wing_money and was filed in wing_money).
    held = await _write_hold("mempalace_diary_write", {"wing": wing, "agent_name": agent_name})
    if held is not None:
        return held.payload()
    entry = payload.get("entry", "")
    topic = _canonical_topic(payload.get("topic", CHECKPOINT_TOPIC))
    loop = asyncio.get_running_loop()

    def _work():
        from mempalace.mcp_server import tool_diary_write
        return tool_diary_write(
            agent_name=agent_name,
            entry=entry,
            topic=topic,
            wing=wing,
            # #259: SilentSaveBody carries it; tool_diary_write stores a non-empty one in the drawer's metadata.
            # "unknown" is a client's filename fallback, not an id: never stored as one
            session_id=_session_id_or_empty(payload.get("session_id")),
        )

    try:
        return await loop.run_in_executor(None, _work)
    except Exception as e:
        return {"success": False, "error": str(e)}


def _fast_intercept_fn(tool, arguments):
    """The ONE eligibility rule for the fast intercept — return the zero-arg
    fast callable for ``(tool, arguments)``, or ``None`` for the slow path.

    Shared by ``/mcp`` and ``_call`` so there is a single rule rather than two
    that drift. #299: the rule lived only in the ``/mcp`` HTTP handler, so an
    INTERNAL ``_call`` — ``/stats`` fans out three of them, ``/graph`` one —
    went straight to ``handle_request`` and ``tool_kg_stats`` took the KG
    lock for a full-graph walk. Six ``palace-tool`` threads were parked in
    ``knowledge_graph_age.stats`` for ``GET /stats`` probes while ``/mcp``
    callers of the same tool were answered in milliseconds: #286's mechanism
    through a second door. The dispatch table is built per call so the
    helpers may be imported further down the module.
    """
    if not PALACE_MCP_FAST_INTERCEPT:
        return None
    if not isinstance(arguments, dict):
        arguments = {}
    if (
        # status / kg_stats are intercepted REGARDLESS of arguments (#286).
        # Their fast SQL payloads ignore arguments already, and the
        # no-argument condition was a live outage: a `kg_stats` call carrying
        # any argument fell through to the real tool, took the KG lock, and
        # ran a 10-20 s full-graph Cypher walk. Seven of those chained on the
        # shared executor and took /health, /status/fast, /search/fast and the
        # systemd watchdog probe down with them for 40 minutes, while the
        # clients that issued them had already timed out. Answering from the
        # fast counts is strictly better than answering slowly, and both
        # payloads are argument-independent, so an unknown argument is ignored
        # rather than being a reason to do 20 s of work.
        tool in ("mempalace_status", "mempalace_kg_stats")
        # list_wings / get_taxonomy keep the no-argument condition: the MCP
        # tools sweep the whole drawer set and time out at 700K+ drawers
        # (#239), and a future FILTERED variant of either must fall through
        # rather than be answered from an unfiltered fast payload.
        or (tool in ("mempalace_list_wings", "mempalace_get_taxonomy") and not arguments)
    ):
        return {
            "mempalace_status": _fast_mcp_status_payload,
            # #290: through the single-flight TTL cache. The uncached
            # `_fast_mcp_kg_stats_payload` is still exported and still the
            # thing the cache calls, so tests that patch it keep working.
            "mempalace_kg_stats": _fast_mcp_kg_stats_cached,
            "mempalace_list_wings": _fast_mcp_list_wings_payload,
            "mempalace_get_taxonomy": _fast_mcp_get_taxonomy_payload,
        }[tool]
    if tool == "mempalace_list_drawers" and set(arguments) <= {"wing", "room", "limit", "offset"}:
        # #231: fast-intercept the unfiltered/wing-scoped listing (the
        # upstream tool sweeps every drawer before paginating). since/
        # before/tags arguments are Python-side filters the fast path
        # doesn't implement — those requests fall through to the tool.
        list_args = dict(arguments)
        return lambda: _fast_list_payload(**list_args)
    return None


async def _run_fast_intercept(tool, fast_fn, origin: str):
    """Run a fast payload off-loop. Returns the payload dict, or the exception
    when it failed. ``origin`` names the door in the log.

    A failure is NOT a reason to run the slow path (#323). Every intercepted
    tool is intercepted because its slow path scans the whole corpus
    in-process. On 2026-11-04 a fast path's statement timeout under mine load
    fell back to exactly that scan twice (12:16 kg_stats, 13:11 status), and
    the daemon grew 1.2 -> 5.4 GB and refused every save for 20 minutes. The
    callers answer with an error naming the cause; the failure is counted
    (instruments.fast_failure_summary) as the leading signal on /status/fast.
    """
    loop = asyncio.get_running_loop()
    try:
        _fast_t0 = _time.monotonic()
        payload = await loop.run_in_executor(None, fast_fn)
        _fast_ms = (_time.monotonic() - _fast_t0) * 1000.0
        # `fast_mcp_kg_stats_cached` returns (payload, was_cached); the
        # other fast payloads return a bare dict.
        _cached = None
        if isinstance(payload, tuple) and len(payload) == 2:
            payload, _cached = payload
        # #290: the ONLY /mcp line in the journal was "slow path", so an
        # intercepted-but-slow call was indistinguishable from one that was
        # never intercepted. Say which happened, and how long it took.
        if _cached is None:
            _log.info("%s fast path: tool=%s in %.0f ms", origin, tool, _fast_ms)
        else:
            _log.info(
                "%s fast path: tool=%s %s in %.0f ms",
                origin, tool, "cached" if _cached else "cold", _fast_ms,
            )
        return payload
    except Exception as e:
        # #108: if the fast-path failed because postgres bounced, record
        # it on the observability ring buffer so /health.db_errors
        # reflects the failure. The fall-through to the slow path
        # is unchanged — behavioural parity with upstream is preserved.
        try:
            import psycopg2 as _ps2
            if isinstance(e, _ps2.OperationalError):
                _record_db_error(e, secrets=_class_only_errors.dsn_secrets(_postgres_dsn))
        except Exception:
            pass
        _instruments.record_fast_failure(tool, e)
        _log.warning(
            "fast-intercept %s failed (%s); answering with an error, not the %s slow path (#323)",
            tool, e, origin,
        )
        return e


def _fast_failure_envelope(request_id, tool, exc: BaseException) -> dict:
    """JSON-RPC error for a failed fast intercept: names the cause, no fallback."""
    # The kind only, never str(exc): a driver error's message can quote the DSN.
    kind = "statement timeout" if _instruments.is_statement_timeout(exc) else _class_only_errors.class_name(exc)
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": -32004,
            "message": (
                f"{tool}: fast path failed ({kind}); not falling back "
                "to the full-corpus scan (palace-daemon #323). Retry shortly."
            ),
        },
    }


def _fast_result_envelope(request_id, payload: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
    }


# Every tool that files text into a wing or upserts a drawer in one (Sen 2026-12-26 09:04, ruling on row b67aa239:
# "a wing hold binds EVERY writer"). _write_hold names the wings each one touches; bench_lock.refuse_if_held decides.
# Not here: the delete tools and mempalace_sync (they remove drawers, never file text), the KG tools (no wing), the
# coordination tools (event/task/patch/artifact: the logstream, no wing), mempalace_rooms_remove (it refuses while
# any drawer uses the room, so no drawer changes), and the lead-run refile (scripts/checks/palace_secrets.py --refile: its own database
# connection, the one flagged exception, which removes secrets from a held wing and so must keep working on one).
_HOLD_GATED_TOOLS = frozenset({
    "mempalace_add_drawer",
    "mempalace_diary_write",
    "mempalace_update_drawer",
    "mempalace_rate_memory",
    "mempalace_checkpoint",
    "mempalace_rename_wing",
    "mempalace_mine",
    "mempalace_create_tunnel",
    "mempalace_rooms_rename",
})
# tool_checkpoint's diary default agent (tools_diary.tool_checkpoint): its diary is filed in wing_cursor-ide
_CHECKPOINT_DIARY_AGENT = "cursor-ide"


def _diary_spellings(arguments) -> list[str]:
    """The spellings a diary write is filed under: the wing given, else ``wing_<agent>`` (tool_diary_write's
    default), which normalizes to the agent's name. [] when neither is given."""
    if not isinstance(arguments, dict):
        return []
    # unstripped: the tool cuts a name at its length cap before it strips (Oracle r2 on #459)
    given = str(arguments.get("wing") or "")
    if given.strip():
        return _wing_spellings(given)
    return _wing_spellings(str(arguments.get("agent_name") or ""), agent=True)


def _diary_wing(arguments) -> str:
    """The wing a diary write is filed in, normalized; "" when none."""
    names = _diary_spellings(arguments)
    return names[0] if names else ""


def _wing_target(value) -> list[str]:
    return _wing_spellings(value) if isinstance(value, str) and value.strip() else []


def _drawer_wing_of(drawer_id: str) -> "str | None":
    """The wing a drawer is filed in, read as the update tool reads the drawer (a logical drawer's chunk group
    included); None when it is not found or has no wing. Runs in an executor: it reads the collection, which the
    write that follows opens anyway. Only called while a hold names a wing.

    Known limit (Oracle r1 L7 / r2 on #464, Flow a930b6e9): the read runs on ``_HOLD_EXECUTOR`` while the call holds
    its write slot, and is given up after the tool timeout, when one is set. It is outside the in-flight counter, and
    giving it up ends the wait but not the thread, so the slot can be freed while the thread still runs: the
    thread-outlives-slot case ``_call`` documents, here limited to that executor's own threads. Bounding it properly
    means running it on the slot's own thread with the slot held until the thread ends. It is one row by id, and only
    while a wing is held."""
    col = _mp._get_collection()
    # the update tool's own resolver first (tools_write._logical_drawer_record), else the collection's
    resolve = getattr(_mp, "_logical_drawer_record", None) or getattr(_mp, "_collection_logical_drawer_record", None)
    if callable(resolve):
        record = resolve(col, drawer_id)
        meta = (record or {}).get("metadata") if isinstance(record, dict) else None
    else:
        got = col.get(ids=[drawer_id], include=["metadatas"])
        metas = got.get("metadatas") if isinstance(got, dict) else getattr(got, "metadatas", None)
        meta = metas[0] if metas else None
    wing = meta.get("wing") if isinstance(meta, dict) else None
    return wing if isinstance(wing, str) and wing.strip() else None


async def _write_hold(tool, arguments, read_drawer: bool = True) -> "WingHeld | None":
    """The refusal for one write tool call, or None: the one gate every writer goes through (``_call`` for the MCP
    door, POST and PATCH /memory and every internal caller; /silent-save and the drain replay through
    ``_do_silent_save_write``). It names the wings the call files into or upserts in and asks
    ``bench_lock.refuse_if_held``. Nothing is read beyond the hold files unless a hold names a wing.

    ``read_drawer`` False: do not resolve a drawer id through the live collection (the check before the write slot:
    a rebuild owns the collection until the slot is granted, CodeRabbit review 6517581923 on #464); the check inside
    the slot reads it."""
    if tool not in _HOLD_GATED_TOOLS:
        return None
    args = arguments if isinstance(arguments, dict) else {}
    try:
        held = _held_wings()
    except Exception as exc:  # noqa: BLE001
        _log.warning("hold check failed (%s): the write goes ahead", type(exc).__name__)
        return None
    if not held:
        return None
    targets: list[list[str]] = []
    if tool == "mempalace_diary_write":
        targets.append(_diary_spellings(args))
    elif tool == "mempalace_add_drawer":
        targets.append(_wing_target(args.get("wing")))
    elif tool in ("mempalace_update_drawer", "mempalace_rate_memory"):
        if tool == "mempalace_update_drawer":
            targets.append(_wing_target(args.get("wing")))  # a move into a held wing
        drawer_id = args.get("drawer_id")
        if read_drawer and isinstance(drawer_id, str) and drawer_id:
            # an upsert of a drawer already in a held wing; a wing that cannot be read is any wing. The call holds its
            # write slot here and _call's own timeout starts later, so a stalled lookup is given up after the same
            # time (CodeRabbit 5064066204 on #464).
            timeout = PALACE_MCP_TOOL_TIMEOUT_SECONDS if PALACE_MCP_TOOL_TIMEOUT_SECONDS > 0 else None
            try:
                wing = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(_HOLD_EXECUTOR, _drawer_wing_of, drawer_id), timeout
                )
            except Exception as exc:  # noqa: BLE001
                _log.warning("%s: the drawer's wing could not be read (%s)", tool, type(exc).__name__)
                wing = None
            targets.append(_wing_target(wing) if wing else [_ANY_WING])
    elif tool == "mempalace_checkpoint":
        items = args.get("items")
        for item in items if isinstance(items, list) else ():
            if isinstance(item, dict):
                targets.append(_wing_target(item.get("wing")))
        diary = args.get("diary")
        if isinstance(diary, dict):
            agent = diary.get("agent_name", _CHECKPOINT_DIARY_AGENT)
            targets.append(_diary_spellings({"wing": diary.get("wing", ""), "agent_name": agent}))
    elif tool == "mempalace_rename_wing":
        # both sides: the move rewrites every drawer of the old wing into the new one
        targets.append(_wing_target(args.get("from_wing")))
        targets.append(_wing_target(args.get("to_wing")))
    elif tool == "mempalace_create_tunnel":
        # a free-text label stored on both endpoints (Oracle r1 L4 on #464)
        targets.append(_wing_target(args.get("source_wing")))
        targets.append(_wing_target(args.get("target_wing")))
    elif tool == "mempalace_rooms_rename":
        # daemon-native: the rename cascades to every drawer in the room, in any wing, so the wings it touches
        # cannot be known up front: refused while any wing is held (Oracle r1 L5 on #464)
        targets.append([_ANY_WING])
    elif tool == "mempalace_mine":
        # with no wing the mine takes its wings from the mining config: it may file into a held one
        wing = args.get("wing")
        targets.append(_wing_target(wing) if isinstance(wing, str) and wing.strip() else [_ANY_WING])
    return _refuse_if_held(targets, held=held)


async def _mcp_refusal(tool, arguments, read_drawer: bool = True) -> "dict | None":
    """What a refused tools/call answers instead of running, or None when it may run.

    First the wing holds (``_write_hold``: ``error_code`` wing_held). Then an MCP mine pauses on whatever pauses POST
    /mine, the drain and the watcher: any hold, a bench lock, or PALACE_DISABLE_AUTOMINE (``mining_paused``, Flow
    dd1b5e86). A dry-run mine pauses too, as POST /mine's does. Nothing is queued: the caller mines again later.
    ``skipped`` is the field POST /mine answers with."""
    held = await _write_hold(tool, arguments, read_drawer=read_drawer)
    if tool != "mempalace_mine":
        return held.payload() if held is not None else None
    if held is not None:
        return {**held.payload(), "skipped": True}
    problem = _mine_pause_problem()
    if problem is None:
        return None
    message = f"mining is paused: {problem}. Nothing was mined or queued"
    return {
        "success": False,
        "held": True,
        "skipped": True,
        "error_code": "mining_paused",
        "error": message,
        "warnings": [],
        "errors": [message],
    }


# ── graph_stats cache + single flight (Flow fd306ee7) ─────────────────────────
# pg-timeouts 2026-12-27 22:07 FAILed: in a 21:20-21:49 burst, per-turn hook calls asked mempalace_graph_stats 124
# times. Unlike kg_stats (#290, fast_intercept) it has no fast SQL payload, so every call took a tool slot and ran the
# tool's full read. An argument-free graph_stats through _call (/mcp's fall-through, /stats, /graph) is now answered
# from one computation per PALACE_GRAPH_STATS_TTL seconds (default 120, 0 or less turns the cache off); callers that
# arrive while it runs await the same computation; a failure is never cached. Like kg_stats it is an overview of the
# palace's rooms and tunnels: two minutes stale is fine for every caller on this path.
_GRAPH_STATS_TOOL = "mempalace_graph_stats"
_GRAPH_STATS_TTL_DEFAULT = 120.0
_graph_stats_cache: dict = {"result": None, "at": 0.0}
_graph_stats_inflight: dict = {}  # event loop -> the task computing graph_stats on it


def _graph_stats_ttl() -> float:
    try:
        ttl = float(os.environ.get("PALACE_GRAPH_STATS_TTL", "").strip() or _GRAPH_STATS_TTL_DEFAULT)
    except ValueError:
        return _GRAPH_STATS_TTL_DEFAULT
    return max(ttl, 0.0) if math.isfinite(ttl) else _GRAPH_STATS_TTL_DEFAULT


def _graph_stats_cache_clear() -> None:
    """Forget the cached graph_stats (tests; an operator who wants a fresh read sets the TTL to 0)."""
    _graph_stats_cache["result"] = None
    _graph_stats_cache["at"] = 0.0


def _graph_stats_cacheable(request_dict: dict) -> bool:
    params = request_dict.get("params")
    if not isinstance(params, dict):
        return False
    args = params.get("arguments")
    # The tool takes none: only omitted, null or {} is the call that was cached. [], false, 0 and "" are falsy but go
    # to the tool, whose validator answers them -32602 (CodeRabbit 5080738696); a warm cache must not hide that.
    return (
        request_dict.get("method") == "tools/call"
        and params.get("name") == _GRAPH_STATS_TOOL
        and (args is None or (isinstance(args, dict) and not args))
        and _graph_stats_ttl() > 0
    )


def _graph_stats_result_cacheable(result) -> bool:
    """Only a success is cached. A JSON-RPC error has a top-level ``error``; a tool reports its own failure as a
    result, with ``isError`` true, an ``error`` key in its JSON text (``{"error": "No palace found", ...}``, Oracle
    N1 on #491), or a ``"success"`` there that is not exactly ``true`` (CodeRabbit 5072883655; 0, null and "false" too,
    Oracle delta read 8164806854). Only an answer with ONE content item is cached: a second item may carry the failure.
    A text that is not a JSON object cannot be told from a failure, so it is not cached either. A failure nested deeper
    in the payload cannot be told from data and is not looked for."""
    if not isinstance(result, dict) or "error" in result or not isinstance(result.get("result"), dict):
        return False
    body = result["result"]
    if body.get("isError"):
        return False
    content = body.get("content")
    if not isinstance(content, list) or len(content) != 1:
        return False
    try:
        payload = json.loads(content[0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    return isinstance(payload, dict) and "error" not in payload and payload.get("success", True) is True


def _with_id(envelope: dict, request_dict: dict) -> dict:
    """A copy for one caller, with its own request id: callers share the cached envelope and must not share edits."""
    return {**copy.deepcopy(envelope), "id": request_dict.get("id")}


async def _call_graph_stats_cached(request_dict: dict, retry_on_hnsw: bool, box: dict | None) -> dict:
    ttl = _graph_stats_ttl()
    cached, at = _graph_stats_cache["result"], _graph_stats_cache["at"]
    if cached is not None and (_time.monotonic() - at) < ttl:
        _log.info("_call: tool=%s cached (%.0f s old)", _GRAPH_STATS_TOOL, _time.monotonic() - at)
        return _with_id(cached, request_dict)
    loop = asyncio.get_running_loop()
    task = _graph_stats_inflight.get(loop)
    if task is None:
        # The leader's box gets the slow path's timing stamps; a caller that joins its computation gets none.
        task = asyncio.ensure_future(_call(request_dict, retry_on_hnsw, box, _graph_cache=False))
        _graph_stats_inflight[loop] = task

        def _done(t, _loop=loop):
            if _graph_stats_inflight.get(_loop) is t:
                del _graph_stats_inflight[_loop]
            if t.cancelled() or t.exception() is not None:
                return
            result = t.result()
            if _graph_stats_result_cacheable(result):
                _graph_stats_cache["result"] = dict(result)
                _graph_stats_cache["at"] = _time.monotonic()

        task.add_done_callback(_done)
    # shielded: a caller that goes away (a client timeout) does not cancel the computation the others await
    result = await asyncio.shield(task)
    return _with_id(result, request_dict) if isinstance(result, dict) else result


async def _call(
    request_dict: dict, retry_on_hnsw: bool = True, box: dict | None = None, *, _graph_cache: bool = True
) -> dict:
    """Run one JSON-RPC request through the fast intercept or the bounded slow path.

    An argument-free ``mempalace_graph_stats`` is answered from its TTL cache first (Flow fd306ee7); the cache's one
    computation is this same call with ``_graph_cache=False``.

    ``box`` (#284): a caller that wants the daemon-side timing split passes a
    dict. The slow path stamps ``entered`` (before the read semaphore),
    ``submitted`` (after it, when the worker is queued), both
    ``time.monotonic()``; the worker thread stamps ``started`` (monotonic) and
    ``done`` (True). A fast-intercept answer stamps nothing.
    """
    if _graph_cache and isinstance(request_dict, dict) and _graph_stats_cacheable(request_dict):
        return await _call_graph_stats_cached(request_dict, retry_on_hnsw, box)
    # #299: intercept BEFORE the semaphore, the in-flight ceiling and the
    # tool executor — none of which the fast SQL payloads need, and all of
    # which are what a parked `tool_kg_stats` exhausts. Every internal caller
    # (/stats, /graph, /mcp's fall-through) now gets the same answer /mcp's
    # own intercept gives, from the same rule.
    _params = request_dict.get("params")
    if request_dict.get("method") == "tools/call" and isinstance(_params, dict):
        _tool = _params.get("name")
        _fast_fn = _fast_intercept_fn(_tool, _params.get("arguments"))
        if _fast_fn is not None:
            _payload = await _run_fast_intercept(_tool, _fast_fn, origin="_call")
            if isinstance(_payload, BaseException):
                return _fast_failure_envelope(request_dict.get("id"), _tool, _payload)
            return _fast_result_envelope(request_dict.get("id"), _payload)
        # A hold that names a wing this write files into refuses it before the semaphore and the tool executor:
        # nothing is written and nothing is queued (ruling (a) on da26f153; every writer, row b67aa239). Any hold at
        # all pauses a mine (Flow dd1b5e86).
        _refused = await _mcp_refusal(_tool, _params.get("arguments"), read_drawer=False)
        if _refused is not None:
            _log.warning("%s refused: %s", _tool, _refused["error"])
            return _fast_result_envelope(request_dict.get("id"), _refused)
    if box is None:
        box = {}
    box["entered"] = _time.monotonic()
    async with _sem_for(request_dict):
        # again inside the slot: a hold written while this call waited for it still refuses the write, as
        # /silent-save re-checks in _do_silent_save_write under its slot (Oracle r1 L6 on #464)
        if request_dict.get("method") == "tools/call" and isinstance(_params, dict):
            _refused = await _mcp_refusal(_params.get("name"), _params.get("arguments"))
            if _refused is not None:
                _log.warning("%s refused in its slot: %s", _params.get("name"), _refused["error"])
                return _fast_result_envelope(request_dict.get("id"), _refused)
        loop = asyncio.get_running_loop()
        # JSON-RPC params can be a dict, an array, or null; only the dict
        # form has a tool name. Be defensive so malformed requests turn
        # into a normal error envelope instead of a 500.
        params = request_dict.get("params")
        tool_name = params.get("name", "") if isinstance(params, dict) else ""
        # Bound every MCP tool except the long-running mine. A handler that
        # never returns produces no ASGI response bytes at all (issue #49) —
        # surfacing as a JSON-RPC timeout error is strictly more debuggable
        # than a silent client-side TCP timeout. asyncio.wait_for cancels the
        # awaitable, but a thread spawned via run_in_executor keeps running;
        # the daemon eats the work, the caller gets the error envelope.
        timeout = (
            None
            if PALACE_MCP_TOOL_TIMEOUT_SECONDS <= 0 or tool_name in _MCP_TIMEOUT_EXEMPT
            else PALACE_MCP_TOOL_TIMEOUT_SECONDS
        )
        global _tool_inflight, _save_inflight
        save_lane = tool_name in _SAVE_TOOLS
        if save_lane:
            inflight, bound, bound_name = (
                _save_inflight, PALACE_MCP_SAVE_MAX_INFLIGHT, "PALACE_MCP_SAVE_MAX_INFLIGHT"
            )
        else:
            inflight, bound, bound_name = (
                _tool_inflight, PALACE_MCP_TOOL_MAX_INFLIGHT, "PALACE_MCP_TOOL_MAX_INFLIGHT"
            )
        if inflight >= bound:
            # Refuse rather than queue. A queued call whose caller has already
            # timed out is pure harm: it still takes the KG lock and still runs
            # the full walk, for nobody.
            _log.warning(
                "/mcp busy: %d in flight >= %s=%d; refusing tool=%s args=%s",
                inflight, bound_name, bound, tool_name or "<none>",
                _args_hash(params.get("arguments") if isinstance(params, dict) else None),
            )
            return {
                "jsonrpc": "2.0",
                "id": request_dict.get("id"),
                "error": {
                    "code": -32003,
                    "message": (
                        f"daemon busy: {inflight} MCP tool call(s) in flight "
                        f"({bound_name}={bound}). "
                        "Retry shortly."
                    ),
                },
            }
        # Every slow-path call is logged with tool + args hash: the incident
        # was invisible in the daemon log and only py-spy found it.
        _log.info(
            "/mcp slow path: tool=%s args=%s inflight=%d%s",
            tool_name or "<none>",
            _args_hash(params.get("arguments") if isinstance(params, dict) else None),
            inflight + 1,
            " (save lane)" if save_lane else "",
        )
        # Hold the slot until the THREAD finishes, not until the await returns.
        # This is the whole mechanism of the outage: asyncio.wait_for cancels
        # the awaitable and releases the read semaphore, but the worker thread
        # keeps running. Each timeout therefore freed a concurrency slot while
        # leaving a live thread parked on the KG lock, so threads grew without
        # bound even though the semaphore said 4. py-spy counted SEVEN threads
        # in stats() against a read limit of 4 — that gap is this bug.
        #
        # So the callback goes on the concurrent.futures future (completes when
        # the callable returns) rather than the asyncio one (completes on
        # cancellation), and it hops back to the loop thread to mutate.
        if save_lane:
            _save_inflight += 1
            executor, release = _SAVE_EXECUTOR, _release_save_slot
        else:
            _tool_inflight += 1
            executor, release = _TOOL_EXECUTOR, _release_tool_slot
        # A bounded call (not the exempt long mine) counts toward the watchdog's
        # progress signal: submitted here, finished when its worker returns (or
        # in _on_done when it was cancelled before it began). The flag travels
        # with this submission, not on the box, which a caller may share
        # (review #356 r5).
        counted = timeout is not None
        try:
            cfut = executor.submit(_run_tracked, _mp.handle_request, request_dict, box, counted)
        except BaseException:
            # A refused submit (executor shut down) would otherwise leak the
            # slot just taken: give it back before re-raising.
            release()
            raise
        # #284: stamped only once a worker is really submitted, and with no
        # await since the semaphore was acquired: a budgeted caller that sees
        # no stamp knows this call holds no slot and runs no thread.
        box["submitted"] = _time.monotonic()
        if counted:
            _work_note("submitted")
        # One release per call, from whichever path gets there first; both run
        # on the loop thread, so the flag needs no lock (row 7bfcebcf).
        released = [False]

        def _release_once(_release=release, _flag=released):
            if not _flag[0]:
                _flag[0] = True
                _release()

        def _on_done(_f, _loop=loop, _release=_release_once, _counted=counted):
            # Cancelled while still queued: _run_tracked never ran, so its
            # finally will not count the finish (a running future cannot be
            # cancelled, so this never doubles it). Review #356 r5.
            if _counted and _f.cancelled():
                _work_note("finished")
            # The worker can outlive the loop (shutdown, or a test's loop
            # closing under a still-parked thread). A slot on a dead loop is
            # meaningless; never let bookkeeping raise inside a worker thread.
            try:
                _loop.call_soon_threadsafe(_release)
            except RuntimeError:
                pass

        cfut.add_done_callback(_on_done)
        try:
            fut = asyncio.wrap_future(cfut)
            result = await (asyncio.wait_for(fut, timeout) if timeout else fut)
        except asyncio.TimeoutError:
            try:
                _log_overdue_stack(tool_name, params, box)
            except Exception:
                pass  # an instrument must never change the caller's answer
            return {
                "jsonrpc": "2.0",
                "id": request_dict.get("id"),
                "error": {
                    "code": -32001,
                    "message": (
                        f"MCP tool {tool_name!r} exceeded "
                        f"PALACE_MCP_TOOL_TIMEOUT_SECONDS={PALACE_MCP_TOOL_TIMEOUT_SECONDS}s"
                    ),
                },
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": request_dict.get("id"),
                "error": {"code": -32000, "message": f"internal error ({_class_only_errors.client_detail(e, 'POST', '/mcp')})"},
            }
        finally:
            # A FINISHED concurrent future means the callable has returned, so
            # the slot is free now. _on_done alone could land AFTER this caller
            # resumes: set_result marks the future done, then runs its callbacks
            # outside its lock, and wrap_future's callback, added in that gap,
            # wakes the caller before the preempted worker schedules _on_done.
            # The caller's next call then met its own slot still held ("daemon
            # busy", a ~1-in-8 test flake on a lane host, 2026-11-28). A
            # timed-out call's future is not done, so it keeps its slot until
            # the thread ends, as before.
            if cfut.done():
                _release_once()

        try:
            if result and "error" in result:
                msg = str(result["error"].get("message", ""))
                is_hnsw_error = "Internal error: Error finding id" in msg or "Internal error: id" in msg
                if is_hnsw_error and retry_on_hnsw and tool_name in _READ_TOOLS:
                    # Auto-repair and retry ONCE (write ops are excluded: retrying risks duplicate drawers)
                    repaired_count = await _auto_repair()
                    if repaired_count > 0:
                        return await loop.run_in_executor(None, _mp.handle_request, request_dict)

                    result["error"]["message"] += " (Daemon hint: HNSW index stale. Auto-repair attempted but index might still be inconsistent)"
                elif is_hnsw_error and tool_name not in _READ_TOOLS:
                    result["error"]["message"] += " (Daemon hint: HNSW error on write op — manual /reload may be needed)"
            return result or {}
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": request_dict.get("id"),
                "error": {"code": -32000, "message": f"internal error ({_class_only_errors.client_detail(e, 'POST', '/mcp')})"},
            }


_TRUTHY_FLAG = frozenset({"1", "true", "yes", "on"})


# Canary helpers extracted to canaries.py per #101 refactor (continued slice).
# main.py keeps the private _-prefixed names via re-export so existing tests
# that patch `main._log_mempalace_canary` etc. keep working unchanged.
from canaries import newest_mempalace_mtime as _newest_mempalace_mtime  # noqa: E402
from canaries import log_mempalace_canary as _log_mempalace_canary  # noqa: E402
from canaries import postgres_memcg_status as _postgres_memcg_status  # noqa: E402
import bg_cache as _bg_cache  # noqa: E402
from canaries import log_postgres_memcg_canary as _log_postgres_memcg_canary  # noqa: E402


def _log_kg_writethrough_stages(env, logger) -> None:
    """Log each KG write-through stage's on/off state by env flag (issue #76).

    mempalace logs one generic "KG write-through attached" line on collection
    init, but the composer reads two independent env flags that compose two
    different stages: MEMPALACE_KG_WRITETHROUGH (cheap entity-MENTIONS path,
    runs on every drawer write) and MEMPALACE_KG_EXTRACTION_QUEUE (enqueue
    each drawer for async LLM triple extraction). One stage being silently
    OFF is invisible in the generic log — and on 2026-05-27 that silent-OFF
    meant ~12,300 drawers were never enqueued for triple extraction.

    Log each stage by its env flag so operators can confirm in journalctl
    which stages actually attached on this boot.
    """
    def _on(name: str) -> str:
        # Defensive over arbitrary dict callers: `os.environ` only ever stores
        # strings, but a hand-crafted mapping (tests, YAML/JSON config) might
        # carry None, bools, or ints. Coerce to string before .strip() so the
        # helper never raises AttributeError on the input type.
        #   None  → '' (OFF), False → '' (OFF), True → 'True' (ON),
        #   0     → '' (OFF), 1     → '1' (ON), '1'/'true'/'yes'/'on' → ON.
        return "on" if str(env.get(name) or "").strip().lower() in _TRUTHY_FLAG else "OFF"

    logger.info(
        "KG write-through stages: MENTIONS=%s (MEMPALACE_KG_WRITETHROUGH); "
        "EXTRACTION_QUEUE=%s (MEMPALACE_KG_EXTRACTION_QUEUE)",
        _on("MEMPALACE_KG_WRITETHROUGH"),
        _on("MEMPALACE_KG_EXTRACTION_QUEUE"),
    )


def _start_needle_refresher(logger) -> bool:
    """Keep the redact vault needles fresh off the write path (Flow 0ce300be): mempalace's refresher
    thread fetches every half TTL and keeps each item's last good value, so one slow or locked vault
    answer no longer refuses every palace write. An older mempalace without it: log and go on."""
    try:
        from mempalace import redact
    except Exception as exc:  # noqa: BLE001 -- startup must not fail on this
        logger.warning("redact needle refresher not started: %s", exc)
        return False
    start = getattr(redact, "start_vault_refresher", None)
    if start is None:
        logger.warning("redact needle refresher not started: mempalace has no start_vault_refresher")
        return False
    try:
        started = start()
    except Exception as exc:  # noqa: BLE001 -- same policy as a missing API: writes still fail closed
        logger.warning("redact needle refresher not started: %s", type(exc).__name__)
        return False
    logger.info("redact needle refresher %s", "started" if started else "already running")
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    import logging
    logger = logging.getLogger(__name__)
    # Feed the watchdog through startup (Type=simple arms it at exec): a long cold start is not a hang (#345 r1).
    # A plain thread, not a task: synchronous lifespan steps block the event loop (#345 r2).
    _startup_feed = _startup_keepalive(_watchdog_interval()) if _watchdog_interval() > 0 else None

    _record_restart()
    cl_state = _crash_loop_state()
    if cl_state["crash_loop"]:
        msg = (
            f"palace-daemon CRASH-LOOP: {cl_state['restart_count']} restarts "
            f"in {cl_state['window_seconds']}s"
        )
        logger.critical(msg)
        # Best-effort desktop notification — don't fail if notify-send is
        # missing (headless server, SSH-only, etc.).
        try:
            import subprocess
            subprocess.Popen(
                ["notify-send", "--urgency=critical", "palace-daemon", msg],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            pass
        except Exception:
            pass

    _start_needle_refresher(logger)

    # Uvicorn installs its own SIGINT/SIGTERM handlers that shut down gracefully;
    # we don't need to override them. Calling sys.exit() from inside an asyncio
    # signal handler tears the event loop down mid-coroutine and skips lifespan
    # shutdown (the flush). Leave signal handling to uvicorn.

    # Stale-HNSW quarantine is a chromadb-segment salvage step. On postgres
    # backends, the indexes live in pgvector and this preflight has nothing
    # to do — running it I/O-walks the legacy chroma sqlite + segment dirs at
    # every startup, and any noise it logs is misleading. Gate behind backend
    # detection. (#14)
    if getattr(_mp._config, "backend", "chroma") == "chroma":
        moved = quarantine_stale_hnsw(_mp._config.palace_path)
        if moved:
            logger.warning(
                "Quarantined %d stale HNSW segment(s) — ChromaDB will rebuild indexes: %s",
                len(moved), moved,
            )

    # Migrate Stop-hook auto-save checkpoints from the main searchable
    # collection into the dedicated mempalace_session_recovery collection
    # so they don't dominate vector top-N. Idempotent — re-runs return 0
    # once the canonical palace has reorganized. Gated behind
    # PALACE_AUTO_MIGRATE_CHECKPOINTS so operators can disable in
    # environments where the one-time migration cost is unwanted. The
    # migration shape is also exposed via `mempalace repair --mode reorganize`
    # for explicit operator-driven runs.
    if os.environ.get("PALACE_AUTO_MIGRATE_CHECKPOINTS", "1") != "0":
        try:
            from mempalace.migrate import migrate_checkpoints_to_recovery

            loop = asyncio.get_running_loop()
            moved_checkpoints = await loop.run_in_executor(
                None, migrate_checkpoints_to_recovery, _mp._config.palace_path
            )
            if moved_checkpoints:
                logger.info(
                    "Migrated %d checkpoint drawer(s) from main → mempalace_session_recovery; "
                    "mempalace_search now queries content-only.",
                    moved_checkpoints,
                )
        except ImportError as e:
            # Distinguish "mempalace.migrate or migrate_checkpoints_to_recovery
            # genuinely unavailable on this mempalace release line" (feature
            # gating, expected) from "import failed for some other reason
            # — e.g. a transitive dep missing inside mempalace.migrate"
            # (real error, surface at warning level).
            if getattr(e, "name", None) == "mempalace.migrate":
                logger.debug(
                    "mempalace.migrate not available on this release; skipping auto-migrate."
                )
            else:
                logger.warning(
                    "Auto-migrate skipped — unexpected ImportError from mempalace.migrate: %s",
                    e,
                )
        except Exception as e:
            logger.warning("Auto-migrate of checkpoints failed (non-fatal): %s", e)

    # Warm the ChromaDB client before accepting traffic. The Rust HNSW binding
    # occasionally segfaults on the very first request if opened cold; opening
    # it here (before yield) ensures the PersistentClient is fully initialized.
    # We open the collection directly (not via ping) so that _get_collection's
    # hnsw:num_threads=1 fix is applied before _warn_if_hnsw_threads_unset runs.
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _mp._get_collection, True)
        logger.info("Palace client warmed up.")
    except Exception as e:
        logger.warning("Warmup collection open failed (non-fatal): %s", e)
    _log_kg_writethrough_stages(os.environ, logger)
    _log_mempalace_canary(logger)
    _log_postgres_memcg_canary(logger)
    await _warn_if_hnsw_threads_unset()

    # Signal systemd that startup is complete (Type=notify in service file).
    _sd_notify("READY=1\n")

    # Start systemd watchdog loop if WatchdogSec is configured.
    # Stash the task on app.state so shutdown can cancel it cleanly —
    # otherwise uvicorn will wait on it until systemd SIGKILLs.
    # First /status/fast snapshot in the background, so the first session after
    # a restart is served from memory too.
    if _postgres_dsn():
        _STATUS_SNAPSHOT.warm()

    if _startup_feed is not None:
        _startup_feed.set()
    app.state.watchdog_task = None
    wdog_secs = _watchdog_interval()
    if wdog_secs > 0:
        app.state.watchdog_task = asyncio.create_task(_watchdog_loop(wdog_secs))
        logger.info("Systemd watchdog active (interval=%ds, tick=%ds).", wdog_secs, _watchdog_tick(wdog_secs))

    # Flow b459078a: the re-mine tail pass. Off unless PALACE_REMINE_TAIL=1.
    app.state.remine_task = _start_remine_task()

    # File-watcher service: mines configured directories on file change.
    # Configured via PALACE_WATCH_DIRS (comma-separated path[=wing]).
    # Mirrors the pattern used by the /mine endpoint above.
    app.state.watcher = None
    # Active auto-mine subprocesses (#136 problem B). Tracked here so the
    # lifespan shutdown can terminate them cleanly before systemd has to
    # SIGKILL the cgroup. _internal_mine adds the proc on spawn and removes
    # it on completion via try/finally.
    app.state.active_mines = set()
    # Queued (202) hook mines survive a restart on disk; nothing else would
    # replay them until the next repair. Recover an interrupted batch and
    # start the drainer if anything is waiting.
    try:
        _recover_orphaned_processing(_pending_mines_path(), _pending_mines_path() + ".processing")
        if os.path.isfile(_pending_mines_path()):
            _kick_mine_drain()
            _log.info("startup: pending-mines queue present — background drainer started")
    except Exception:
        _log.exception("startup: pending-mines recovery failed (non-fatal)")
    try:
        from watcher import WatcherService, make_async_mine_fn, parse_watch_dirs

        # Translate watch paths from the client namespace to the daemon
        # namespace BEFORE the is_dir() check. Without this, an env var
        # written as /home/jp/Projects/... would always be skipped on
        # the daemon (Copilot finding on jphein/palace-daemon#2).
        targets = parse_watch_dirs(translator=_translate_client_path)
        loop = asyncio.get_running_loop()

        async def _internal_mine(path: str, wing: str) -> None:
            # parse_watch_dirs already translated the path; this guard
            # catches edge cases (target deleted after startup, etc.).
            dir_path = Path(path)
            if not dir_path.is_dir():
                logger.warning("watcher: skipping mine for non-dir path %s", path)
                return
            # Hard auto-mine kill-switch (#190). Absolute env gate, checked
            # FIRST: unlike the advisory bench lock below (which gates only
            # newly-spawned mines and has a finish→next-tick window a mine
            # can slip through), PALACE_DISABLE_AUTOMINE means zero auto-mine
            # for the process lifetime. Set it for heavy sustained-ingest
            # benches (SME #91) where the advisory lock's window is unsafe.
            disabled, why = _automine_disabled()
            if disabled:
                logger.info(
                    "watcher: auto_mine_disabled (%s, path=%s, wing=%s)",
                    why, path, wing,
                )
                return
            # Bench-active lock (#104) — pause auto-mine while an external
            # bench is driving the daemon hard. The lock file is touched by
            # the bench runner; daemon checks per-tick and skips spawning.
            # Stale locks (default >6h old) are ignored so a crashed bench
            # doesn't wedge auto-mine indefinitely.
            active, reason = _bench_lock_active()
            if active:
                logger.info(
                    "watcher: auto_mine_paused (reason=bench-active.lock present, %s, path=%s, wing=%s)",
                    reason, path, wing,
                )
                return
            # Low disk: skip this tick; the watcher fires again on the next change.
            floor_problem = _mine_disk_floor_problem()
            if floor_problem:
                logger.warning(
                    "watcher: auto_mine_paused (%s, path=%s, wing=%s)", floor_problem, path, wing
                )
                return
            # Wing is already canonical here — parse_watch_dirs normalizes
            # at the env-parse boundary post-#179 (was use-time normalize
            # pre-#179). If a future caller invokes _internal_mine outside
            # the watch-dirs path with an un-canonicalized wing, the
            # mempalace subprocess will canonicalize again; the only
            # consequence of skipping a defensive normalize here is a
            # potentially-extra subprocess invocation in that edge case.
            mempalace_bin = os.path.join(os.path.dirname(sys.executable), "mempalace")
            argv = [mempalace_bin, "mine", path, "--mode", "projects", "--wing", wing]
            # Same pattern as /mine endpoint: list-form argv, no shell.
            async with _mine_sem:
                proc = await _spawn_mine(argv)
                # Track the proc so the lifespan shutdown can terminate it
                # cleanly (#136 problem B). discard() in finally is
                # idempotent and tolerant of the proc already being gone.
                app.state.active_mines.add(proc)
                try:
                    stdout, stderr = await proc.communicate()
                finally:
                    app.state.active_mines.discard(proc)
            if proc.returncode != 0:
                # Surface the actual subprocess output — the rc alone hides
                # 'No mempalace.yaml found' / 'directory not readable' /
                # python tracebacks that operators need to diagnose.
                # Closes Copilot finding on jphein/palace-daemon#3.
                logger.warning(
                    "watcher mine returned %s for %s\n  stderr: %s\n  stdout: %s",
                    proc.returncode,
                    path,
                    (stderr or b"")[:2000].decode(errors="replace")[:500],
                    (stdout or b"")[-2000:].decode(errors="replace")[-500:],
                )

        watcher = WatcherService(make_async_mine_fn(loop, _internal_mine))
        watcher.start(targets)
        # Only publish the watcher to app.state when it actually started
        # observing — otherwise GET /watch would report running:true on
        # an idle/disabled service (Copilot finding on jphein/palace-daemon#2).
        if watcher.is_running:
            app.state.watcher = watcher
    except Exception as e:
        logger.warning("File-watcher startup failed (non-fatal): %s", e)

    # Startup is done: every module that matters is loaded. Close the exception-class name table (pd#428).
    _class_only_errors.close_admission()

    yield

    # --- Shutdown: cancel background tasks first so uvicorn isn't blocked ---
    logger.info("Lifespan: shutting down, flushing memories...")
    wdog_task = getattr(app.state, "watchdog_task", None)
    if wdog_task is not None and not wdog_task.done():
        wdog_task.cancel()
        try:
            await asyncio.wait_for(wdog_task, timeout=3.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    # A /backfill-age/status breakdown scan has a 60 s statement timeout, longer than TimeoutStopSec (30 s):
    # stop it. The scans run on daemon threads, so one the stop could not end does not hold the exit; it is
    # logged (the stop's own warning says how many were connecting and running).
    try:
        import backfill_routes as _backfill_routes_for_stop

        if not await _backfill_routes_for_stop.stop_breakdown_scans():
            logger.warning("Shutdown goes on with breakdown scan(s) still in flight (not waited for)")
    except Exception as e:
        logger.error("Error cancelling breakdown scans (non-fatal): %s", type(e).__name__)
    remine_task = getattr(app.state, "remine_task", None)
    if remine_task is not None and not remine_task.done():
        # It only queues; a mine it queued belongs to the drain and is stopped with the others below.
        remine_task.cancel()
        try:
            await asyncio.wait_for(remine_task, timeout=3.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    # The redact needle refresher is not stopped here: it is a daemon thread, so it never holds the process,
    # and a stop can wait behind a write-path vault fetch (xreview r2 on #355: a bounded await would still
    # leave that wait on an executor thread that interpreter exit joins).
    # Terminate any active auto-mine subprocesses before stopping the watcher
    # (#136 problem B). Without this, systemd has to SIGKILL the cgroup at
    # TimeoutStopSec, leaving the child process to be reaped at the cgroup
    # boundary rather than via the daemon's own teardown.
    #
    # Order: SIGTERM all, then wait briefly for each, then SIGKILL stragglers.
    # The total cleanup budget is configurable via
    # PALACE_MINE_SHUTDOWN_TIMEOUT_S (default 3) — must stay well under
    # systemd's TimeoutStopSec (30s) given everything else in shutdown.
    active_mines = list(getattr(app.state, "active_mines", set()) or ())
    if active_mines:
        mine_shutdown_s = float(os.environ.get("PALACE_MINE_SHUTDOWN_TIMEOUT_S", "3"))
        logger.info(
            "Lifespan: terminating %d active mine subprocess(es) (budget=%.1fs)",
            len(active_mines), mine_shutdown_s,
        )
        for proc in active_mines:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            except Exception as e:
                logger.warning("mine terminate failed (pid=%s): %s", getattr(proc, "pid", "?"), e)
        for proc in active_mines:
            try:
                await asyncio.wait_for(proc.wait(), timeout=mine_shutdown_s)
            except asyncio.TimeoutError:
                logger.warning(
                    "mine pid=%s did not exit within %.1fs after SIGTERM; sending SIGKILL",
                    getattr(proc, "pid", "?"), mine_shutdown_s,
                )
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                except Exception as e:
                    logger.warning("mine kill failed (pid=%s): %s", getattr(proc, "pid", "?"), e)
    try:
        watcher = getattr(app.state, "watcher", None)
        if watcher is not None:
            watcher.stop()
            logger.info("WatcherService stopped.")
    except Exception:
        logger.exception("WatcherService stop failed (non-fatal)")
    # Shutdown flush — bounded so it can't exceed systemd's TimeoutStopSec
    # and force the SIGKILL escalation path (#136). The MCP `_call` wrapper
    # has its own PALACE_MCP_TOOL_TIMEOUT_SECONDS guard (default 60s), which
    # is longer than the 30s systemd budget — so we wrap the call with an
    # outer wait_for that's safely below TimeoutStopSec. If the flush
    # exceeds the deadline we log and continue teardown rather than letting
    # systemd hammer the daemon with SIGKILL mid-checkpoint.
    SHUTDOWN_FLUSH_TIMEOUT_S = float(os.environ.get("PALACE_SHUTDOWN_FLUSH_TIMEOUT_S", "10"))
    try:
        await asyncio.wait_for(
            _call(
                {
                    "jsonrpc": "2.0", "id": "shutdown",
                    "method": "tools/call",
                    "params": {"name": "mempalace_memories_filed_away", "arguments": {}},
                },
                retry_on_hnsw=False,
            ),
            timeout=SHUTDOWN_FLUSH_TIMEOUT_S,
        )
        logger.info("Flush complete.")
    except asyncio.TimeoutError:
        logger.warning(
            "Shutdown flush exceeded %.1fs (PALACE_SHUTDOWN_FLUSH_TIMEOUT_S); "
            "continuing teardown to stay under systemd TimeoutStopSec.",
            SHUTDOWN_FLUSH_TIMEOUT_S,
        )
    except Exception as e:
        logger.error("Error during shutdown flush: %s", e)

    # --- Shutdown: explicit ChromaDB client teardown ---
    # We keep the cache-only drop (close=False) here rather than the
    # deterministic close() that the /mine path uses: the process is exiting,
    # so the OS reclaims the file lock regardless, and this gc+sleep dance is
    # the battle-tested path for letting chromadb's background flush threads
    # finish before exit. The flush above triggers a checkpoint; this block
    # ensures the client is torn down — drop refs, force a GC pass, then sleep
    # briefly so chromadb's background flush threads finish writing
    # before the process exits. Without this, SIGTERM at the wrong
    # millisecond leaves the HNSW segment in partial-flush corruption:
    # data_level0.bin written, link_lists.bin not yet, the chromadb
    # metadata file missing. The integrity gate then quarantines on
    # next open and we burn cycles rebuilding the index every restart.
    # See #8.
    try:
        _drop_chroma_client(close=False)
        import gc
        gc.collect()
        # Two seconds is empirically enough on this palace; chromadb's
        # internal flush thread completes its work in ~hundreds of ms
        # after the refs are dropped. If your palace is much larger,
        # consider raising this — but the daemon will be SIGKILLed at
        # TimeoutStopSec (30s by default), so don't exceed that.
        # asyncio.sleep, not time.sleep — we're still inside the event loop.
        await asyncio.sleep(2.0)
        logger.info("ChromaDB client torn down cleanly.")
    except Exception as e:
        logger.error("Error during chromadb teardown (non-fatal): %s", e)


app = FastAPI(title="palace-daemon", lifespan=lifespan)

# Count every 401 the daemon sends (instruments.py): eight days of rejected
# hook saves went unseen because a rejected POST read as healthy (2026-11-04).
import instruments as _instruments  # noqa: E402

app.add_middleware(_instruments.AuthRejectionCounter)

# An exception that escapes a route is answered and logged by class name only: uvicorn's own traceback
# would print the message, and a driver error can quote the DSN (class_only_errors.py says why this is a
# middleware). Added last, so it is the outermost of the app's middleware; keep it after every other
# add_middleware. The DSN is read when a failure is recorded, not here.
import class_only_errors as _class_only_errors  # noqa: E402

_class_only_errors.install(app, dsn=lambda: _postgres_dsn())

# /status/fast is served from a stale-while-revalidate snapshot
# (status_snapshot.py): its three full counts took 1.0-1.4 s and every
# SessionStart asks for them. A finished mine marks it stale.
import status_snapshot as _status_snapshot  # noqa: E402

_STATUS_SNAPSHOT = _status_snapshot.SnapshotCache(
    # A waiting request keeps the 3 s statement timeout; the background refresh,
    # which nobody waits on, gets 30 s (2026-11-17: under I/O load every 3 s refresh
    # timed out for two hours, and /status/fast went 500 everywhere).
    lambda: _fast_status_payload(),
    refresh_compute=lambda: _fast_status_payload(statement_timeout_s=30),
    # A refresh that fails while a stale snapshot is served still counts as a
    # fast-path failure: it is the same timeout, seen earlier (#323).
    on_failure=lambda e: _instruments.record_fast_failure("status_snapshot", e),
)


# ── MCP proxy ─────────────────────────────────────────────────────────────────

@app.post("/mcp")
async def mcp_proxy(request: Request, x_api_key: str | None = Header(default=None)) -> JSONResponse:
    _check_auth(x_api_key)
    _refuse_preview(_dry_run_given(request))  # a passthrough: the preview belongs to the tool (nebula N1 on pd#494)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    # Fast-intercept the two tools that scan the full corpus upstream
    # (mempalace_status sweeps chroma metadata; mempalace_kg_stats runs
    # three full Cypher graph walks). Both have direct-SQL equivalents
    # that return the same envelope shape in sub-millisecond time.
    # The dispatch table is built per-request rather than at module load
    # so the helpers can live next to their /status/fast / /graph cousins
    # below — they aren't defined yet at this point in the source file.
    # Issue #49.
    params = body.get("params") if isinstance(body, dict) else None
    tool = params.get("name") if isinstance(params, dict) else None
    arguments = params.get("arguments") if isinstance(params, dict) else None
    if not isinstance(arguments, dict):
        arguments = {}

    # Fast-intercepts that have an upstream MCP equivalent — failures fall
    # through to the slow path so behaviour matches the upstream MCP server.
    # The eligibility rule and the runner are shared with `_call` (#299), so
    # the HTTP door and the internal door cannot disagree about which tools
    # are answered from SQL.
    fast_fn = _fast_intercept_fn(tool, arguments)
    if fast_fn is not None:
        payload = await _run_fast_intercept(tool, fast_fn, origin="/mcp")
        if isinstance(payload, BaseException):
            return JSONResponse(content=_fast_failure_envelope(body.get("id"), tool, payload))
        return JSONResponse(content=_fast_result_envelope(body.get("id"), payload))

    # Daemon-native tools (#93): rooms CRUD + wakeup + mined. These have no
    # upstream MCP equivalent — the CLI commands they replace open a local
    # ChromaDB client which breaks under daemon-strict mode. JSON-RPC error
    # codes (-32602 invalid params, -32004 backend down, -32000 internal)
    # let the CLI consumer branch on failure mode rather than guessing.
    native_fn = _DAEMON_NATIVE_TOOLS.get(tool)
    if native_fn is not None:
        # a daemon-native write never goes through _call: the hold gate is asked here (rooms_rename, Oracle r1 L5)
        held = await _write_hold(tool, arguments)
        if held is not None:
            _log.warning("%s refused: %s", tool, held.message)
            return JSONResponse(content=_fast_result_envelope(body.get("id"), held.payload()))
        loop = asyncio.get_running_loop()
        try:
            payload = await loop.run_in_executor(None, native_fn, arguments)
            envelope = {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, default=str)}]
                },
            }
            return JSONResponse(content=envelope)
        except _DaemonToolError as e:
            envelope = {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "error": {"code": e.code, "message": str(e), "data": e.data},
            }
            return JSONResponse(content=envelope)
        except Exception as e:
            _class_only_errors.log_failure(e, "POST", f"/mcp {tool}")
            # If the underlying cause is a DB OperationalError (postgres
            # bouncing mid-query, not at connect time — _connect_postgres
            # already records connect-time errors), capture it for the
            # /health observability hook so the silent-failure pattern
            # from #97 stays visible.
            try:
                import psycopg2 as _ps2
                if isinstance(e, _ps2.OperationalError):
                    _record_db_error(e, secrets=_class_only_errors.dsn_secrets(_postgres_dsn))
            except Exception:
                pass
            envelope = {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "error": {"code": -32000, "message": f"internal error ({_class_only_errors.class_name(e)})"},
            }
            return JSONResponse(content=envelope)

    # tools/list augmentation (#140). The upstream mempalace MCP server
    # doesn't know about the 6 daemon-native tools registered in
    # daemon_tools.DAEMON_NATIVE_TOOLS, so its tools/list response misses
    # them and MCP clients (Claude Code, Claude Desktop, anyone using the
    # standard discovery handshake) can't find them. We forward to
    # upstream, then merge in the daemon-native descriptors before
    # returning. tools/call already routes through the dispatch above
    # — this just closes the discovery gap.
    method = body.get("method") if isinstance(body, dict) else None
    if method == "tools/list":
        response = await _call(body)
        try:
            from daemon_tools import DAEMON_NATIVE_TOOL_DESCRIPTORS
            upstream_tools = response.get("result", {}).get("tools", []) if isinstance(response, dict) else []
            existing_names = {t.get("name") for t in upstream_tools if isinstance(t, dict)}
            # Skip any descriptor whose name already appears upstream so
            # we never produce a duplicate. (Defensive — the daemon-native
            # names were chosen to not collide, but a future mempalace
            # release adding the same names would otherwise silently
            # produce duplicates.)
            additions = [
                d for d in DAEMON_NATIVE_TOOL_DESCRIPTORS
                if d["name"] not in existing_names
            ]
            if additions and isinstance(response, dict) and isinstance(response.get("result"), dict):
                response["result"]["tools"] = list(upstream_tools) + additions
        except Exception:
            _log.exception("tools/list augmentation failed (non-fatal)")
        return JSONResponse(content=response)

    response = await _call(body)
    return JSONResponse(content=response)


# ── REST convenience endpoints ────────────────────────────────────────────────

def _git_facts() -> dict:
    """The running tree's commit, read once at import (realm-sigil contract; status.realm.watch sigil-coverage).
    Three git calls, 5 s each at most (15 s worst case, once per process; 19 ms measured on the live tree). A call
    that fails or times out is told apart from one that printed nothing: a status that could not be read counts as
    dirty, never as clean (xreview r1 on #333)."""
    here = os.path.dirname(os.path.abspath(__file__))

    def git(*args: str) -> str | None:
        try:
            return subprocess.run(["git", "-C", here, *args], capture_output=True, text=True, timeout=5,
                                  check=True).stdout.strip()
        except Exception:
            return None
    status = git("status", "--porcelain", "--untracked-files=no")
    short = git("rev-parse", "--short", "HEAD")
    return {"hash": short or "dev",
            "branch": git("rev-parse", "--abbrev-ref", "HEAD") or "unknown",
            "dirty": status is None or bool(status) or not short}


_GIT = _git_facts()
_STARTED = datetime.now(timezone.utc)


@app.get("/api/version")
async def api_version():
    """realm-sigil version contract; unauthenticated like /health (names a commit, nothing about the palace)."""
    from realm_sigil import version_dict
    now = datetime.now(timezone.utc)
    return JSONResponse(content=version_dict(
        "palace-daemon", "MemPalace HTTP daemon", "fantasy", "https://github.com/techempower-org/palace-daemon",
        hash=_GIT["hash"], branch=_GIT["branch"], dirty=_GIT["dirty"],
        started=_STARTED.strftime("%Y-%m-%dT%H:%M:%SZ"), uptime=int((now - _STARTED).total_seconds())),
        headers={"Cache-Control": "no-store"})


# ── /health's postgres memcg reading, kept off the request path ──────────────
#
# One `docker stats` call per PALACE_MEMCG_TTL_S (30 s), on its own one-thread pool so the 1-2 s call
# never holds one of the four fast-pool workers /health and the fast routes share. /health returns the
# last reading (it carries its own `probed_at`) and, when that is older than the TTL, starts one refresh
# without waiting for it. A failed probe is remembered as None for the TTL too, so a docker that is down
# is not asked again on every request.
_PROBE_EXECUTOR = _futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="palace-probe")
_memcg_cache: dict = {"at": None, "value": None}
_memcg_task: "asyncio.Future | None" = None


def _memcg_store(fut) -> None:
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        # The class only: the text of a subprocess failure is not ours to print.
        _log.warning("/health: memcg probe raised %s", type(exc).__name__)
    _memcg_cache["value"] = None if exc is not None else fut.result()
    _memcg_cache["at"] = _time.monotonic()


def _memcg_snapshot() -> "dict | None":
    """The last memcg reading; starts one background refresh when it is older than the TTL."""
    global _memcg_task
    at = _memcg_cache["at"]
    ttl = _bg_cache.env_seconds("PALACE_MEMCG_TTL_S", 30.0)  # unreadable, NaN, inf or < 0: 30 s
    stale = at is None or ttl <= 0 or _time.monotonic() - at >= ttl
    loop = asyncio.get_running_loop()
    idle = _memcg_task is None or _memcg_task.done() or _memcg_task.get_loop() is not loop
    if stale and idle:
        _memcg_task = loop.run_in_executor(_PROBE_EXECUTOR, _postgres_memcg_status)
        _memcg_task.add_done_callback(_memcg_store)
    return _memcg_cache["value"]


def _loaded_redact_sha() -> str | None:
    """sha256 of the mempalace.redact source this process imported, read once at import (row fee2d43c):
    CHECK palace-secret-drawers judges with the redactor on disk, and compares this to know whether the
    daemon's writes were redacted by the same rules. None when it cannot be read."""
    try:
        from mempalace import redact as _redact_mod

        return hashlib.sha256(Path(_redact_mod.__file__).read_bytes()).hexdigest()
    except Exception:  # noqa: BLE001 -- unknown, never fatal: the check then keeps the daemon's start
        return None


_REDACT_SHA = _loaded_redact_sha()


_GIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _checkout_head(path) -> str | None:
    """The commit HEAD names in the git checkout that tracks ``path``, or None.

    None when ``path`` is in no checkout, when the checkout around it does not track it (a package installed
    into a venv that sits inside some other checkout is not that checkout's code), when the checkout has no
    commit, or when git is missing, fails or takes longer than 2 s. Never raises. GIT_* variables are dropped
    so the read is of the file's own checkout, not one the environment points at."""
    try:
        target = Path(path).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        common = {"capture_output": True, "text": True, "timeout": 2, "env": env, "stdin": subprocess.DEVNULL}
        tracked = subprocess.run(
            ["git", "-C", str(target.parent), "ls-files", "--error-unmatch", "--", target.name], check=False, **common)
        if tracked.returncode != 0:
            return None
        head = subprocess.run(
            ["git", "-C", str(target.parent), "rev-parse", "--verify", "-q", "HEAD"], check=False, **common)
        sha = head.stdout.strip() if head.returncode == 0 else ""
        return sha if _GIT_SHA.fullmatch(sha) else None
    except Exception:  # noqa: BLE001 -- unknown, never fatal: /health then says None
        return None


def _loaded_code_shas() -> dict:
    """The commit each part of the running code was started from, read once at import like redact_sha, so
    /health can say what a deploy runs. The trees on disk can move after the start; these do not. Commit
    shas or None only: /health is unauthenticated, so no path, branch or environment value."""
    try:
        import mempalace as _mempalace_pkg

        mempalace_file = _mempalace_pkg.__file__
    except Exception:  # noqa: BLE001
        mempalace_file = None
    return {
        "palace_daemon": _checkout_head(__file__),
        "mempalace": _checkout_head(mempalace_file) if mempalace_file else None,
    }


_CODE_SHAS = _loaded_code_shas()


@app.get("/health")
async def health():
    # Bypass semaphores — health must respond even when all slots are busy.
    loop = asyncio.get_running_loop()
    _ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    result = await loop.run_in_executor(_FAST_EXECUTOR, _mp.handle_request, _ping) or {}
    # Test actual collection access so /health reflects true palace state.
    palace_ok = False
    try:
        col = await loop.run_in_executor(_FAST_EXECUTOR, _mp._get_collection)
        palace_ok = col is not None
    except Exception as e:
        # /health degrades to "degraded" (503) when the collection can't
        # open. Log the specific cause so operators don't have to guess
        # whether it's postgres down, AGE init failure, or a mempalace bug.
        # Lesson from #157: silent except: pass hides bugs for weeks.
        _log.warning("/health: collection open failed → status=degraded: %s", e)
    cl = _crash_loop_state()
    # #143: crash_loop is informational, NOT a service-down signal.
    # Returning 503 for crash_loop caused monitoring tools to interpret
    # "had a few deploys recently" as "service is failing" — exactly
    # backwards. status now reflects whether the palace can actually
    # serve traffic; the crash_loop fields stay in the body as
    # observability data but don't drive the HTTP code.
    status = "ok" if palace_ok else "degraded"
    # #97 observability hooks: db_errors counter + postgres memcg pressure.
    # If the memcg probe fails (docker down, container missing) we omit
    # the field rather than degrading /health's status. The probe is served
    # from a cache refreshed in the background (_memcg_snapshot): `docker
    # stats --no-stream` takes 1-2 s here, not the ~50 ms once assumed, and
    # /health waited for it on every call (measured 2026-12-17: /health
    # 1.99 s, three of three).
    db_errors = _db_errors_summary(window_s=300.0)
    memcg = _memcg_snapshot()
    payload = {
        "status": status, "daemon": "palace-daemon", "version": VERSION,
        "palace": result, **cl,
        "db_errors": db_errors,
        "redact_sha": _REDACT_SHA,
        "code": dict(_CODE_SHAS),
    }
    # How many holds the daemon cannot read: while one stands every wing write is refused (fail closed, Sen
    # 2026-12-26 10:51). /mine/status and the log name them (Flow a930b6e9). Informational: never a 503.
    try:
        payload["unreadable_holds"] = len(await loop.run_in_executor(_FAST_EXECUTOR, _unreadable_holds))
    except Exception as exc:  # noqa: BLE001
        _log.warning("/health: hold scan failed (%s)", type(exc).__name__)
        payload["unreadable_holds"] = None  # not known, which is not 0
    if memcg is not None:
        payload["postgres_memcg"] = memcg
    # 503 only when palace_ok=False (the daemon truly can't serve). A
    # crash_loop=True reading with palace_ok=True returns 200 with the
    # informational fields populated, so monitoring tools can read
    # restart_count without auto-restarting the service.
    if status != "ok":
        return JSONResponse(content=payload, status_code=503)
    return payload


# ── /health/ready — search-path readiness (mempalace#384) ────────────────────
#
# /health deliberately avoids the query path: it must answer instantly and
# under load, so it only opens the collection. That design made the
# 2026-07..08 searcher outage (UnboundLocalError in every hybrid search)
# invisible to monitoring — /health stayed green for a month while every
# mempalace_search call 500'd. /health/ready closes that gap: it runs the
# real mempalace_search MCP tool (the exact code path that broke) and turns
# the outcome into a keyless, content-free ready/failing signal.
#
# Keyless by the same argument as /health: external monitors shouldn't need
# a palace API key to know the service is broken. Because it is keyless, the
# response NEVER carries search results or error message text (messages can
# embed tracebacks); failures expose only the JSON-RPC error code. The full
# error is logged server-side for operators.
#
# Poll-safe: the probe result is cached for PALACE_READY_TTL_SECONDS
# (default 30) behind a single-flight lock, so aggressive polling costs one
# limit-1 search per TTL window, not one per request.

PALACE_READY_TTL_SECONDS = float(os.getenv("PALACE_READY_TTL_SECONDS", "30"))
_READY_PROBE_QUERY = "palace readiness probe"
_ready_cache: dict = {"at": 0.0, "ok": None, "error_code": None, "latency_ms": None}
_ready_lock = asyncio.Lock()


async def _run_ready_probe() -> dict:
    """Run one limit-1 mempalace_search through _call and summarize it.

    Returns the new cache entry. Never raises: any exception is folded
    into ok=False with the class name logged (not exposed).
    """
    started = _time.monotonic()
    try:
        result = await _call({
            "jsonrpc": "2.0", "id": 1,
            "method": "tools/call",
            "params": {
                "name": "mempalace_search",
                "arguments": _search_args(_READY_PROBE_QUERY, 1),
            },
        })
        error = result.get("error") if isinstance(result, dict) else None
        ok = error is None
        error_code = error.get("code") if isinstance(error, dict) else None
        if not ok:
            _log.warning(
                "/health/ready: search probe FAILING (code=%s): %s",
                error_code,
                (error or {}).get("message", ""),
            )
    except Exception as e:
        ok = False
        error_code = -32000
        _log.warning("/health/ready: search probe raised %s: %s", type(e).__name__, e)
    return {
        "at": _time.time(),
        "ok": ok,
        "error_code": error_code if not ok else None,
        "latency_ms": int((_time.monotonic() - started) * 1000),
    }


@app.get("/health/ready")
async def health_ready():
    global _ready_cache
    cached = True
    if _time.time() - _ready_cache["at"] >= PALACE_READY_TTL_SECONDS:
        async with _ready_lock:
            # Re-check under the lock: a concurrent request may have just
            # refreshed the cache while this one waited.
            if _time.time() - _ready_cache["at"] >= PALACE_READY_TTL_SECONDS:
                _ready_cache = await _run_ready_probe()
                cached = False
    payload = {
        "status": "ready" if _ready_cache["ok"] else "failing",
        "probe": "mempalace_search",
        "latency_ms": _ready_cache["latency_ms"],
        "cached": cached,
        "ttl_seconds": PALACE_READY_TTL_SECONDS,
    }
    if not _ready_cache["ok"]:
        payload["error_code"] = _ready_cache["error_code"]
        return JSONResponse(content=payload, status_code=503)
    return payload


def _search_args(query: str, limit: int) -> dict:
    """Build the mempalace_search MCP tool arguments dict.

    Param-name fidelity matters: the MCP tool's input_schema declares
    ``limit`` and unknown keys are silently dropped by the
    schema-whitelist filter in ``mempalace.mcp_server.handle_request``.
    Earlier daemon versions passed ``max_results`` here, which never
    bound and quietly capped every /search response at the default 5.
    """
    return {"query": query, "limit": limit}


# ── Search routes (palace-daemon#101 slice #3) ────────────────────────────────
# The five MCP-backed search endpoints (/search, /search/hybrid,
# /search/keyword, /search/age-fused, /context) live in search_routes.py.
# Their handlers resolve core symbols via ``import main`` at request time,
# so test patches on main._call / main._load_age_extractor / main._mp /
# main._rerank stay effective. _search_args (above) and _load_age_extractor
# (below) remain here — the extracted handlers call them as
# main._search_args / main._load_age_extractor.
from search_routes import router as _search_router  # noqa: E402
app.include_router(_search_router)
# Re-export the handlers the test suite invokes directly
# (test_search_age_fused_hydration, test_search_hybrid_fusion_mode).
from search_routes import search_age_fused, search_hybrid  # noqa: E402,F401


def _load_age_extractor():
    """Lazy load the entity extractor for /search/age-fused.

    Tries SME's regex extractor first; falls back to mempalace's builtin.
    Cached on first call.
    """
    global _AGE_EXTRACTOR_CACHE
    if "_AGE_EXTRACTOR_CACHE" in globals():
        return _AGE_EXTRACTOR_CACHE
    try:
        from sme.extractors.regex import extract as ex  # type: ignore
    except ImportError:
        try:
            from mempalace.kg_writethrough import _builtin_regex_extractor as ex  # type: ignore
        except ImportError:
            ex = None
    _AGE_EXTRACTOR_CACHE = ex
    return ex


# /window + /source: time-ordered and by-source listings (mempalace#500,
# #502). Kept in their own module so /list's "approximates insertion
# order" contract and its chunk-group cache stay untouched.
import window_routes as _window_routes  # noqa: E402

app.include_router(_window_routes.router)


@app.get("/list")
async def list_drawers(
    # palace-daemon#179: wing/room canonicalization via dependency.
    wing: str | None = Depends(_rooms.wing_filter_dep),
    room: str | None = Depends(_rooms.room_validator_dep),
    limit: int = 20,
    offset: int = 0,
    x_api_key: str | None = Header(default=None),
):
    """List drawers by metadata (wing/room) — no search query required.

    Wraps mempalace's ``mempalace_list_drawers`` MCP tool. Unlike /search,
    this is an unranked listing pulled directly from sqlite metadata, so
    it's the right path for browsing a wing without an embeddable query
    (e.g. a "show me everything in wing=reflect" panel that just wants
    a flat list, not a vector top-N).

    Ordering is whatever ``mempalace_list_drawers`` returns — currently
    the natural sqlite metadata-table order, which approximates insertion
    order but is not guaranteed to be strictly chronological. Pass
    ``limit`` / ``offset`` for pagination.

    Either ``wing`` or ``room`` (or both) can be supplied; with neither,
    returns the first ``limit`` drawers across the whole palace.
    """
    _check_auth(x_api_key)
    # wing/room already canonicalized by dependencies (palace-daemon#179).
    # #231 fast path: the upstream tool fetches EVERY drawer (documents
    # included) before slicing the page — ~50s at 490K drawers with no
    # wing filter. The SQL fast path serves the same envelope in ms. A
    # failure is a 503 naming the cause, never that full fetch (#323).
    if PALACE_MCP_FAST_INTERCEPT:
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(
                None,
                lambda: _fast_list_payload(
                    wing=wing, room=room, limit=int(limit), offset=int(offset)
                ),
            )
        except Exception as e:
            _instruments.record_fast_failure("/list", e)
            _log.warning(
                "/list fast path failed (%s); 503, not the full-drawer tool (#323)", _class_only_errors.class_name(e)
            )
            raise HTTPException(
                status_code=503,
                # The class only, never str(e): a driver error's message can quote the DSN.
                detail=f"/list fast path failed ({_class_only_errors.class_name(e)}); not falling back to the "
                "full-drawer tool (palace-daemon #323). Retry shortly.",
            )
    args: dict = {"limit": int(limit), "offset": int(offset)}
    if wing is not None:
        args["wing"] = wing
    if room is not None:
        args["room"] = room
    result = await _call({
        "jsonrpc": "2.0", "id": 1,
        "method": "tools/call",
        "params": {"name": "mempalace_list_drawers", "arguments": args},
    })
    return _unwrap(result)


def _dry_run_given(request: Request) -> bool:
    """Whether the request carries a ``dry_run`` parameter at all, in any spelling (``?dry_run`` alone included).
    A stand-in request without query parameters (a handler called directly, as tests and internal callers do)
    carries none; every HTTP request has them."""
    params = getattr(request, "query_params", None)
    return params is not None and "dry_run" in params


def _refuse_preview(given: bool) -> None:
    """For a route with no preview: a ``dry_run`` parameter is a 422 that runs nothing, never ignored (nebula N1 on
    pd#494: ``POST /mcp?dry_run=true`` dispatched a real write). Called after the auth check, like _preview_flag.
    Only a resolved True refuses: a handler called directly (tests, internal callers) gets the ``Depends`` default,
    which is not a request's flag."""
    if given is True:
        raise HTTPException(
            status_code=422,
            detail="this route has no dry_run preview: call it without dry_run (the README names the routes that have one)",
        )


def _dry_run_param(request: Request) -> bool | None:
    """``?dry_run=`` parsed strictly (#329, review round 1): exactly ``true`` or ``false``, at most once.

    FastAPI's bool coercion also takes ``1``, ``yes`` and ``on``; a preview flag that changes what a mutating route
    does must not be guessed at. Absent means false. Anything else (an empty value, another spelling, the parameter
    given twice) is None here, and the handler answers 422 after its auth check (``_preview_flag``; review round 2:
    a request without a key learns nothing, not even the flag's grammar), so a mistyped preview never runs as the
    real thing.
    """
    vals = request.query_params.getlist("dry_run")
    if not vals:
        return False
    if len(vals) == 1 and vals[0] in ("true", "false"):
        return vals[0] == "true"
    return None


def _preview_flag(value: Any) -> bool:
    """The handler's reading of ``dry_run``, after ``_check_auth``: None (a malformed flag) is a 422; True is a
    preview; anything else (False, or the ``Depends`` default a direct Python call passes) is the real route."""
    if value is None:
        raise HTTPException(status_code=422, detail="dry_run must be given once, as 'true' or 'false'")
    return value is True


@app.delete("/memory/{drawer_id}")
async def delete_memory(
    drawer_id: str,
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """Delete a drawer by id. Wraps mempalace_delete_drawer.

    ``?dry_run=true`` deletes nothing: it answers whether the drawer exists,
    read from the collection the daemon already has open, captured once and
    never through the tool's getter (#329; review round 5). It returns only the id and that yes or no (review rounds
    1-2: the real delete returns the id and its outcome, never the drawer's
    text, metadata, place or length). On a cold daemon it reads nothing and
    answers ``found: null`` with ``collection_open: false`` (round 4).
    """
    _check_auth(x_api_key)
    dry_run = _preview_flag(dry_run)  # after the auth check: a malformed flag is a 422 only for a caller with a key
    if dry_run:
        col = _open_collection_or_none()
        if col is None:
            # Review round 4: on a cold daemon the drawer read would open the collection (which may initialize
            # storage); a preview is never the request that does that, so it answers without reading.
            return {"dry_run": True, "would_delete": {"drawer_id": drawer_id, "found": None}, "collection_open": False}
        # Review round 5: the read goes through the collection captured here, never through the tool (whose
        # getter, after a reload or repair cleared the cache in between, would open one).
        try:
            found = await asyncio.get_running_loop().run_in_executor(None, _drawer_found_in, col, drawer_id)
        except Exception as exc:  # a failed read is said, by class, never guessed as found or not
            _log.warning("DELETE /memory preview: the drawer read failed (%s)", type(exc).__name__)
            return {"dry_run": True, "would_delete": {"drawer_id": drawer_id, "found": None}, "read_failed": True}
        return {"dry_run": True, "would_delete": {"drawer_id": drawer_id, "found": found}}
    result = await _call({
        "jsonrpc": "2.0", "id": 1,
        "method": "tools/call",
        "params": {"name": "mempalace_delete_drawer", "arguments": {"drawer_id": drawer_id}},
    })
    return _unwrap(result)


def _drawer_found_in(col: Any, drawer_id: str) -> bool:
    """Whether a delete would find ``drawer_id``, read from ``col`` only (review round 5): mempalace's own
    resolver (a physical row, or a logical drawer's chunk group, as the delete tool resolves it) when the
    installed version has it, else a direct id read without documents. The preview answers only this yes or
    no: never the drawer's text, metadata, wing, room or length (review round 2)."""
    resolve = getattr(_mp, "_collection_logical_drawer_record", None)  # tools_write is a fragment of mcp_server
    if callable(resolve):
        return resolve(col, drawer_id) is not None
    got = col.get(ids=[drawer_id], include=[])
    ids = got.get("ids") if isinstance(got, dict) else getattr(got, "ids", None)
    return bool(ids)


@app.patch("/memory/{drawer_id}")
async def update_memory(
    drawer_id: str,
    request: Request,
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """Update a drawer's content/wing/room. Wraps mempalace_update_drawer.

    Body keys (all optional, but at least one is required): ``content``,
    ``wing``, ``room``. Only supplied keys are forwarded to the underlying
    tool. An empty body returns 400 — that's an ambiguous no-op rather
    than something we should silently let through to mempalace.

    ``?dry_run=true`` updates nothing (Flow 1ab8da94): after the same body and room checks it answers the fields a
    write would change, whether the drawer is found (read as DELETE's preview reads it: from the already-open
    collection, ``found: null`` and ``collection_open: false`` on a cold daemon), and whether a hold on the target
    wing would refuse it. It never reads the drawer's text or place.
    """
    _check_auth(x_api_key)
    dry_run = _preview_flag(dry_run)
    try:
        body = await request.json()
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    args: dict = {"drawer_id": drawer_id}
    if "content" in body: args["content"] = body["content"]
    if "wing" in body: args["wing"] = body["wing"]
    if "room" in body: args["room"] = body["room"]
    if len(args) == 1:
        raise HTTPException(
            status_code=400,
            detail="PATCH /memory/{id} requires at least one of: content, wing, room.",
        )
    # Validate room before forwarding to mempalace — without this a PATCH
    # could let non-canonical room values into the DB even though POST
    # /memory rejects them. Same contract as the other room-accepting
    # endpoints.
    if "room" in args:
        _rooms.validate_room_or_raise(args["room"])
    if dry_run:
        # read_drawer False: the hold check reads no drawer (a cold daemon's preview opens nothing); it judges the
        # target wing only
        held = await _write_hold("mempalace_update_drawer", args, read_drawer=False)
        would = {"drawer_id": drawer_id, "found": None, "fields": sorted(k for k in args if k != "drawer_id")}
        answer = {"dry_run": True, "held": held is not None, "would_update": would}
        col = _open_collection_or_none()
        if col is None:
            return {**answer, "collection_open": False}
        try:
            would["found"] = await asyncio.get_running_loop().run_in_executor(None, _drawer_found_in, col, drawer_id)
        except Exception as exc:  # a failed read is said, by class, never guessed
            _log.warning("PATCH /memory preview: the drawer read failed (%s)", type(exc).__name__)
            return {**answer, "read_failed": True}
        return answer
    result = await _call({
        "jsonrpc": "2.0", "id": 1,
        "method": "tools/call",
        "params": {"name": "mempalace_update_drawer", "arguments": args},
    })
    unwrapped = _unwrap(result)
    _raise_if_held(unwrapped)
    return unwrapped


# ── Wing-slug + canonical-rooms validation (#101 twelfth slice) ────────────
# Lives in rooms.py now. main.py keeps the `_`-prefixed names alive via
# re-export so the /memory and /search route handlers and the /admin/
# refresh-rooms handler keep working unchanged.
#
# Tests that mutated `main._canonical_rooms_cache` directly were updated
# to mutate `rooms._canonical_rooms_cache` — module-level attribute
# writes don't propagate through re-exports, so the test needs to touch
# the source-of-truth binding in rooms.py.
# _rooms is imported earlier (near top-of-file) so route-signature
# Depends() references resolve. The from-imports below keep the
# `_`-prefixed names available without re-importing the module.
from rooms import (  # noqa: E402
    canonical_rooms as _canonical_rooms,
    normalize_wing_slug as _normalize_wing_slug,
)


from search_models import MemoryBody  # noqa: E402


def _raise_if_held(unwrapped) -> None:
    """POST and PATCH /memory answer a write a hold refused (``_write_hold``) with 409 and the shared error as the
    detail: the status the daemon already gives a request refused because of the bench lock
    (/graph/structural-stats) or a conflicting state (/repair in progress), and not a 400, which here means the
    request itself is malformed (a bad room, an empty PATCH)."""
    if isinstance(unwrapped, dict) and unwrapped.get("held") and unwrapped.get("error_code") == _WING_HELD:
        raise HTTPException(status_code=409, detail=unwrapped)


@app.post("/memory")
async def store_memory(
    body: MemoryBody,
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """Store a drawer (mempalace_add_drawer). ``?dry_run=true`` files nothing and scores nothing (Flow 1ab8da94): it
    answers the wing and room the drawer would be filed under (as validated and normalized), the content's length,
    and whether a hold would refuse the write."""
    _check_auth(x_api_key)
    dry_run = _preview_flag(dry_run)
    # palace-daemon#179: content/wing/room already validated +
    # canonicalized by MemoryBody at parse time. Empty wing coerces to
    # 'unknown' then normalizes; empty room coerces to 'discoveries'
    # then validates against the canonical set (HTTP 400 with structured
    # detail on typo, identical to pre-#179 behavior).
    content = body.content
    wing = body.wing
    room = body.room
    if dry_run:
        held = await _write_hold("mempalace_add_drawer", {"wing": wing, "room": room, "content": content})
        return {"dry_run": True, "held": held is not None,
                "would_add": {"wing": wing, "room": room, "chars": len(content)}}

    # Novelty scoring runs in parallel with the write — the score is
    # informational metadata, not a gate.  Fire both concurrently so NCD
    # doesn't add latency to the write path.
    from novelty import compute_novelty_for_write

    write_coro = _call({
        "jsonrpc": "2.0", "id": 1,
        "method": "tools/call",
        "params": {
            "name": "mempalace_add_drawer",
            "arguments": {"wing": wing, "room": room, "content": content},
        },
    })
    novelty_coro = compute_novelty_for_write(content, wing, room, _call)
    result, novelty_info = await asyncio.gather(write_coro, novelty_coro)

    unwrapped = _unwrap(result)
    _raise_if_held(unwrapped)
    if isinstance(unwrapped, dict) and unwrapped.get('success'):
        unwrapped['toast'] = f'Filed to {wing}/{room}'
    if isinstance(unwrapped, dict):
        unwrapped['novelty'] = novelty_info
    # mempalace#86: bubble warnings/errors up to the client. Default to
    # empty lists when paired with a mempalace that doesn't emit them.
    return _ensure_warnings_fields(unwrapped)


@app.post("/admin/refresh-rooms")
async def refresh_rooms(
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """Clear the canonical-rooms cache and rebuild it from the database.

    The /memory write boundary validates ``room`` against a cached set
    pulled from ``mempalace_canonical_rooms`` (postgres). The cache lives
    for the daemon's lifetime, so a freshly registered room (e.g. via
    ``mempalace rooms add``) is invisible until the daemon restarts —
    unless this endpoint is called.

    Behavior:
        * Drops ``_canonical_rooms_cache``.
        * Eagerly repopulates it by calling ``_canonical_rooms()``, which
          re-reads the postgres lookup table (or falls back to the spec's
          7 defaults when the table is absent or the backend isn't
          postgres).
        * Returns the new room list plus its count.

    Auth: standard ``X-API-Key`` (same ``PALACE_API_KEY`` as every other
    endpoint — palace-daemon has a single API-key model rather than a
    separate admin token).

    ``?dry_run=true`` reads the room set the way a refresh would and keeps the cache (Flow 1ab8da94): it answers the
    rooms, their count, and the rooms the refresh would add to or remove from the cached set.
    """
    _check_auth(x_api_key)
    if _preview_flag(dry_run):
        cached = _rooms._canonical_rooms_cache
        fresh = set(_rooms.read_canonical_rooms())
        before = set(cached) if cached is not None else set()
        return {"dry_run": True, "would_refresh": {
            "rooms": sorted(fresh), "count": len(fresh),
            "added": sorted(fresh - before), "removed": sorted(before - fresh)}}
    # #101 twelfth slice: the cache lives in rooms.py now. Mutate it
    # through the module so the live binding (not a re-exported alias)
    # is cleared.
    _rooms._canonical_rooms_cache = None
    rooms_list = sorted(_canonical_rooms())
    return {"refreshed": True, "rooms": rooms_list, "count": len(rooms_list)}


@app.get("/stats")
async def stats(x_api_key: str | None = Header(default=None)):
    _check_auth(x_api_key)
    tools = ["mempalace_kg_stats", "mempalace_graph_stats", "mempalace_status"]
    responses = await asyncio.gather(*[
        _call({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": {}}})
        for i, t in enumerate(tools, 1)
    ])
    kg, graph, status = [_unwrap(r) for r in responses]
    return {"kg": kg, "graph": graph, "status": status}


# ── Fast direct-SQL endpoints ───────────────────────────────────────
#
# Bypass the MCP dispatch + semaphore + executor pipeline entirely.
# Pure SQL against postgres with a short statement_timeout — never
# blocked by AGE graph locks, backfill workers, or collection-level
# operations. Designed for CLI tools that need sub-second responses.


# ── Bench-active lock (#104) ──────────────────────────────────────────────────
# Helpers extracted to bench_lock.py per #101 refactor. main.py re-exports
# the names as `_bench_lock_path` / `_bench_lock_active` so existing tests
# that mock `main._bench_lock_*` keep working without churn.

from bench_lock import bench_lock_path as _bench_lock_path  # noqa: E402
from bench_lock import bench_lock_active as _bench_lock_active  # noqa: E402
from bench_lock import automine_disabled as _automine_disabled  # noqa: E402 (#190)
from bench_lock import held_wings as _held_wings  # noqa: E402 (ruling (a) on da26f153)
from bench_lock import unreadable_holds as _unreadable_holds  # noqa: E402 (Flow a930b6e9)
from bench_lock import ANY_WING as _ANY_WING  # noqa: E402 (row b67aa239)
from bench_lock import WING_HELD as _WING_HELD  # noqa: E402
from bench_lock import WingHeld  # noqa: E402
from bench_lock import refuse_if_held as _refuse_if_held  # noqa: E402
from bench_lock import wing_spellings as _wing_spellings  # noqa: E402


# Postgres helpers (#93/#96/#108) — extracted to postgres.py per #101 (fourth slice).
# main.py re-exports the `_`-prefixed names so existing call sites keep working.
# Tests must patch `postgres.postgres_dsn` (not `main._postgres_dsn`) because
# intra-module callers in postgres.py bypass main's namespace.
from postgres import _DaemonToolError, _RPC_INVALID_PARAMS, _RPC_BACKEND_DOWN, _RPC_INTERNAL  # noqa: E402,F401
from postgres import postgres_dsn as _postgres_dsn  # noqa: E402
from postgres import require_postgres as _require_postgres  # noqa: E402,F401
from postgres import connect_postgres as _connect_postgres  # noqa: E402,F401


# #101 thirteenth slice: _fast_status_payload moved to fast_intercept.py.
# Re-exported under the old name so existing call sites (/status/fast
# route, fast_intercept.fast_mcp_status_payload's lazy lookup) and tests
# (test_db_error_integration's direct call + test_mcp_fast_intercept's
# patch.object) keep working unchanged.
from fast_intercept import fast_status_payload as _fast_status_payload  # noqa: E402,F401


# ── Cypher source rewrites (#209) ────────────────────────────────────────────
# AGE cannot resolve a projection's own alias from its ORDER BY; the daemon
# rewrites those references into the defining expression before AGE sees the
# query. Pure text transform, so it lives outside main.py per #101.
from cypher_rewrite import (  # noqa: E402
    rewrite_order_by_aliases as _rewrite_order_by_aliases,
)


# ── Daemon-native MCP tools (#93) ─────────────────────────────────────────────
# Six tools the CLI needs when daemon-strict mode is on. The mempalace CLI's
# `cmd_rooms` / `cmd_wakeup` / `cmd_mined` open a local ChromaDB client today
# and break against the retired local palace; routing them through the daemon
# closes that gap. Companion to mempalace#285. _DaemonToolError + _RPC_*
# constants live in postgres.py — see re-exports above.


# DB-error observability (#97) — extracted to db_errors.py per #101 refactor.
# main.py re-exports the `_`-prefixed names so existing call sites + tests
# that patch `main._record_db_error` / mutate `main._DB_ERROR_LOG` keep
# working unchanged. The deque + lock are module-level objects shared by
# reference across both namespaces; mutations through either reach the
# same underlying state.
from db_errors import DB_ERROR_LOG as _DB_ERROR_LOG  # noqa: E402
from db_errors import DB_ERROR_LOG_LOCK as _DB_ERROR_LOG_LOCK  # noqa: E402
from db_errors import classify_db_error as _classify_db_error  # noqa: E402
from db_errors import record_db_error as _record_db_error  # noqa: E402
from db_errors import db_errors_summary as _db_errors_summary  # noqa: E402


# --- #101 fifth slice ----------------------------------------------------
# The daemon-native MCP tools live in `daemon_tools.py` now. We re-export
# them under the original `_`-prefixed names so the /mcp dispatcher and
# every test that calls `main._fast_mcp_*` keeps working unchanged.
from daemon_tools import (  # noqa: E402
    DAEMON_NATIVE_TOOLS as _DAEMON_NATIVE_TOOLS,
    fast_mcp_mined as _fast_mcp_mined,
    fast_mcp_rooms_add as _fast_mcp_rooms_add,
    fast_mcp_rooms_list as _fast_mcp_rooms_list,
    fast_mcp_rooms_remove as _fast_mcp_rooms_remove,
    fast_mcp_rooms_rename as _fast_mcp_rooms_rename,
    fast_mcp_wakeup as _fast_mcp_wakeup,
    invalidate_rooms_cache as _invalidate_rooms_cache,
    normalize_room_name as _normalize_room_name,
)


def _needle_status() -> dict:
    """The redact needles as this daemon's writes see them: each configured label with the age of its
    kept value (None: none kept), whether the refresher runs, and whether the patterns a write uses
    load now. Never a value. With the refresher alive, loading fetches nothing from the vault."""
    try:
        from mempalace import redact
    except Exception as exc:  # noqa: BLE001 -- reported, never raised
        return {"ok": False, "error": f"mempalace.redact unavailable ({type(exc).__name__})", "needles": [], "refresher": False}
    alive = getattr(redact, "_refresher_alive", None)
    out: dict = {"refresher": bool(alive()) if callable(alive) else False, "needles": []}
    try:
        out["needles"] = [
            {"label": lbl, "age_s": None if age is None else round(age, 1)} for lbl, age in redact.vault_status()
        ]
        redact.patterns()
    except Exception as exc:  # noqa: BLE001 -- answered with a code only
        # Lead ruling (#361 round 1): the response carries an allowlisted code and a configured label,
        # never exception text; the text goes to this daemon's log, through the redactor.
        text = str(exc) if isinstance(exc, redact.SecretPatternsUnavailable) else type(exc).__name__
        try:
            logged = redact.redact(text)
        except Exception:  # noqa: BLE001 -- a redactor that cannot load logs nothing of the text
            logged = "(text withheld: the redactor is unavailable)"
        _log.warning("redact needles: patterns do not load: %s", logged)
        configured = {n["label"] for n in out["needles"]}
        m = re.search(r"vault item ([a-z0-9-]+)", text)
        return {
            **out,
            "ok": False,
            "error": _needle_reason(text) if isinstance(exc, redact.SecretPatternsUnavailable) else "unavailable",
            "label": m.group(1) if m and m.group(1) in configured else None,
        }
    return {**out, "ok": True, "error": None, "label": None}


# The only words /redact/needles answers with when the needles do not load (mirrors the check's reason()).
NEEDLE_REASONS = (
    ("vault-locked-or-empty", "empty"),
    ("vault-unreachable", "unreachable"),
    ("vault-error", "answered rc"),
    ("value-too-short", "too short"),
    ("too-many-items", "more than"),
    ("config-invalid", "secret_vault_items"),
    ("config-unreadable", "config"),
    ("max-keep-passed", "limit"),
)


def _needle_reason(text: str) -> str:
    t = text.lower()
    return next((code for code, needle in NEEDLE_REASONS if needle in t), "unavailable")


@app.get("/redact/needles")
async def redact_needles(x_api_key: str | None = Header(default=None)):
    """Whether the palace can write now as far as the redact needles go (row c81d2860): the needles
    check reads this instead of loading the patterns in its own process, which fetched every needle
    from the vault on every run (5 CLI calls every 10 min, the vault's top consumer on 2026-11-28)."""
    _check_auth(x_api_key)
    return await asyncio.to_thread(_needle_status)


@app.get("/mine/status")
async def mine_status(x_api_key: str | None = Header(default=None)):
    """Ingest queue status — so hooks and agents never have to guess (#233).

    Reports the background mine queue (live + in-processing entries), the
    currently running mine subprocesses, whether the drainer task is alive,
    and whether a repair is holding mines back. Cheap: two line counts and
    a few attribute reads; no palace access.
    """
    _check_auth(x_api_key)
    path = _pending_mines_path()
    proc_path = path + ".processing"

    def _count(p: str) -> int:
        try:
            with open(p, encoding="utf-8") as f:
                return sum(1 for ln in f if ln.strip())
        except OSError:
            return 0

    def _peek(p: str, limit: int = 5) -> list:
        out = []
        try:
            with open(p, encoding="utf-8") as f:
                for ln in f:
                    if not ln.strip():
                        continue
                    try:
                        payload = json.loads(ln).get("payload", {})
                    except (ValueError, AttributeError, RecursionError):
                        continue
                    out.append({k: payload.get(k) for k in ("dir", "wing", "mode")})
                    if len(out) >= limit:
                        break
        except OSError:
            pass
        return out

    live = _count(path)
    processing = _count(proc_path)
    by_prio, oldest, read_errors = await asyncio.to_thread(_queue_by_priority, (path, proc_path))
    active = getattr(app.state, "active_mines", None)
    task = _mine_drain_task
    try:
        unreadable_holds = await asyncio.to_thread(_unreadable_holds)
    except Exception as exc:  # noqa: BLE001
        _log.warning("/mine/status: hold scan failed (%s)", type(exc).__name__)
        unreadable_holds = None
    return {
        "queued": live,
        "processing": processing,
        "active_mines": len(active) if active is not None else 0,
        "drainer_running": bool(task is not None and not task.done()),
        # #293: so the next auditor can see the rolling claim working without
        # reading code. The measured symptom was "priority is applied but a
        # priority-1 entry still waits a full pass"; these two say whether a
        # boundary has run recently and whether it absorbed anything.
        # `processing` counts everything the pass still HOLDS — the remainder
        # plus every deferral it will write back at pass end — so it exceeds
        # the batch cap mid-pass by design, not by defect.
        "last_boundary_merge_at": _DRAIN_BOUNDARY_STATE.get("last_boundary_merge_at"),
        "arrivals_absorbed_this_pass": _DRAIN_BOUNDARY_STATE.get("arrivals_absorbed_this_pass", 0),
        "arrivals_absorbed_last_pass": _DRAIN_BOUNDARY_STATE.get("arrivals_absorbed_last_pass", 0),
        # #548: the live drain mine, with elapsed and CPU seconds, so an idle
        # mine is visible without reading /proc. None when nothing is running.
        "active_mine": dict(_ACTIVE_MINE_STATE) or None,
        "last_mine": dict(_LAST_MINE_STATE) or None,
        "repair_in_progress": bool(_repair_state.get("in_progress")),
        # Flow b459078a: the last re-mine tail pass (counts and skip reasons; no paths).
        "remine": dict(_REMINE_STATUS) or {"enabled": False},
        "next": _peek(path) + _peek(proc_path),
        # #344 r1: the probe drains first (priority -1, Flow 31d7d1dc), so its timing no longer shows the
        # transcript backlog; these do (entries per drain priority, and the oldest waiting entry's age per
        # priority, seconds).
        "queued_by_priority": by_prio,
        "oldest_waiting_s": oldest,
        # #344 r4: queue files that exist but could not be read; > 0 means the two maps above are partial.
        "queue_read_errors": read_errors,
        # Flow 9f55e3a0: passes in a row that found .processing after recovery (no claim while it climbs; the batch
        # is set aside at `threshold`), and the last batch set aside as .processing.orphan-<ts>.
        "processing_wedge": {**_MINE_PROCESSING_WEDGE, "threshold": _ORPHAN_PROCESSING_PASSES},
        # Flow a930b6e9: the paths of the holds the daemon cannot read (never their contents); while one stands
        # every wing write is refused. /health gives the count. None: the scan failed, see the log.
        "unreadable_holds": unreadable_holds,
    }


def _queue_by_priority(paths) -> tuple[dict, dict, int]:
    """({priority: entries}, {priority: oldest wait in s}, read errors) over the live queue and the
    in-processing file. An absent file is an empty queue; any other OSError is a read error (#344 r4),
    so an unreadable queue is never reported as an empty one."""
    counts: dict = {}
    oldest: dict = {}
    errors = 0
    now = datetime.now()
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                for ln in f:
                    if not ln.strip():
                        continue
                    try:
                        entry = json.loads(ln)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(entry, dict):
                        continue
                    prio = str(_drain_entry_priority(entry))
                    counts[prio] = counts.get(prio, 0) + 1
                    try:
                        waited = (now - datetime.fromisoformat(str(entry.get("enqueued_at")))).total_seconds()
                    except (TypeError, ValueError):
                        continue
                    oldest[prio] = max(oldest.get(prio, 0), int(waited))
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
    return counts, oldest, errors


@app.get("/status/fast")
async def status_fast(x_api_key: str | None = Header(default=None)):
    """Fast palace status via direct SQL — no MCP, no AGE, no locks."""
    _check_auth(x_api_key)
    if not _postgres_dsn():
        raise HTTPException(status_code=503, detail="postgres backend not configured")
    loop = asyncio.get_running_loop()
    try:
        payload, age = await loop.run_in_executor(_FAST_EXECUTOR, _STATUS_SNAPSHOT.get)
    except Exception as e:
        raise HTTPException(status_code=500, detail=_class_only_errors.client_detail(e, "GET", "/status/fast"))
    if isinstance(payload, dict):
        # Past max_age_s the cache answers with its last good snapshot when a recount fails
        # (a slow query never makes this endpoint 500); the age and this flag say so.
        payload = {**payload, "snapshot_age_s": round(age, 1),
                   "snapshot_stale": age >= _STATUS_SNAPSHOT.max_age_s}
        payload["auth_rejections"] = _instruments.auth_rejection_summary()
        payload["fast_path_timeouts"] = _instruments.fast_failure_summary()
    return payload


@app.get("/status/source")
async def status_source(
    path: str,
    any_path: bool = False,
    exclude: str | None = None,
    x_api_key: str | None = Header(default=None),
):
    """What the palace holds from one transcript, against the file itself.

    For the SessionStart line: a session's own transcript whose newest drawer
    lags the file by hours, or that is over the miner's size cap, is not
    reaching the palace whatever the mines report (instruments.source_status).

    ``?any_path=true`` adds ``session_paths``: ``{source path: drawers}`` for every path with this file name
    that holds any (instruments.session_paths; mine_share asks). A 503 when that lookup failed, or while another
    request makes it: it never waits. ``exclude`` (a client path) leaves that path out of ``session_paths``, as sent
    and as ``POST /mine`` stores it after ``PALACE_DAEMON_PATH_MAP``: mine_share asks for a share copy's session
    without the copy itself, whose own partial drawers are not held elsewhere.
    """
    _check_auth(x_api_key)
    if _instruments.resolve_source_path(path) is None:
        raise HTTPException(
            status_code=422,
            detail="path must be an absolute .jsonl path under ~/.claude/projects",
        )
    if not _postgres_dsn():
        raise HTTPException(status_code=503, detail="postgres backend not configured")
    import psycopg2

    def _connect():
        return psycopg2.connect(_postgres_dsn(), connect_timeout=3)

    def _read() -> dict:
        out = _instruments.source_status(path, _connect)
        if any_path:
            held = _instruments.session_paths(path, _connect)
            if exclude:
                for own in {exclude, _translate_client_path(exclude)}:
                    held.pop(own, None)
            out["session_paths"] = held
        return out

    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(_SOURCE_EXECUTOR, _read)
    except _instruments.SessionLookupUnavailable as e:
        _log.warning("/status/source: the walk over the source paths failed: %s", e)
        raise HTTPException(status_code=503, detail="the lookup of a session's other paths failed")
    except Exception as e:
        raise HTTPException(status_code=500, detail=_class_only_errors.client_detail(e, "GET", "/status/source"))


# ── /mcp fast-intercept payloads (issue #49) ──────────────────────────────────
# The two payload wrappers live in `fast_intercept.py` now (#101 sixth slice).
# They reach back here for `_fast_status_payload` / `_read_kg_postgres_stats`
# via lazy `import main`, which preserves `patch.object(main, ...)` in the
# unit tests (test_mcp_fast_intercept.py) without test edits.
from fast_intercept import (  # noqa: E402
    fast_list_payload as _fast_list_payload,
    fast_mcp_get_taxonomy_payload as _fast_mcp_get_taxonomy_payload,
    fast_mcp_kg_stats_cached as _fast_mcp_kg_stats_cached,
    fast_mcp_kg_stats_payload as _fast_mcp_kg_stats_payload,
    fast_mcp_list_wings_payload as _fast_mcp_list_wings_payload,
    fast_mcp_status_payload as _fast_mcp_status_payload,
)


@app.get("/search/fast")
async def search_fast(
    q: str,
    limit: int = 5,
    # palace-daemon#179: wing canonicalization via dependency. No room
    # filter on this endpoint (BM25 only filters on wing).
    wing: str | None = Depends(_rooms.wing_filter_dep),
    # judged classes: include drawers flagged chatter/stale (left out by default).
    all_classes: bool = False,
    x_api_key: str | None = Header(default=None),
    response: Response = None,  # FastAPI passes it; carries the sanitizer headers
):
    """Fast BM25 text search via direct SQL — no vector, no AGE locks.

    Drawers flagged ``judged_class`` chatter/stale are left out in the SQL itself unless
    ``all_classes=true``; the response is a bare list, so it carries no ``judged_excluded``
    count (use /search or /search/keyword for the count).

    The sanitized query is searched. When sanitizing changed it, the headers say so
    (``X-Palace-Query-Sanitized``, ``X-Palace-Sanitizer``); the body stays the bare list."""
    _check_auth(x_api_key)
    clean, report = await search_sanitize.sanitize_off_loop(q)
    # wing already canonicalized by dependency (palace-daemon#179).
    hits = await bm25_fast(clean, limit, wing, all_classes)
    if report is not None and response is not None:  # an in-process caller passes no response
        response.headers.update(search_sanitize.report_headers(report))
    return hits


async def bm25_fast(
    q: str, limit: int, wing: str | None, all_classes: bool = False, room: str | None = None,
) -> list:
    """The BM25 query behind /search/fast; ``room`` is for internal callers
    (the /search/hybrid budget fallback, #284), so a room-scoped request is
    filtered in SQL, before the limit. Raises HTTPException (503, 500)."""
    dsn = os.environ.get("MEMPALACE_POSTGRES_DSN") or getattr(
        _mp._config, "postgres_dsn", None
    )
    if not dsn:
        raise HTTPException(status_code=503, detail="postgres backend not configured")

    loop = asyncio.get_running_loop()
    def _query():
        import psycopg2
        # #110: record OperationalError on connect for /health.db_errors visibility
        try:
            conn = psycopg2.connect(dsn, connect_timeout=3)
        except psycopg2.OperationalError as e:
            _record_db_error(e, secrets=_class_only_errors.dsn_secrets(lambda: dsn))
            raise
        with conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '5s'")
                sql = """
                    SELECT id, wing, room, metadata,
                           ts_rank_cd(doc_tsv, plainto_tsquery('english', %s)) AS rank,
                           left(document, 500) AS snippet
                    FROM mempalace_drawers
                    WHERE doc_tsv @@ plainto_tsquery('english', %s)
                """
                params = [q, q]
                if wing:
                    sql += " AND wing = %s"
                    params.append(wing)
                if room:
                    sql += " AND room = %s"
                    params.append(room)
                if not all_classes:
                    # judged classes: rows flagged chatter/stale stay out; NULL (unflagged) passes.
                    sql += " AND COALESCE(metadata->>'judged_class', '') NOT IN ('chatter', 'stale')"
                sql += " ORDER BY rank DESC LIMIT %s"
                params.append(limit)
                cur.execute(sql, params)
                results = []
                for row in cur.fetchall():
                    drawer_id, w, r, meta_raw, rank, snippet = row
                    meta = json.loads(meta_raw) if isinstance(meta_raw, str) else (meta_raw or {})
                    results.append({
                        "id": drawer_id,
                        "wing": w,
                        "room": r,
                        "rank": rank,
                        "snippet": snippet,
                        "source_file": meta.get("source_file"),
                        "tags": meta.get("tags"),
                        # palace-daemon#252 / mempalace#451: provenance a caller
                        # needs to tell a fresh curated doc from a stale copy.
                        # `filed_at` is the miner's key; the mempalace searcher
                        # renames it `created_at` on its hits and falls back to
                        # the older `added_at`, so do exactly the same here.
                        "created_at": meta.get("filed_at") or meta.get("added_at"),
                        "source_mtime": meta.get("source_mtime"),
                        "chunk_index": meta.get("chunk_index"),
                    })
                return results

    try:
        return await loop.run_in_executor(_FAST_EXECUTOR, _query)
    except Exception as e:
        detail = _class_only_errors.client_detail(e, "GET", "/search/fast")
        if _statement_cancelled(e):
            raise HTTPException(
                status_code=503,
                detail=f"{detail}: the BM25 statement was cancelled (its time cap, or an operator); try again",
                headers={"Retry-After": str(BM25_FAST_RETRY_AFTER_S)},
            )
        raise HTTPException(status_code=500, detail=detail)


# A statement postgres cancels (QueryCanceled, SQLSTATE 57014: the statement_timeout above, or pg_cancel_backend) is
# "busy, try again", not broken. Right after a restart the first /search/fast ran past its 5 s cap while startup work
# (the pending-mines drain, the room graph's first build) shared the database, and answered 500 although nothing had
# failed; the next search answered 200. It is a 503 with Retry-After now. The cap stays: it keeps a stalled lookup
# from holding the route's threads. No retry here. Callers are unchanged: the mempalace CLI reports any 5xx from
# this route as an error and exits 2 (no retry, no fallback), and the auto-query hook fails open at its own 2 s
# deadline, before the 5 s cap, so it never sees this 503.
BM25_FAST_RETRY_AFTER_S = 5


def _statement_cancelled(exc: BaseException) -> bool:
    try:
        import psycopg2.errors
    except ImportError:  # pragma: no cover - the query itself needs psycopg2
        return False
    return isinstance(exc, psycopg2.errors.QueryCanceled)


# ── The companion's health probe (Flow a9c8ec64) ─────────────────────
#
# The companion checks search with GET /search?q=_health_probe&limit=1 every 1-5 min. That request took the whole
# search path: _read_sem (PALACE_MAX_READ_CONCURRENCY slots shared with every read), the tool executor, the embedder,
# pgvector, BM25 and the graph, then the reranker, all under the 60 s tool timeout. Under load it passed the companion's
# 10 s budget and the companion served 503 for 70 s. The exact probe request is answered here instead: one indexed
# keyword lookup on doc_tsv under statement_timeout, on its own two threads, never queued behind _read_sem and never
# embedded. It stays honest: a database that cannot connect, a table that is gone, a statement cancelled at its cap or
# a lookup that outlives PALACE_HEALTH_PROBE_TIMEOUT_S is a 503, never a 200. What it does not prove: that the
# embedder or the graph answer (a real search does both).
#
# The worker ends at the same deadline as the request (pd#480 CodeRabbit 5066515339): the lookup runs on an async
# psycopg2 connection that this thread polls with that deadline, and closes it when the deadline passes. A blocking
# lookup outlived asyncio.wait_for, so two stalled backends held both threads and every later probe timed out in the
# queue without reaching the database. Not bounded by the deadline: resolving a host NAME in the DSN (libpq does that
# synchronously before the first poll).
HEALTH_PROBE_QUERY = "_health_probe"


def _health_probe_timeout_s(raw) -> float:
    """PALACE_HEALTH_PROBE_TIMEOUT_S: a positive finite number of seconds; anything else is 5 (0, a negative number,
    nan, inf or text would make every probe a 503 or take its cap away)."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 5.0
    return value if math.isfinite(value) and value > 0 else 5.0


PALACE_HEALTH_PROBE_TIMEOUT_S = _health_probe_timeout_s(os.getenv("PALACE_HEALTH_PROBE_TIMEOUT_S", "5"))
_HEALTH_PROBE_STATEMENT_TIMEOUT = "3s"
_HEALTH_PROBE_CONNECT_TIMEOUT_S = 3
# Its own name: _PROBE_EXECUTOR is the memcg probe's one-thread pool (pd#480 CodeRabbit 5066515336).
_SEARCH_PROBE_EXECUTOR = _futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="palace-search-probe")


class _HealthProbeDeadline(Exception):
    """The probe's worker gave up at its deadline and closed its connection."""


def is_health_probe(q, limit, kind, wing, room, all_classes) -> bool:
    """The companion's exact probe request and nothing else: a near-miss (case, spaces, another limit or any filter)
    takes the normal search path, so the bounded path never answers a request a user could mean as a search."""
    return (
        q == HEALTH_PROBE_QUERY and limit == 1 and kind == "content" and not wing and not room and not all_classes
        and getattr(_mp._config, "backend", None) == "postgres"
    )


def _health_probe_lookup(dsn: str, deadline: float) -> bool:
    """The probe's one keyword lookup, on a search-probe thread, given up at ``deadline`` (time.monotonic()).

    The deadline is the request's, fixed before submit (pd#480 Oracle r1): a job queued behind busy workers is
    cancelled when wait_for gives up, but one a worker takes just before that cancel lands used to start a full cap
    of its own after its request had been answered 503. Past its deadline it now never connects."""
    import select

    import psycopg2
    import psycopg2.extensions as _ext

    if _time.monotonic() >= deadline:
        raise _HealthProbeDeadline()

    def _settle(conn) -> None:
        # The async connection's poll loop, every wait bounded by the deadline (poll(2), so no fd-number limit).
        while True:
            state = conn.poll()
            if state == _ext.POLL_OK:
                return
            left = deadline - _time.monotonic()
            if left <= 0:
                raise _HealthProbeDeadline()
            waiter = select.poll()
            waiter.register(conn.fileno(), select.POLLIN if state == _ext.POLL_READ else select.POLLOUT)
            waiter.poll(max(1, int(left * 1000)))

    conn = None
    try:
        conn = psycopg2.connect(dsn, connect_timeout=_HEALTH_PROBE_CONNECT_TIMEOUT_S, async_=1)
        _settle(conn)
    except psycopg2.OperationalError as e:
        _record_db_error(e, secrets=_class_only_errors.dsn_secrets(lambda: dsn))
        if conn is not None:
            conn.close()
        raise
    except BaseException:
        if conn is not None:
            conn.close()
        raise
    try:
        cur = conn.cursor()
        # A session setting on a connection closed below (an async connection has no transaction for SET LOCAL).
        cur.execute(f"SET statement_timeout = '{_HEALTH_PROBE_STATEMENT_TIMEOUT}'")
        _settle(conn)
        cur.execute(
            "SELECT id FROM mempalace_drawers WHERE doc_tsv @@ plainto_tsquery('english', %s) LIMIT 1",
            [HEALTH_PROBE_QUERY],
        )
        _settle(conn)
        return cur.fetchone() is not None
    finally:
        conn.close()


async def search_health_probe() -> dict:
    """Answer the probe from one capped keyword lookup; 503 when the database cannot answer it in time."""
    dsn = os.environ.get("MEMPALACE_POSTGRES_DSN") or getattr(_mp._config, "postgres_dsn", None)
    if not dsn:
        raise HTTPException(status_code=503, detail="search probe: postgres backend not configured")

    cap = PALACE_HEALTH_PROBE_TIMEOUT_S
    loop = asyncio.get_running_loop()
    t0 = _time.monotonic()
    deadline = t0 + cap
    try:
        matched = await asyncio.wait_for(
            loop.run_in_executor(_SEARCH_PROBE_EXECUTOR, _health_probe_lookup, dsn, deadline), cap
        )
    except (asyncio.TimeoutError, _HealthProbeDeadline):
        _log.warning("search probe: no answer in %.1fs", cap)
        raise HTTPException(status_code=503, detail=f"search probe: no answer in {cap:g}s")
    except Exception as e:
        _log.warning("search probe failed: %s", type(e).__name__)
        # CodeRabbit 5067999971: client_detail records nothing, so a failure after connect (a statement cancelled at
        # its cap, a lost connection, a missing table) is recorded here for /health db_errors; a connect failure,
        # already recorded where it was caught, is not counted twice.
        _class_only_errors.record_driver_error(e, lambda: dsn)
        raise HTTPException(status_code=503, detail=_class_only_errors.client_detail(e, "GET", "/search"))
    ms = round((_time.monotonic() - t0) * 1000, 1)
    return {
        "query": HEALTH_PROBE_QUERY,
        "results": [],
        "health_probe": {"ok": True, "path": "bounded", "matched": bool(matched), "ms": ms},
    }


# ── Postgres-native helper endpoints ────────────────────────────────
#
# These two endpoints expose Postgres-backend value-adds that don't have
# an obvious shape under chromadb. Both return 503 when the daemon is
# running against the chromadb backend; both require auth.


@app.post("/cypher")
async def cypher_query(request: Request, x_api_key: str | None = Header(default=None)):
    """Run a Cypher query against the AGE knowledge-graph and return rows.

    Body::

        {
          "cypher": "MATCH (s:Entity)-[r:RELATION]->(o) RETURN s.name, r.relation_type, o.name",
          "graph": "mempalace_kg"         // optional, defaults to mempalace_kg
        }

    Spares clients from learning AGE's ``SELECT * FROM cypher('g', $$...$$) AS (col agtype, ...)``
    SQL wrapper. The daemon parses RETURN aliases out of the Cypher
    source (just like ``KnowledgeGraphAGE._run_cypher`` does) so callers
    don't have to declare column types.

    Enforced read-only: the underlying psycopg2 transaction is marked
    ``READ ONLY`` before the Cypher executes, so AGE write verbs
    (``CREATE``, ``MERGE``, ``SET``, ``DELETE``, ``DETACH DELETE``,
    ``REMOVE``) fail at the PostgreSQL layer with SQLSTATE 25006 and the
    endpoint returns 403. Callers that need to mutate the graph must go
    through the ``mempalace_kg_*`` MCP tools. Returns 503 when the daemon
    isn't on postgres backend.
    """
    _check_auth(x_api_key)
    _refuse_preview(_dry_run_given(request))
    if _mp._config.backend != "postgres":
        raise HTTPException(
            status_code=503,
            detail="/cypher requires MEMPALACE_BACKEND=postgres; daemon is on chroma.",
        )

    body = await request.json()
    cypher = body.get("cypher")
    if not isinstance(cypher, str) or not cypher.strip():
        raise HTTPException(status_code=400, detail="'cypher' body field is required")
    graph = body.get("graph", "mempalace_kg")
    if not isinstance(graph, str) or not graph.strip():
        raise HTTPException(status_code=400, detail="'graph' must be a non-empty string")

    def _run():
        import psycopg2
        import psycopg2.errors
        # mempalace.knowledge_graph_age uses psycopg (v3) for the actual
        # Cypher execution, so SyntaxError / OutOfMemory / etc. surface
        # from psycopg.errors — NOT psycopg2.errors. We need both.
        try:
            import psycopg
            import psycopg.errors as _pg_errors
        except ImportError:
            psycopg = None
            _pg_errors = None

        from mempalace.knowledge_graph_age import KnowledgeGraphAGE

        # Reuse mempalace's AGE helper for RETURN-alias parsing + agtype unwrap.
        # Constructing a fresh KnowledgeGraphAGE bootstraps the graph if absent,
        # which is harmless for a query (the MERGE on absent graphs creates it).
        dsn = _mp._config.postgres_dsn
        if not dsn:
            return None, "MEMPALACE_POSTGRES_DSN not configured"
        # KnowledgeGraphAGE uses psycopg v3 internally, so connect-time
        # failures surface as psycopg.Error not psycopg2.Error. Catch both
        # so the constructor failure doesn't escape as a generic 500.
        _construct_excs = (psycopg2.Error,)
        if psycopg is not None:
            _construct_excs = _construct_excs + (psycopg.Error,)
        try:
            kg = KnowledgeGraphAGE(dsn=dsn)
        except _construct_excs as e:
            # A connect error can quote the DSN: the class only.
            return None, ("postgres-error", f"postgres connect failed ({_class_only_errors.class_name(e)})")
        try:
            # Enforce read-only at the transaction layer. AGE writes go
            # through ``SELECT * FROM cypher(...)`` so the daemon can't
            # tell from the SQL surface whether the embedded Cypher
            # mutates — the read-only transaction is what makes the
            # guarantee real. ``SET TRANSACTION READ ONLY`` must run
            # before any other statement in the current transaction;
            # KnowledgeGraphAGE.__init__ commits its bootstrap transaction,
            # leaving a clean state. Rollback any stale transaction as a
            # safety belt before starting the read-only one.
            kg._conn.rollback()
            with kg._conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
            # Build per-error tuples that include both psycopg2 (legacy)
            # and psycopg (v3) exception classes — mempalace.knowledge_
            # graph_age uses psycopg v3 internally so SyntaxError /
            # OutOfMemory / etc. surface as psycopg.errors.*, not
            # psycopg2.errors.*.
            _read_only_excs = (psycopg2.errors.ReadOnlySqlTransaction,)
            _oom_excs = (psycopg2.errors.OutOfMemory,)
            _timeout_excs = (psycopg2.errors.QueryCanceled,)
            _bad_query_excs = (
                psycopg2.errors.SyntaxError,
                psycopg2.errors.UndefinedColumn,
                psycopg2.errors.UndefinedTable,
                psycopg2.errors.UndefinedFunction,
            )
            _generic_excs = (psycopg2.Error,)
            if _pg_errors is not None:
                _read_only_excs = _read_only_excs + (_pg_errors.ReadOnlySqlTransaction,)
                _oom_excs = _oom_excs + (_pg_errors.OutOfMemory,)
                _timeout_excs = _timeout_excs + (_pg_errors.QueryCanceled,)
                _bad_query_excs = _bad_query_excs + (
                    _pg_errors.SyntaxError,
                    _pg_errors.UndefinedColumn,
                    _pg_errors.UndefinedTable,
                    _pg_errors.UndefinedFunction,
                )
                _generic_excs = _generic_excs + (psycopg.Error,)

            # AGE resolves ORDER BY identifiers against the range table of
            # the clauses BEFORE the projection, so an alias the projection
            # itself introduces ("... count(*) AS n ORDER BY n") has no rte
            # and AGE errors with "could not find rte for n" (#209). Rewrite
            # such references back into the defining expression, which AGE
            # accepts. Unparseable input is returned untouched.
            cypher_for_age = _rewrite_order_by_aliases(cypher)
            try:
                rows = kg._run_cypher(cypher_for_age, params={}, fetch=True)
            except _read_only_excs as e:
                kg._conn.rollback()
                return None, ("read-only", _class_only_errors.server_message(e, lambda: dsn))
            except _oom_excs as e:
                # Postgres shared memory exhausted — typically from an
                # unbounded MATCH that materializes too much agtype before
                # LIMIT applies (see #160 for the structural fix path).
                # Roll back so the connection stays healthy if the caller
                # retries with a tighter query.
                try:
                    kg._conn.rollback()
                except Exception:
                    pass
                return None, ("shared-memory-exhausted", _class_only_errors.server_message(e, lambda: dsn))
            except _timeout_excs as e:
                # statement_timeout hit — Cypher took longer than allowed.
                try:
                    kg._conn.rollback()
                except Exception:
                    pass
                return None, ("timeout", _class_only_errors.server_message(e, lambda: dsn))
            except _bad_query_excs as e:
                # Caller-supplied Cypher has a syntax / schema mismatch.
                # 400 is more honest than 500 for these.
                try:
                    kg._conn.rollback()
                except Exception:
                    pass
                return None, ("bad-query", _class_only_errors.server_message(e, lambda: dsn))
            except _generic_excs as e:
                # Any other postgres-side failure (connection dropped,
                # transaction aborted from an earlier error, etc.).
                try:
                    kg._conn.rollback()
                except Exception:
                    pass
                return None, ("postgres-error", _class_only_errors.class_name(e))
            aliases = kg._extract_return_aliases(cypher_for_age)
            unwrap = kg._unwrap_agtype
            shaped = []
            for row in rows:
                if aliases:
                    shaped.append({alias: unwrap(val) for alias, val in zip(aliases, row)})
                else:
                    shaped.append([unwrap(val) for val in row])
            return shaped, None
        finally:
            kg.close()

    loop = asyncio.get_running_loop()
    rows, err = await loop.run_in_executor(None, _run)
    if err is not None:
        if isinstance(err, tuple) and err:
            kind, msg = err[0], err[1]
            if kind == "read-only":
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "/cypher is read-only; write verbs (CREATE/MERGE/SET/DELETE/"
                        "DETACH DELETE/REMOVE) are rejected. Use mempalace_kg_* MCP "
                        f"tools for graph mutations. PostgreSQL: {msg}"
                    ),
                )
            if kind == "bad-query":
                # Caller's Cypher is malformed — 400 with the postgres
                # error so they can fix the query.
                raise HTTPException(
                    status_code=400,
                    detail={"error": "bad-query", "postgres": msg},
                )
            if kind == "timeout":
                # 504 (gateway timeout) is the standard HTTP code for
                # operations that exceeded a backend deadline.
                raise HTTPException(
                    status_code=504,
                    detail={"error": "timeout", "postgres": msg,
                            "hint": "Tighten the query (add LIMIT, narrow the MATCH) and retry."},
                )
            if kind == "shared-memory-exhausted":
                # 507 (insufficient storage) is the closest standard HTTP
                # code for a postgres-side resource limit.
                raise HTTPException(
                    status_code=507,
                    detail={"error": "shared-memory-exhausted", "postgres": msg,
                            "hint": "Bound the MATCH with a CTE LIMIT before joining "
                                    "to Entity/Drawer for property lookup. See #160."},
                )
            if kind == "postgres-error":
                raise HTTPException(
                    status_code=502,
                    detail={"error": "postgres-error", "postgres": msg},
                )
        raise HTTPException(status_code=500, detail=err)
    return {"graph": graph, "rows": rows, "count": len(rows)}


@app.post("/embed")
async def embed_text(request: Request, x_api_key: str | None = Header(default=None)):
    """Embed a list of texts via the daemon's configured embedding function.

    Body::

        {"texts": ["hello world", "foo bar"]}

    Returns::

        {"embeddings": [[0.1, ...], [0.2, ...]], "dim": 384, "model": "default"}

    Designed for clients that want vectors but don't have onnxruntime +
    a 90 MB model locally (e.g. hook scripts on laptops). The daemon
    already holds the embedding function in memory for its own use; this
    just exposes it.

    Works under either backend (chroma or postgres) since the embedding
    function is backend-independent.
    """
    _check_auth(x_api_key)
    _refuse_preview(_dry_run_given(request))
    body = await request.json()
    texts = body.get("texts")
    if not isinstance(texts, list) or not texts:
        raise HTTPException(status_code=400, detail="'texts' must be a non-empty list")
    if not all(isinstance(t, str) for t in texts):
        raise HTTPException(status_code=400, detail="'texts' entries must all be strings")
    if len(texts) > 256:
        raise HTTPException(status_code=400, detail="batch limit is 256 texts per request")

    def _embed():
        from mempalace.backends.chroma import ChromaBackend

        # mempalace's embedding function is the same function chromadb and
        # PostgresBackend both use; ChromaBackend._resolve_embedding_function
        # is the canonical accessor.
        ef = ChromaBackend._resolve_embedding_function()
        if ef is None:
            return None, "no embedding function resolved (mempalace config issue)"
        try:
            vectors = ef(texts)
        except Exception as e:
            return None, f"embedding failed: {e}"
        # Normalize: ef may return numpy arrays; downstream HTTP consumers
        # are more reliable with plain Python lists.
        out = []
        for v in vectors:
            try:
                out.append([float(x) for x in v])
            except Exception:
                out.append(list(v) if v is not None else None)
        return out, None

    loop = asyncio.get_running_loop()
    embeddings, err = await loop.run_in_executor(None, _embed)
    if err is not None:
        raise HTTPException(status_code=500, detail=err)
    dim = len(embeddings[0]) if embeddings and embeddings[0] is not None else 0
    return {"embeddings": embeddings, "dim": dim, "count": len(embeddings)}


# Direct-SQL KG / wings readers (#49 / 1.8.2 split) — extracted to kg_reader.py
# per #101 refactor (seventh slice). main.py re-exports the _-prefixed names so
# existing call sites + tests that patch `main._read_kg_*` / `main._kg_path` /
# `main._chroma_path` keep working. Tests that patch the intra-module
# dispatchers (`_read_wings_rooms_direct` → `_read_wings_rooms_postgres`,
# `_read_kg_direct` → `_read_kg_postgres`, `_read_kg_stats_direct` →
# `_read_kg_postgres_stats`) must patch `kg_reader.read_*` instead — the
# dispatchers call their helpers via this module's namespace, bypassing
# main's re-exports.
from kg_reader import kg_path as _kg_path  # noqa: E402,F401
from kg_reader import chroma_path as _chroma_path  # noqa: E402,F401
from kg_reader import read_wings_rooms_postgres as _read_wings_rooms_postgres  # noqa: E402,F401
from kg_reader import read_wings_rooms_direct as _read_wings_rooms_direct  # noqa: E402,F401
from kg_reader import read_kg_postgres as _read_kg_postgres  # noqa: E402,F401
from kg_reader import read_kg_postgres_stats as _read_kg_postgres_stats  # noqa: E402,F401
from kg_reader import read_kg_stats_direct as _read_kg_stats_direct  # noqa: E402,F401
from kg_reader import read_kg_direct as _read_kg_direct  # noqa: E402,F401
from kg_reader import read_ontology_introspection as _read_ontology_introspection  # noqa: E402,F401
from kg_reader import read_structural_stats as _read_structural_stats  # noqa: E402,F401

# Cache for the heavy full-graph Cat 5/8 structural stats. The compute is a
# GB-RAM / minutes spike over ~1.9M RELATION edges, so it is NEVER run inline
# on demand: POST /graph/structural-stats triggers it once (refused while a
# bench is active), GET returns this cached payload. None until first computed.
_STRUCTURAL_STATS_CACHE: dict | None = None


@app.get("/graph")
async def graph(
    x_api_key: str | None = Header(default=None),
    palace_viz_session: str | None = Cookie(default=None),
    limit: int = Query(
        500,
        ge=1,
        le=50000,
        description=(
            "Cap on KG entity count returned (and 2× this on MENTIONS "
            "triples). Default 500 keeps /graph fast on the full 264k-"
            "entity / 5.58M-edge palace. Callers needing more should "
            "query AGE directly via POST /cypher."
        ),
    ),
):
    """Single-shot structural snapshot for SME-style consumers.

    Mirrors `/stats`'s asyncio.gather pattern but adds:
    - rooms-per-wing fan-out (parallel)
    - direct read of the KG from the active backend (sqlite under
      chroma; AGE Cypher under postgres) — no extra MCP roundtrip

    Replaces what an SME adapter would otherwise compose by serially
    calling list_wings + list_rooms × N + list_tunnels + kg_stats over
    HTTP. On the 151K-drawer canonical palace, list_wings alone takes
    ~30s; the gather here finishes in well under that.

    Under the postgres backend the KG section reads live from Apache
    AGE, returning three separate edge views (1.8.2 split):

    - ``kg_triples`` — RELATION edges, the entity→entity semantic facts
      consumers expect when they hear "triple." Currently ~1 placeholder
      row; the corpus has not been triple-extracted.
    - ``kg_mentions`` — MENTIONS edges (Drawer→Entity), the dominant
      relationship in the live graph (5.66M+). Atemporal mention links,
      not semantic facts. Pre-1.8.2 these lived in ``kg_triples`` and
      were mislabeled.
    - ``kg_stats`` reports entity, triples, and mentions counts
      separately.

    Under the chroma backend ``kg_triples`` is sourced from the legacy
    sqlite ``triples`` table (real semantic facts) and ``kg_mentions``
    is always ``[]`` (no MENTIONS concept in the chroma KG).
    """
    _check_viz_auth(x_api_key, palace_viz_session)
    entity_limit = int(limit)
    triple_limit = int(limit) * 2
    mention_limit = int(limit) * 2

    def _mcp(tool: str, args: dict, rid: int) -> dict:
        return {
            "jsonrpc": "2.0", "id": rid,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }

    # Phase 1: parallel reads.
    #
    # MCP path (cheap tools — graph_stats is computed in mempalace, not
    # walked, and kg_stats is a single sqlite count): graph_stats gives us
    # tunnels via top_tunnels (mempalace 3.3.4's mempalace_list_tunnels
    # returns [] on palaces where graph_stats reports tunnels — bug
    # tracked in docs/graph-endpoint.md Part 2). kg_stats gives the
    # entities/triples summary the SME adapter already consumes.
    #
    # Direct sqlite path (no semaphore, ~0.4s on a 151K-drawer palace):
    # wings, rooms-per-wing, KG entities + triples. These are the
    # expensive parts when fanned out via MCP (list_wings is ~30s,
    # list_rooms × N wings serializes through the 4-slot read semaphore
    # and starves under load). Reading the underlying sqlite directly
    # bypasses the fan-out entirely.
    graph_stats_task = _call(_mcp("mempalace_graph_stats", {}, 1))
    kg_stats_task    = _call(_mcp("mempalace_kg_stats",    {}, 2))

    # Gate direct-sqlite reads on _read_sem so /graph yields to
    # /repair mode=rebuild's _exclusive_palace() and respects the
    # read-concurrency budget (rather than spawning unbounded threads
    # under load — 2 threads/request × N concurrent /graph requests).
    async def _direct_under_sem(work):
        async with _read_sem:
            return await asyncio.to_thread(work)

    wings_rooms_task = _direct_under_sem(_read_wings_rooms_direct)
    kg_direct_task   = _direct_under_sem(
        lambda: _read_kg_direct(
            entity_limit=entity_limit,
            triple_limit=triple_limit,
            mention_limit=mention_limit,
        )
    )
    kg_stats_direct_task = _direct_under_sem(_read_kg_stats_direct)

    (
        graph_stats_resp,
        kg_stats_resp,
        (wings, rooms),
        (kg_entities, kg_triples, kg_mentions),
        kg_stats_age,
    ) = await asyncio.gather(
        graph_stats_task,
        kg_stats_task,
        wings_rooms_task,
        kg_direct_task,
        kg_stats_direct_task,
    )

    graph_payload = _unwrap(graph_stats_resp) or {}
    tunnels = [
        {"room": t.get("room"), "wings": t.get("wings", [])}
        for t in (graph_payload.get("top_tunnels") or [])
    ]

    return {
        "wings": wings,
        "rooms": rooms,
        "tunnels": tunnels,
        "kg_entities": kg_entities,
        "kg_triples": kg_triples,
        "kg_mentions": kg_mentions,
        "kg_stats": kg_stats_age or _unwrap(kg_stats_resp) or {},
    }


@app.get("/ontology")
async def ontology(
    x_api_key: str | None = Header(default=None),
    palace_viz_session: str | None = Cookie(default=None),
    sample_limit: int = Query(
        20000,
        ge=1,
        le=200000,
        description=(
            "Cap on MENTIONS rows sampled to compute the effective entity-kind "
            "(etype) distribution. Bounds the AGE scan so the full 5.66M-edge "
            "graph doesn't exhaust shared memory; 20K is representative."
        ),
    ),
):
    """Self-reported ontology drift — declared vs effective (SME Category 8).

    Before this endpoint, SME's Cat 8 introspection sub-test scored 0.0:
    nothing in the system could surface its own ontology drift, so SME had to
    infer the declared-vs-real gap entirely externally. This endpoint lets the
    daemon answer "what do I claim, what do I actually have, and where do they
    diverge?" honestly.

    Reads live from Apache AGE under the postgres backend:

    - ``declared`` — the documented MemPalace ontology (6 entity types, 3 edge
      types, 5 standard halls, a "hierarchical" structure claim), extracted
      from the upstream README. Constant, mirrors what SME's
      ``implied_ontology_mempalace.yaml`` extracts.
    - ``effective`` — what the live graph actually holds: AGE relationship
      labels with nonzero rows, the MENTIONS ``etype`` distribution (the only
      entity-kind vocabulary the daemon really distinguishes — the ``Entity``
      label itself is untyped), and entity/triple/mention counts.
    - ``drift`` — the reconciliation: which declared edge types map onto a
      populated AGE label, which effective entity kinds are undeclared, a
      ``drift_score`` in [0, 1], and a note explaining that hall/tunnel/
      member_of are structural projections (not AGE labels) and that the
      "hierarchical" structure claim is verified by SME Cat 8e over ``/graph``,
      not here (reported as ``"not_computed"`` rather than rubber-stamped).

    503 under the chroma backend or when AGE is unreachable — the daemon
    declines to fabricate an empty ontology.
    """
    _check_viz_auth(x_api_key, palace_viz_session)

    async def _direct_under_sem(work):
        async with _read_sem:
            return await asyncio.to_thread(work)

    report = await _direct_under_sem(
        lambda: _read_ontology_introspection(sample_limit=int(sample_limit))
    )
    if report is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "ontology introspection requires the postgres/AGE backend "
                "and a reachable KG"
            ),
        )
    return report


@app.get("/graph/structural-stats")
async def graph_structural_stats_get(
    x_api_key: str | None = Header(default=None),
    palace_viz_session: str | None = Cookie(default=None),
):
    """Return the CACHED full-graph Cat 5/8 structural stats.

    SME Cat 5 (connectivity / isolates) and Cat 8 (modularity) need the EXACT
    full RELATION graph — a ``/graph`` sample is biased and limit-dependent (the
    ``other`` fraction alone drifts 47%→58% across sample sizes), so the sampled
    topology numbers aren't the real-graph values. This serves the exact stats
    computed by ``POST /graph/structural-stats`` (WCC over all ~1.9M edges +
    Louvain modularity).

    Read-only and cheap: returns whatever is cached. ``404`` until the
    (heavy, gated) POST has populated it — the compute is never run on a plain
    GET, so this can't spike the box serving the live palace.
    """
    _check_viz_auth(x_api_key, palace_viz_session)
    if _STRUCTURAL_STATS_CACHE is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "structural stats not computed yet — POST /graph/structural-"
                "stats to populate (heavy: full-graph WCC + Louvain, gated)"
            ),
        )
    return _STRUCTURAL_STATS_CACHE


@app.post("/graph/structural-stats")
async def graph_structural_stats_compute(
    x_api_key: str | None = Header(default=None),
    with_modularity: bool = Query(
        True,
        description=(
            "Compute Cat 8 Louvain modularity (the expensive part) in addition "
            "to Cat 5 connectivity. Set false for a faster connectivity-only "
            "refresh."
        ),
    ),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """Compute + cache the full-graph Cat 5/8 stats. HEAVY + GATED.

    ``?dry_run=true`` computes nothing and keeps the cache (Flow 1ab8da94): it answers whether stats are cached and
    whether the bench lock would refuse the compute.

    ⚠️ Reads ALL ~1.9M RELATION edge endpoint pairs and runs WCC (dependency-
    free union-find) + Louvain modularity (networkx) in-process — a GB-RAM /
    seconds-to-minutes CPU spike. To avoid contending with the live palace this
    is:
      * write-auth gated (header API key, not the relaxed viz cookie),
      * REFUSED with 409 while a bench is active (``.bench-active.lock``),
      * run under the read semaphore + off the event loop,
      * cached so it's computed once, not per request.

    The one-time production run is intended off-peak. Returns the freshly
    computed (and cached) stats, or 503 under chroma / unreachable AGE.
    """
    global _STRUCTURAL_STATS_CACHE
    _check_auth(x_api_key)

    active, why = _bench_lock_active()
    if _preview_flag(dry_run):
        return {"dry_run": True, "would_compute": {
            "with_modularity": bool(with_modularity), "cached": _STRUCTURAL_STATS_CACHE is not None,
            "refused_by_bench_lock": bool(active)}}
    if active:
        raise HTTPException(
            status_code=409,
            detail=(
                f"refusing heavy structural-stats compute while a bench is "
                f"active ({why}); retry when the bench lock clears"
            ),
        )

    async def _under_sem(work):
        async with _read_sem:
            return await asyncio.to_thread(work)

    stats = await _under_sem(
        lambda: _read_structural_stats(with_modularity=bool(with_modularity))
    )
    if stats is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "structural stats require the postgres/AGE backend and a "
                "reachable KG"
            ),
        )
    _STRUCTURAL_STATS_CACHE = stats
    return stats


# ── /viz status dashboard ───────────────────────────────────────────────────

_VIZ_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "viz.html")
_VIZ_HTML_CACHE: str | None = None


@app.get("/viz", response_class=HTMLResponse)
async def viz(
    x_api_key: str | None = Header(default=None),
    palace_viz_session: str | None = Cookie(default=None),
):
    """Self-contained status dashboard at /viz.

    Returns the HTML page from static/viz.html. The page then fetches
    /graph, /repair/status, and /health client-side and renders five panels:
    KG force-graph (D3), wings bar chart, wing/room hierarchy (Mermaid),
    tunnels list, KG stats.

    Auth: the ``X-Api-Key`` header, or a viz session cookie minted by
    ``POST /viz/session``. The key is never accepted in the URL — a
    ``?key=`` query string would leak into browser history, proxy logs,
    and referer headers. ``_check_viz_auth`` is a no-op when
    PALACE_API_KEY is unset, preserving zero-config local dev.

    The HTML template is read from disk lazily on the first request and
    cached in-process thereafter (one disk read per daemon process).

    Inspired by upstream PRs #1022 (D3 KG viz), #393 (Mermaid diagrams),
    #431 (CLI stats), #256 (sync_status MCP), #601 (brief overview) — none
    cherry-picked, just patterns synthesized over the daemon's /graph.
    """
    _check_viz_auth(x_api_key, palace_viz_session)
    global _VIZ_HTML_CACHE
    if _VIZ_HTML_CACHE is None:
        try:
            with open(_VIZ_HTML_PATH, encoding="utf-8") as f:
                _VIZ_HTML_CACHE = f.read()
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail=f"viz template missing ({_class_only_errors.client_detail(e, 'GET', '/viz')})",
            )
    return HTMLResponse(content=_VIZ_HTML_CACHE)


@app.post("/viz/session")
async def viz_session(
    x_api_key: str | None = Header(default=None), dry_run_given: bool = Depends(_dry_run_given),
):
    """Exchange a valid ``X-Api-Key`` header for a short-lived HttpOnly viz
    session cookie, so /viz can be bookmarked without the key in the URL.

    401s if PALACE_API_KEY is set and the header is wrong/missing. When
    PALACE_API_KEY is unset, auth is a no-op and no cookie is set (the
    dashboard already works unauthenticated)."""
    _check_auth(x_api_key)
    _refuse_preview(dry_run_given)
    key = os.getenv("PALACE_API_KEY", "")
    resp = JSONResponse({"authenticated": bool(key),
                         "ttl": PALACE_VIZ_SESSION_TTL_SECONDS if key else 0})
    if key:
        resp.set_cookie(
            _VIZ_COOKIE_NAME,
            _mint_viz_token(),
            max_age=PALACE_VIZ_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=PALACE_VIZ_COOKIE_SECURE,
            path="/",
        )
    return resp


@app.post("/flush")
async def flush_palace(
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """Manually trigger a checkpoint/flush of memories to disk.

    The tool (mempalace_memories_filed_away) reads the last checkpoint's acknowledgement file and removes it.
    ``?dry_run=true`` reads it and keeps it (Flow 1ab8da94); the file is read only when it is a regular file, never
    through a symlink."""
    _check_auth(x_api_key)
    if _preview_flag(dry_run):
        return {"dry_run": True, "would_acknowledge": _checkpoint_ack_preview()}
    result = await _call({
        "jsonrpc": "2.0", "id": 1,
        "method": "tools/call",
        "params": {"name": "mempalace_memories_filed_away", "arguments": {}},
    })
    return _unwrap(result)


def _checkpoint_ack_preview() -> dict:
    """What mempalace_memories_filed_away would acknowledge, read without removing the file (its path is the tool's:
    ``~/.mempalace/hook_state/last_checkpoint``). Not a regular file, unreadable, or not a JSON object: said, never
    guessed."""
    path = Path.home() / ".mempalace" / "hook_state" / "last_checkpoint"
    unreadable = {"pending": True, "count": None, "timestamp": None, "unreadable": True}
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"pending": False, "count": 0, "timestamp": None}
    except OSError:
        return unreadable
    if not stat.S_ISREG(st.st_mode):
        return unreadable
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            data = json.loads(f.read(1 << 16))
    except (OSError, ValueError):
        return unreadable
    if not isinstance(data, dict):
        return unreadable
    return {"pending": True, "count": data.get("msgs", 0), "timestamp": data.get("ts")}


@app.post("/reload")
async def reload_palace(
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """Force the daemon to reconnect to the database and refresh its index. ``?dry_run=true`` clears nothing: it
    answers which of the two caches a reload would clear (Flow 1ab8da94)."""
    _check_auth(x_api_key)
    if _preview_flag(dry_run):
        return {"dry_run": True, "would_clear": {
            "client_cache": getattr(_mp, "_client_cache", None) is not None,
            "collection_cache": getattr(_mp, "_collection_cache", None) is not None}}
    # _mp._get_client uses a cache; we clear it to force a fresh PersistentClient
    _mp._client_cache = None; _mp._collection_cache = None
    return {"status": "reloaded", "message": "Palace client cache cleared"}


@app.post("/backup")
async def create_backup(
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """
    Perform a verified atomic backup of the palace database.

    Uses sqlite3 .backup to snapshot the live DB, then verifies the
    backup by running ``PRAGMA integrity_check`` and a smoke retrieval
    (reading rows from ``embedding_metadata``) on the backup file — never
    on the live DB.  All sync I/O runs in an executor to avoid blocking
    the event loop.

    The backup is kept even when verification fails so operators can
    inspect it; the response flags the failure via ``integrity`` /
    ``smoke_test`` fields.

    ``?dry_run=true`` snapshots nothing and creates no directory (Flow 1ab8da94): it answers whether the source
    database exists, and names no server path.
    """
    _check_auth(x_api_key)
    dry_run = _preview_flag(dry_run)
    palace_path = _mp._config.palace_path
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if dry_run:
        return {"dry_run": True, "would_backup": {"source_exists": os.path.isfile(db_path)}}

    backup_dir = os.path.join(os.path.dirname(palace_path), "palace.backup")
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(backup_dir, f"chroma.sqlite3.{timestamp}.bak")

    def _do_backup_and_verify() -> dict:
        """Sync: snapshot + integrity check + smoke retrieval."""
        # ── 1. Snapshot via sqlite3.backup ──────────────────────────
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        result: dict = {
            "backup_path": backup_path,
            "timestamp": timestamp,
            "integrity": "ok",
            "smoke_test": "ok",
            "rows_sampled": 0,
        }

        # ── 2. PRAGMA integrity_check on the backup ────────────────
        try:
            conn = sqlite3.connect(backup_path)
            try:
                cur = conn.cursor()
                cur.execute("PRAGMA integrity_check;")
                status = cur.fetchone()[0]
            finally:
                conn.close()
            if status != "ok":
                result["integrity"] = f"FAILED: {status}"
        except Exception as exc:
            result["integrity"] = f"FAILED: {exc}"

        # ── 3. Smoke retrieval — read rows from the backup ─────────
        try:
            conn = sqlite3.connect(
                f"file:{backup_path}?mode=ro", uri=True, timeout=5,
            )
            try:
                cur = conn.cursor()
                # embedding_metadata is ChromaDB's main data table.
                # A successful read of >=1 row proves the backup is
                # structurally sound and contains real data.
                cur.execute(
                    "SELECT id, key, string_value FROM embedding_metadata LIMIT 5"
                )
                rows = cur.fetchall()
                result["rows_sampled"] = len(rows)
                if not rows:
                    result["smoke_test"] = "WARN: table exists but returned 0 rows"
            except sqlite3.OperationalError as exc:
                # Table might not exist (empty / fresh palace). That's
                # not corruption — just an empty database.
                if "no such table" in str(exc).lower():
                    result["smoke_test"] = "WARN: embedding_metadata table missing (empty palace?)"
                    result["rows_sampled"] = 0
                else:
                    result["smoke_test"] = f"FAILED: {exc}"
            finally:
                conn.close()
        except Exception as exc:
            result["smoke_test"] = f"FAILED: {exc}"

        return result

    # Hold the write semaphore so no daemon-driven writes race the
    # backup start, then run all sync I/O in an executor.
    async with _write_sem:
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, _do_backup_and_verify)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Backup failed ({_class_only_errors.client_detail(e, 'POST', '/backup')})",
            )

    # Derive overall status from verification results.
    ok = (
        result["integrity"] == "ok"
        and result["smoke_test"] == "ok"
    )
    result["status"] = "ok" if ok else "degraded"
    return result


# ── Mine endpoint (serialized bulk import) ────────────────────────────────────

from search_models import MineBody  # noqa: E402


def _mine_command(
    mempalace_bin: str,
    directory: str,
    *,
    source: str | None,
    mode: str,
    wing: str,
    extract: str | None,
    limit: int | None,
    no_tunnels: bool,
    dry_run: bool,
) -> list[str]:
    """The ``mempalace mine`` argv /mine runs: one builder, so the real-miner preview tests run the very command
    a preview runs (review round 3), with and without ``--no-tunnels``."""
    if source is not None:
        # --wait-lock: a mine started outside the daemon may hold the palace lock; wait (bounded) as the
        # timer's own direct run did, instead of failing the hour.
        cmd = [mempalace_bin, "mine", directory, "--source", source, "--wait-lock", str(SOURCE_MINE_WAIT_LOCK_S)]
    else:
        cmd = [mempalace_bin, "mine", directory, "--mode", mode, "--wing", wing]
        if extract:
            cmd += ["--extract", extract]
        if limit:
            cmd += ["--limit", str(limit)]
        if no_tunnels:
            cmd += ["--no-tunnels"]
    if dry_run:
        cmd += ["--dry-run"]
    return cmd


@app.post("/mine")
async def mine(
    request: Request,
    body: MineBody,
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """
    Run mempalace mine under _mine_sem (one job at a time). Normal read/write
    traffic continues unblocked during the job; mempalace ≥3.3.2 enforces
    its own mine lock at the library level.

    Body: { "dir": "/path/to/files", "wing": "general", "mode": "convos",
            "extract": "exchange", "limit": 100 }

    ``?dry_run=true`` passes ``--dry-run`` to the mine (#329): it runs blocking
    and writes nothing, and never queues (a ``background`` dry run is a 400).
    Its checkpoint store is a throwaway directory, and it never drops or
    reopens the chroma client (review round 4).
    The low-disk floor still applies (review round 3: it is not skipped on the
    strength of the no-write claim). The command is built by ``_mine_command``,
    the same builder the tests run for real.

    Every 200 and 202 names its ``outcome``: ``mined`` (the miner ran and exited 0; a small file it found already
    filed counts), ``failed`` (it ran and did not), ``preview``, ``queued``, ``already_mined`` (an oversized
    transcript unchanged since the drain finished it: a skip, and the source is the palace's), or ``skipped``
    (paused, rebuilding, low disk: nothing is known about the source, ask again later).
    """
    _check_auth(x_api_key)
    dry_run = _preview_flag(dry_run)  # after the auth check: a malformed flag is a 422 only for a caller with a key
    # palace-daemon#179: body fields (dir, wing, mode, extract, limit)
    # already validated + wing-canonicalized by MineBody at parse time.
    # Filesystem checks on dir stay here — pydantic can't probe the FS.
    raw_dir = body.dir
    directory = _translate_client_path(raw_dir)

    dir_path = Path(directory)
    if not dir_path.is_absolute() or ".." in dir_path.parts:
        raise HTTPException(status_code=400, detail="'dir' must be an absolute path with no traversal")
    if not dir_path.exists():
        raise HTTPException(status_code=400, detail=f"Directory does not exist: {directory}")
    wing = body.wing
    mode = body.mode
    extract = body.extract
    limit = body.limit
    tunnels = body.tunnels
    source = body.source
    if source is not None:
        # A source-adapter mine (the hourly call-records timer): the adapter owns routing, so a pipeline
        # field it would silently drop is a caller mistake. Blocking only: the background queue and the
        # repair replay carry no adapter, and a scheduled caller wants the exit status. It comes here at
        # all for _spawn_mine's needle seed (5 vault calls an hour outside the daemon, 2026-11-28).
        clash = sorted(f for f in ("wing", "mode", "extract", "limit", "tunnels") if f in body.model_fields_set)
        if clash or body.background:
            raise HTTPException(
                status_code=400,
                detail=f"'source' mines are blocking and take no {', '.join(clash) or 'background'}",
            )
        if not dir_path.is_dir():
            raise HTTPException(status_code=400, detail=f"'source' mines take a directory: {directory}")

    # What counts as a mineable path depends on the mode, so this runs after
    # the body fields are read. Projects mode takes one document (#252 /
    # mempalace#451); convos and session stay .jsonl-only.
    problem = _mineable_path_problem(dir_path, mode)
    if problem:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot mine {directory}: {problem}",
        )

    # palace-daemon#190: gate EXPLICIT mines too, not just the watcher.
    # #190's disruptive mine was a POST /mine (hook-driven conversation
    # ingest), not the watcher auto-mine — the bench lock (#104) only gated
    # _internal_mine, so hook mines slipped through and one was in-flight
    # when the daemon was SIGTERM'd mid-bench. Honoring BOTH the hard env
    # switch and the advisory bench lock here means touching
    # .bench-active.lock (or setting PALACE_DISABLE_AUTOMINE) protects a
    # bench from ALL mining. Returns a 200 skipped-response (not an error)
    # so the conversation-mining hooks treat it as a clean no-op rather
    # than retrying or surfacing a failure.
    if dry_run and body.background:
        raise HTTPException(status_code=400, detail="'dry_run' mines are blocking: drop 'background'")
    if dry_run and source is not None:
        # Only the file modes' --dry-run is proven to write nothing (tests: TestRealDryRunMineWritesNothing);
        # a source mine is not covered, so it gets no preview (review round 1).
        raise HTTPException(status_code=400, detail="'dry_run' is for file mines only: drop 'source'")
    if dry_run and not _miner_confines_preview_checkpoints():
        # The throwaway store below is only an environment variable; a miner that does not read it would keep the
        # preview's checkpoints in its real store (Flow b2dc41c2). Refused before anything runs or is made.
        raise HTTPException(
            status_code=409,
            detail=(
                "a preview needs a mempalace whose miner keeps its checkpoints in a throwaway directory "
                "(mempalace.jsonl_checkpoint with checkpoint_dir); the installed one has none, so nothing was run"
            ),
        )

    _amd, _amd_why = _automine_disabled()
    _blk, _blk_why = _bench_lock_active()
    if _amd or _blk:
        _why = _amd_why if _amd else f"bench-active.lock present ({_blk_why})"
        # _log (module logger), not `logging` — the latter is shadowed by a
        # function-local `import logging` further down in _run_mine_subprocess.
        _log.info(
            "POST /mine skipped — mining paused (%s, dir=%s, wing=%s)", _why, raw_dir, wing
        )
        return {
            "skipped": True,
            "outcome": "skipped",
            "reason": _why,
            "systemMessage": (
                f"Mine skipped — mining paused ({_why}). No subprocess spawned."
            ),
        }

    # During /repair mode=rebuild, queue the mine instead of executing it.
    # Mirrors the /silent-save queue pattern — the rebuild replaces the
    # collection mid-flight, so any concurrent mine subprocess would race
    # the swap. After repair completes, _drain_pending_mines() replays
    # queued mines through the same code path. Pass-through fields preserve
    # extract/limit on replay. Use the UN-translated raw_dir so replay
    # translates fresh (path-map may differ between original + replay).
    if (
        source is not None
        and _repair_state["in_progress"]
        and _repair_state.get("mode") == "rebuild"
    ):
        # The replay below cannot carry an adapter; the hourly caller simply runs again next hour.
        return {
            "skipped": True,
            "outcome": "skipped",
            "reason": "repair-in-progress",
            "systemMessage": "Source mine skipped — palace is rebuilding; the next scheduled run picks it up.",
        }
    if (
        not dry_run
        and _repair_state["in_progress"]
        and _repair_state.get("mode") == "rebuild"
    ):
        await _enqueue_pending_mine({
            "dir": raw_dir,
            "wing": wing,
            "mode": mode,
            "extract": extract,
            "limit": limit,
            # The caller's own tri-state value, deliberately NOT the derived
            # one: the payload is the record of what was ASKED, and the drain
            # re-derives at replay time against the path as it is then.
            "tunnels": tunnels,
        })
        return {
            "queued": True,
            "outcome": "queued",
            "reason": "repair-in-progress",
            "systemMessage": (
                "Mine queued — palace is rebuilding. Will replay automatically "
                "when repair completes."
            ),
        }

    if body.background:
        # Hooks: queue + 202 now, drain serially in the background. The
        # blocking path below made the hooks' 30s timeout fire on every real
        # mine, journal a replay, and run the mine twice while the daemon
        # finished the original (mempalace#426, #233).
        await _enqueue_pending_mine({
            "dir": raw_dir,
            "wing": wing,
            "mode": mode,
            "extract": extract,
            "limit": limit,
            # The caller's own tri-state value, deliberately NOT the derived
            # one: the payload is the record of what was ASKED, and the drain
            # re-derives at replay time against the path as it is then.
            "tunnels": tunnels,
        })
        _kick_mine_drain()
        return JSONResponse(
            status_code=202,
            content={
                "queued": True,
                "outcome": "queued",
                "reason": "background",
                "dir": raw_dir,
                "wing": wing,
                "mode": mode,
                "systemMessage": "Mine queued — running in the background on the palace host.",
            },
        )

    # An oversized convos transcript goes to the drain, which mines it in
    # pieces of PALACE_MINE_CHUNK_BYTES (--max-new-bytes, requeued for the
    # rest; #430). Run here it would be one unbounded mine: an 838 MB
    # transcript took 31 min and 680 MB RSS on 2026-12-23 (Flow 2ccb1c5e).
    # Not for a preview (it writes nothing and is blocking by contract), not
    # when the miner lacks the bounded read (the drain would run it whole), and
    # not on chroma: the blocking path below closes and reopens the chroma
    # client under the exclusive hold around its mine, and the drain does not
    # (xreview r1 on #436), so a chroma mine stays blocking.
    if (
        source is None
        and not dry_run
        and getattr(_mp._config, "backend", "chroma") != "chroma"
        and _oversized_for_drain(directory, mode)
    ):
        if _drain_should_skip_unchanged(directory, mode, _load_mined_state()):
            # The drain would drop the entry for this very reason, and the caller would never learn that the file
            # is mined: a 202 each time it asked (Flow 28b20196).
            _log.info("POST /mine: %s is unchanged since its last successful mine; not queued", raw_dir)
            return {
                "skipped": True,
                "outcome": "already_mined",
                "reason": "unchanged since its last successful mine",
                "systemMessage": "Mine skipped: this transcript is already mined.",
            }
        await _enqueue_pending_mine({
            "dir": raw_dir,
            "wing": wing,
            "mode": mode,
            "extract": extract,
            "limit": limit,
            "tunnels": tunnels,
        })
        _kick_mine_drain()
        _log.info("POST /mine: %s is over the mine chunk; queued for the drain in pieces", raw_dir)
        return JSONResponse(
            status_code=202,
            content={
                "queued": True,
                "outcome": "queued",
                "reason": "oversized",
                "dir": raw_dir,
                "wing": wing,
                "mode": mode,
                "systemMessage": "Mine queued — the transcript is mined in pieces in the background on the palace host.",
            },
        )

    # A blocking mine is skipped on low disk; background (hook) mines were
    # queued above, and the drain holds them until space is freed. A preview
    # too (review round 3): the floor is never skipped on a no-write premise.
    _floor = _mine_disk_floor_problem()
    if _floor:
        _log.warning("POST /mine skipped: %s (dir=%s, wing=%s)", _floor, raw_dir, wing)
        return {
            "skipped": True,
            "outcome": "skipped",
            "reason": _floor,
            "systemMessage": f"Mine skipped: {_floor}. No subprocess spawned.",
        }

    mempalace_bin = os.path.join(os.path.dirname(sys.executable), "mempalace")
    cmd = _mine_command(
        mempalace_bin,
        directory,
        source=source,
        mode=mode,
        wing=wing,
        extract=extract,
        limit=limit,
        no_tunnels=source is None and not _tunnels_for_target(dir_path, tunnels),
        dry_run=dry_run,
    )

    async def _run_mine_subprocess(extra_env=None, own_child=False):
        proc = await _spawn_mine(cmd, extra_env)
        # Track the proc so lifespan shutdown can terminate it cleanly
        # (#136 problem B). The watcher's auto-mine path tracks via the
        # same set in app.state.active_mines.
        active_mines = getattr(request.app.state, "active_mines", None)
        if active_mines is not None:
            active_mines.add(proc)
        try:
            try:
                stdout, stderr = await proc.communicate()
            except BaseException:
                if own_child:  # a preview (review round 5): its child never outlives the request
                    await _kill_and_reap(proc)
                raise
        finally:
            if active_mines is not None:
                active_mines.discard(proc)
            _instruments.invalidate_source(str(dir_path))
            _STATUS_SNAPSHOT.invalidate()
        return proc, stdout, stderr

    backend = getattr(_mp._config, "backend", "chroma")
    if dry_run:
        # Review round 4: enforced, not only tested. The preview's checkpoint store is a fresh private directory
        # removed afterwards, so whatever the installed miner does with its store (an older one locked and
        # pruned it on a preview), the real store is never touched. And a dry-run miner opens no palace client,
        # so the chroma client is neither dropped nor reopened (the reopen creates the collection if missing).
        # Review round 5: the preview owns its child (any exit from the wait, a cancelled request included,
        # kills it and waits for it before the store is removed), and a store that cannot be removed is said in
        # the answer and logged by class, not hidden.
        scratch_store = tempfile.mkdtemp(prefix="mine-preview-ckpt-")
        store_removed = False
        try:
            async with _mine_sem:
                proc, stdout, stderr = await _run_mine_subprocess(
                    {"MEMPALACE_MINE_CHECKPOINT_DIR": scratch_store}, own_child=True,
                )
        finally:
            store_removed = _remove_preview_store(scratch_store)
    elif backend == "chroma":
        # Two PersistentClient instances on one chroma path corrupt the Rust
        # log store, in- or cross-process (#29). The mine subprocess opens its
        # own client, so we make it the *sole* client for the job's duration:
        # hold every slot so no daemon-mediated work races the mine, then
        # deterministically close our client to release the Rust file lock.
        # The reopen lives in finally so the daemon's client is always restored
        # before another request can acquire a slot — even if the mine fails.
        async with _exclusive_palace():
            loop = asyncio.get_running_loop()
            # Teardown lives *inside* the try so the finally always reopens,
            # even if _drop_chroma_client raises or the flush sleep is
            # cancelled — otherwise the client could be left closed.
            try:
                _drop_chroma_client(close=True)
                if PALACE_CHROMA_FLUSH_SECONDS > 0:
                    await asyncio.sleep(PALACE_CHROMA_FLUSH_SECONDS)
                proc, stdout, stderr = await _run_mine_subprocess()
            finally:
                # Reopen before the exclusive lock releases. shield + drain
                # so a cancellation landing on this await can't drop the lock
                # while the reopen thread is still running and let another
                # request race a half-initialized client (#29).
                reopen = loop.run_in_executor(None, _mp._get_collection, True)
                try:
                    await asyncio.shield(reopen)
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):
                        await reopen
                    raise
                except Exception as e:
                    # Caches stay None → next request lazily reopens (self-heal).
                    _log.critical(
                        "POST /mine: failed to reopen palace client after mine "
                        "(dir=%s) — next request will lazily reopen: %s",
                        directory, e,
                    )
    else:
        # postgres handles concurrent connections natively — the dual-client
        # corruption cannot occur, so keep the original lightweight path.
        async with _mine_sem:
            proc, stdout, stderr = await _run_mine_subprocess()

    out = stdout.decode()
    err = stderr.decode()
    result = {
        "returncode": proc.returncode,
        "outcome": "mined" if proc.returncode == 0 else "failed",
        "stdout": out,
        "stderr": err,
    }
    if dry_run:
        result["dry_run"] = True
        if proc.returncode == 0:
            result["outcome"] = "preview"
        if not store_removed:
            result["scratch_store_removed"] = False
    # mempalace's mcp_server.py redirects stdout → stderr at import time
    # (protects MCP JSON-RPC transport). When mine_sessions imports
    # _get_collection from mcp_server, all print() output lands on stderr.
    # Check both streams before declaring "no output".
    combined = (out.strip() or "") + (err.strip() or "")
    if proc.returncode == 0 and not combined:
        _log.warning(
            "POST /mine produced no output for dir=%s wing=%s mode=%s — "
            "directory may be empty or contain no mineable files",
            directory, wing, mode,
        )
        result["warning"] = f"mine produced no output — {directory} may be empty or inaccessible"
    return result


# ── Backfill-age routes (palace-daemon#101 slice) ─────────────────────────────
# POST /backfill-age + GET /backfill-age/status live in backfill_routes.py now,
# along with their shared run-state (_backfill_state / _backfill_lock) and the
# _backfill_unprocessed_breakdown query helper. The handlers resolve core
# symbols via ``import main`` at request time, so test patches on
# main._check_auth / main._check_viz_auth / main._mp stay effective.
from backfill_routes import router as _backfill_router  # noqa: E402
app.include_router(_backfill_router)
# Re-export the pure breakdown helper the test suite invokes directly
# (tests/test_backfill_unprocessed.py calls main._backfill_unprocessed_breakdown).
from backfill_routes import _backfill_unprocessed_breakdown  # noqa: E402,F401


@app.get("/watch")
async def watch_list(x_api_key: str | None = Header(default=None)):
    """List the directories the file-watcher is currently monitoring.

    Configured at startup via PALACE_WATCH_DIRS env var; runtime add /
    remove requires a daemon restart. Returns an empty list when the
    watcher isn't running (env unset, watchdog package missing, or
    startup failed).
    """
    _check_auth(x_api_key)
    watcher = getattr(app.state, "watcher", None)
    # Belt + suspenders: lifespan only publishes app.state.watcher when
    # is_running, but check it again here so a thread crash that flips
    # is_running to False between startup and now is reflected in the
    # endpoint's running= field. Closes Copilot finding on
    # jphein/palace-daemon#3.
    if watcher is None or not getattr(watcher, "is_running", False):
        return {"running": False, "targets": []}
    return {"running": True, "targets": watcher.list_targets()}


# ── Repair + silent-save ─────────────────────────────────────────────────────

from search_models import SilentSaveBody  # noqa: E402


@app.post("/silent-save")
async def silent_save(
    body: SilentSaveBody,
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """
    Silent Stop-hook save path. Writes a diary checkpoint during normal ops;
    during /repair mode=rebuild, queues the payload to a jsonl file and
    returns a themed "held in trust" message. The queue drains automatically
    when the rebuild completes.

    Body: {
      session_id, wing, entry, topic?, agent_name?,
      themes?: [...],       # for the returned systemMessage tag
      message_count?: int,  # count the hook wants displayed (often len(messages))
    }

    ``?dry_run=true`` neither writes nor queues (Flow 1ab8da94): it answers ``would`` ("write", "queue" during a
    rebuild, or "held"), the wing the entry would be filed under, and the entry's length.
    """
    _check_auth(x_api_key)
    dry_run = _preview_flag(dry_run)
    # palace-daemon#179: body fields (entry, wing, topic, agent_name,
    # themes, message_count, session_id) already validated +
    # wing-canonicalized by SilentSaveBody at parse time.
    daemon_warnings: list[str] = []
    if not body.wing:
        # Empty wing is allowed (existing callers may rely on the default)
        # but warned about in the themed systemMessage so the hook
        # surfaces the broken default rather than silently filing under
        # no wing.
        daemon_warnings.append(
            "wing is empty — diary entry will have no wing association"
        )

    themes = body.themes or []
    msg_count = body.message_count if body.message_count and body.message_count > 0 else 1

    # Build the payload dict for the existing helpers (_enqueue_pending_write,
    # _do_silent_save_write) — they predate the model and serialize via
    # json for the rebuild queue. body.model_dump() round-trips cleanly.
    payload = body.model_dump()

    # A hold naming this wing: not written and not queued (a queue is one more copy of the text the hold keeps
    # out); the transcript stays the source to re-mine once the hold is lifted (ruling (a) on da26f153).
    def _held_answer(message: str) -> dict:
        _log.warning("/silent-save refused: %s", message)
        return _ensure_warnings_fields({
            "count": msg_count,
            "themes": themes,
            "queued": False,
            "held": True,
            "error_code": _WING_HELD,
            "error": message,
            "warnings": daemon_warnings + [message],
            "systemMessage": f"Palace: {message}",
        })

    held = await _write_hold(
        "mempalace_diary_write", {"wing": _silent_save_wing(body.wing), "agent_name": body.agent_name}
    )
    if dry_run:
        if held is not None:
            would = "held"
        elif _repair_state["in_progress"] and _repair_state.get("mode") == "rebuild":
            would = "queue"
        else:
            would = "write"
        return _ensure_warnings_fields({"dry_run": True, "would": would, "wing": _silent_save_wing(body.wing),
                                        "chars": len(body.entry), "warnings": daemon_warnings})
    if held is not None:
        return _held_answer(held.message)

    # Acquire write slot, check rebuild flag under lock, then write or queue.
    # Queue only when /repair is doing a rebuild — other modes (light/scan/
    # prune) don't replace the collection out from under in-flight writes.
    async with _write_sem:
        if (
            _repair_state["in_progress"]
            and _repair_state.get("mode") == "rebuild"
        ):
            # a hold written while this save waited for its slot: no queue copy once a hold is effective
            # (CodeRabbit review 6517164726 on #464)
            held = await _write_hold(
                "mempalace_diary_write", {"wing": _silent_save_wing(body.wing), "agent_name": body.agent_name}
            )
            if held is not None:
                return _held_answer(held.message)
            await _enqueue_pending_write(payload)
            return _ensure_warnings_fields({
                "count": msg_count,
                "themes": themes,
                "queued": True,
                "warnings": daemon_warnings,
                "systemMessage": messages.save_queued(msg_count, themes),
            })
        result = await _do_silent_save_write(payload)
    # a hold written while this save waited for its slot: the write refused it, and the answer is the same held
    # answer, never a 500 (CodeRabbit 5062324003 on #464)
    if isinstance(result, dict) and result.get("held"):
        return _held_answer(str(result.get("error") or "a hold refused the write"))

    # mempalace#86: tool_diary_write may return warnings/errors lists.
    # Forward them unchanged so clients/hook.py can surface them in the
    # themed systemMessage. Older mempalace returns no such fields → [].
    warnings = result.get("warnings") if isinstance(result, dict) else None
    if not isinstance(warnings, list):
        warnings = []
    # Prepend daemon-side warnings (empty wing, etc.) so they surface
    # even when mempalace itself is silent about the issue.
    warnings = list(daemon_warnings) + list(warnings)
    errors = result.get("errors") if isinstance(result, dict) else None
    if not isinstance(errors, list):
        errors = []

    if result.get("success"):
        return _ensure_warnings_fields({
            "count": msg_count,
            "themes": themes,
            "queued": False,
            "entry_id": result.get("entry_id"),
            "warnings": warnings,
            "errors": errors,
            "toast": f"Palace updated: {msg_count} msgs saved ({themes[0] if themes else "checkpoint"})",
            "systemMessage": messages.save_ok(
                msg_count, themes, warnings=warnings, errors=errors,
            ),
        })
    raise HTTPException(
        status_code=500,
        detail=f"silent save failed: {result.get('error', 'unknown')}",
    )


async def _kill_and_reap(proc) -> None:
    """Kill a child and wait until it is gone. A second cancellation during the wait does not leave it
    running: the wait is shielded and repeated until the child has exited (the caller re-raises)."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    while proc.returncode is None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(proc.wait())


def _remove_preview_store(path: str) -> bool:
    """Remove a mine preview's throwaway checkpoint store. True when it is gone; a failure is logged by its
    class (never the path's contents) and returned, so the answer says it (review round 5)."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return True
    except OSError as exc:
        _log.error("POST /mine preview: the throwaway checkpoint store was not removed (%s)", type(exc).__name__)
        return False
    return True


def _open_collection_or_none():
    """The collection the daemon already has open, or None: never opens one (review round 3). On a cold daemon
    the getter would construct the backend and may initialize storage; a preview must not be the request that
    does that, so it reads only mempalace's session cache."""
    session = sys.modules.get("mempalace.mcp_server._session")
    return getattr(session, "_collection_cache", None) if session is not None else None


def _count_listed_corrupt(corrupt_file: str) -> tuple[str, int]:
    """The ids a prune would act on: the non-blank lines of an existing corrupt_ids.txt, read only, as
    ``(state, count)``. ``absent``: no file (a prune needs a scan first); ``present``: a regular file, counted;
    ``not_a_regular_file``: a symlink (never followed), a FIFO, a device or a directory, never read (review
    round 2: a FIFO would block the read); ``unreadable``: any other failure. The count is 0 unless present.
    Opened read-only, without following a link and without blocking, then checked by fstat before any read."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        st = os.lstat(corrupt_file)
    except FileNotFoundError:
        return "absent", 0
    except OSError:
        return "unreadable", 0
    if not stat.S_ISREG(st.st_mode):
        return "not_a_regular_file", 0
    try:
        fd = os.open(corrupt_file, flags)
    except FileNotFoundError:
        return "absent", 0
    except OSError:  # ELOOP (it became a link), EACCES, ...
        return "unreadable", 0
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # replaced between the lstat and the open
            return "not_a_regular_file", 0
        with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
            fd = -1
            return "present", sum(1 for ln in f if ln.strip())
    except (OSError, ValueError):
        return "unreadable", 0
    finally:
        if fd != -1:
            os.close(fd)


async def _repair_preview(mode: str) -> dict[str, Any]:
    """What /repair <mode> would do, writing nothing (#329).

    Holds a read slot only, never the repair lock: a preview neither waits for
    nor blocks a real repair, and never marks one in progress. It runs no scan
    (review round 1: mempalace's scan writes corrupt_ids.txt) and writes no
    file: ``scan`` says only that it would scan; ``prune`` counts the ids an
    existing corrupt_ids.txt lists, and says the file's state; ``rebuild``
    counts the drawers of the collection the daemon already has open, and on
    a cold daemon answers ``collection_open: false`` with no count rather than
    open it (review round 3: opening may initialize storage). No server path
    is returned. The read semaphore a preview holds is transient.
    """
    result: dict[str, Any] = {"dry_run": True, "mode": mode}
    if mode == "light":
        result["would_clear_caches"] = True
        return result
    if mode == "scan":
        result["would_scan"] = True
        return result
    loop = asyncio.get_running_loop()
    palace_path = _mp._config.palace_path
    async with _read_sem:
        if mode == "prune":
            state, listed = await loop.run_in_executor(
                None, _count_listed_corrupt, os.path.join(palace_path, "corrupt_ids.txt")
            )
            result["would_prune"] = listed
            result["scan_file"] = state
        else:  # rebuild
            col = _open_collection_or_none()
            result["collection_open"] = col is not None
            result["would_rebuild_drawers"] = (
                None if col is None else await loop.run_in_executor(None, col.count)
            )
    return result


@app.post("/repair")
async def repair(
    request: Request,
    x_api_key: str | None = Header(default=None),
    dry_run: bool | None = Depends(_dry_run_param),
):
    """
    Coordinate a repair with daemon-mediated traffic.

    Body: { "mode": "light" | "scan" | "prune" | "rebuild" }
      light   — clear caches; next client open re-runs quarantine_stale_hnsw(). Cheap.
      scan    — find corrupt IDs, write corrupt_ids.txt. Read-only.
      prune   — delete corrupt IDs via the flock-safe col.delete path.
      rebuild — destructive: delete + recreate the collection. Holds every
                semaphore slot; silent-save queues during this window and
                drains automatically on completion.

    Only one repair at a time. Second call while one is in-flight → 409.

    ``?dry_run=true`` writes nothing and starts no repair (#329): light
    answers ``would_clear_caches``; scan answers ``would_scan`` and runs no
    scan; prune counts the ids an existing corrupt_ids.txt lists
    (``would_prune``, ``scan_file``); rebuild answers the drawer count of the
    open collection (``would_rebuild_drawers``; ``collection_open: false`` and
    no count on a cold daemon, which a preview never opens).
    """
    _check_auth(x_api_key)
    dry_run = _preview_flag(dry_run)  # after the auth check: a malformed flag is a 422 only for a caller with a key
    try:
        body = await request.json() if await request.body() else {}
    except Exception:
        body = {}
    mode = (body.get("mode") or "light").lower()
    if mode not in ("light", "scan", "prune", "rebuild"):
        raise HTTPException(
            status_code=400,
            detail="mode must be one of: light, scan, prune, rebuild",
        )

    if dry_run:
        return await _repair_preview(mode)

    # Start transition — guarded so two /repair callers can't both begin.
    async with _repair_lock:
        if _repair_state["in_progress"]:
            raise HTTPException(
                status_code=409,
                detail=f"repair already in progress (mode={_repair_state['mode']})",
            )
        _begin_repair(mode)

    _log.info(messages.repair_begin(mode))
    start = datetime.now()
    result: dict[str, Any] = {}
    drained = 0

    try:
        if mode == "light":
            # Clear cached client + collection. Next touch will re-open and
            # re-run quarantine_stale_hnsw() via make_client().
            async with _write_sem:
                _mp._client_cache = None
                _mp._collection_cache = None
                result = {"caches_cleared": True}
            await _warn_if_hnsw_threads_unset()

        elif mode == "scan":
            # Read-only: cap at read slot.
            async with _read_sem:
                loop = asyncio.get_running_loop()
                palace_path = _mp._config.palace_path
                await loop.run_in_executor(None, _mp_repair.scan_palace, palace_path)
                corrupt_file = os.path.join(palace_path, "corrupt_ids.txt")
                count = 0
                if os.path.isfile(corrupt_file):
                    with open(corrupt_file, encoding="utf-8") as f:
                        count = sum(1 for ln in f if ln.strip())
                result = {"corrupt_ids_found": count, "corrupt_file": corrupt_file}

        elif mode == "prune":
            # Takes flock internally (col.delete). Hold a single write slot so
            # we don't inflate daemon throughput while repair is running.
            async with _write_sem:
                loop = asyncio.get_running_loop()
                palace_path = _mp._config.palace_path
                await loop.run_in_executor(
                    None,
                    lambda: _mp_repair.prune_corrupt(palace_path=palace_path, confirm=True),
                )
                result = {"pruned": True}
            _mp._client_cache = None
            _mp._collection_cache = None
            await _warn_if_hnsw_threads_unset()

        elif mode == "rebuild":
            # Destructive: deletes + recreates the collection. Hold every
            # semaphore slot so no daemon-mediated write races the swap.
            async with _exclusive_palace():
                loop = asyncio.get_running_loop()
                palace_path = _mp._config.palace_path
                # Drop the cached PersistentClient + collection BEFORE
                # rebuild_index opens its own. rebuild_index instantiates
                # a fresh ChromaBackend() → new PersistentClient against
                # the same palace_path. If our cache still holds the
                # previous PersistentClient, the new one deadlocks
                # waiting for the SQLite filelock the cached one is
                # still holding. No timeout. See #9.
                _mp._client_cache = None
                _mp._collection_cache = None
                import gc
                gc.collect()
                # Give chromadb background threads a beat to release
                # their grip before we open a fresh client.
                await asyncio.sleep(0.5)

                # Capture mempalace.repair's progress prints into
                # _repair_state so /repair/status can surface them to
                # the operator. Without this, /repair/status returns
                # just `in_progress: true` for the 6-9h rebuild duration.
                # See #12.
                #
                # We parse rather than threading a callback because
                # mempalace's rebuild_index() hardcodes `progress=print`
                # internally. Once MemPalace/mempalace#1485 lands and a
                # new version is installed, this can switch to a direct
                # callback for cleaner integration.
                _repair_state["progress"] = _make_rebuild_progress_state()
                with _capture_rebuild_progress(_repair_state["progress"]):
                    await loop.run_in_executor(
                        None, _mp_repair.rebuild_index, palace_path
                    )
                # Mark done — keeps the final counts visible in /repair/status
                # for a moment after rebuild ends, until the outer handler
                # clears _repair_state.
                _repair_state["progress"]["phase"] = "done"
                result = {"rebuilt": True}
            await _warn_if_hnsw_threads_unset()

    except Exception as e:
        _class_only_errors.log_failure(e, "POST", f"/repair ({mode})")
        async with _repair_lock:
            _repair_state["in_progress"] = False
            _repair_state["mode"] = None
            _repair_state["started_at"] = None
        raise HTTPException(status_code=500, detail=f"repair failed ({_class_only_errors.class_name(e)})")

    # Clear the flag BEFORE draining so replayed silent-saves go direct,
    # not back into the queue.
    async with _repair_lock:
        _repair_state["in_progress"] = False
        _repair_state["mode"] = None
        _repair_state["started_at"] = None
        # Don't strand stale rebuild progress in /repair/status after
        # the operation has completed. (palace-daemon#12)
        _repair_state.pop("progress", None)

    drained_mines = 0
    if mode == "rebuild":
        drained = await _drain_pending_writes()
        # Also replay any /mine requests queued during the rebuild. Mirrors
        # _drain_pending_writes — same rename-then-read, dedup-by-target,
        # subprocess re-execution.
        drained_mines = await _drain_pending_mines_alone()

    duration = (datetime.now() - start).total_seconds()
    _log.info(messages.repair_complete(mode, drained, duration))
    return {
        "mode": mode,
        "result": result,
        "drained": drained,
        "drained_mines": drained_mines,
        "duration_s": round(duration, 3),
        "systemMessage": messages.repair_complete(mode, drained, duration),
    }


@app.get("/repair/status")
async def repair_status():
    """Current repair state + pending-writes + pending-mines queue depths."""
    def _count_lines(path: str) -> int:
        if not os.path.isfile(path):
            return 0
        try:
            with open(path, encoding="utf-8") as f:
                return sum(1 for ln in f if ln.strip())
        except OSError:
            return -1

    writes_path = _pending_writes_path()
    mines_path = _pending_mines_path()
    response = {
        "in_progress": _repair_state["in_progress"],
        "mode": _repair_state["mode"],
        "started_at": _repair_state["started_at"],
        "pending_writes": _count_lines(writes_path),
        "pending_writes_path": writes_path,
        "pending_mines": _count_lines(mines_path),
        "pending_mines_path": mines_path,
    }
    # Surface rebuild progress when present (palace-daemon#12). The
    # `progress` dict is set up in the rebuild handler and lives across
    # the executor-thread callback updates. Strip the internal monotonic
    # field — operators only care about the user-facing numbers.
    progress = _repair_state.get("progress")
    if progress is not None:
        response["progress"] = {
            k: v for k, v in progress.items() if k != "started_at_monotonic"
        }
    # Surface quarantined segment dirs so operators don't have to grep
    # journald to know a chromadb integrity gate fired (see
    # docs/recovery/chromadb-metadata-dict-patch.md). Cheap — one glob,
    # no expensive walk into the segment contents.
    palace_path = _mp._config.palace_path
    quarantined = []
    try:
        import glob
        for pattern in ("*.corrupt-*", "*.drift-*", "*.quarantined-*"):
            for path in glob.glob(os.path.join(palace_path, pattern)):
                if os.path.isdir(path):
                    quarantined.append(os.path.basename(path))
    except Exception:
        # Don't let a glob failure take down the status endpoint.
        pass
    response["quarantined_segments"] = sorted(quarantined)
    response["quarantined_count"] = len(quarantined)
    return response


# ── Helpers ───────────────────────────────────────────────────────────────────

def _unwrap(mcp_response: dict) -> Any:
    try:
        text = mcp_response["result"]["content"][0]["text"]
        return json.loads(text)
    except (KeyError, TypeError, json.JSONDecodeError):
        return mcp_response


# mempalace#86 — bubble warnings/errors through to clients with a stable
# response shape, regardless of whether mempalace emits the new fields.
_ensure_warnings_fields = messages.ensure_warnings_fields


# ── Entry point ───────────────────────────────────────────────────────────────

# Global to prevent GC from closing the file and releasing the lock
_lock_file = None


def _clear_port(port: int):
    """Attempt to kill any process currently holding the target port."""
    import subprocess
    try:
        # Use fuser to kill the process on the port.
        subprocess.run(["fuser", "-k", f"{port}/tcp"], capture_output=True)
    except Exception:
        pass


def _default_peer_writer_env() -> None:
    """Default MEMPALACE_MCP_ALLOW_PEER_WRITER=1 for server-coordinated backends.

    mempalace v3.7's embedded MCP server takes a process-lifetime palace
    flock for mutating tools UNLESS this env is set AND the backend is in
    its multi-process-writer set (postgres qualifies per mempalace#398 —
    the postgres server coordinates concurrent writers itself). Without
    it, the daemon's own diary/drawer writes refuse for the entire
    duration of any `mempalace mine` subprocess the daemon spawns
    (observed 2026-08-09: every Stop-hook diary checkpoint failed with
    'Peer MCP writer active' while a long mine ran). setdefault so an
    operator can still force it off explicitly.
    """
    if os.getenv("MEMPALACE_BACKEND", "").strip().lower() == "postgres":
        os.environ.setdefault("MEMPALACE_MCP_ALLOW_PEER_WRITER", "1")


def main():
    global _lock_file
    _default_peer_writer_env()
    parser = argparse.ArgumentParser(description="palace-daemon — MemPalace HTTP/MCP gateway")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 8085)")
    parser.add_argument("--palace", default=DEFAULT_PALACE, help="Palace path (overrides mempalace config)")
    parser.add_argument("--api-key", default=API_KEY, help="API key for auth (optional)")
    parser.add_argument("--force", action="store_true", help="Force clear port before starting (used by systemd)")
    parser.add_argument("--manual", action="store_true", help="Allow manual start outside of systemd")
    args = parser.parse_args()

    # Prevent accidental manual starts by agents
    if not os.getenv("INVOCATION_ID") and not args.manual:
        print("ERROR: Manual startup detected. Use 'sudo systemctl start palace-daemon' instead.")
        print("If you MUST run manually for debugging, use the --manual flag.")
        sys.exit(1)

    if args.force:
        _clear_port(args.port)

    # Simple file lock to prevent multiple daemon instances on the same port.
    # ~/.cache/palace-daemon/ (mode 0o700) avoids world-writable /tmp exposure.
    lock_dir = Path.home() / ".cache" / "palace-daemon"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_file_path = str(lock_dir / f"daemon-{args.port}.lock")
    _lock_file = open(lock_file_path, "w")
    try:
        fcntl.lockf(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except IOError:
        print(f"ERROR: Another instance of palace-daemon is already running on port {args.port}.", file=sys.stderr)
        sys.exit(1)

    if args.palace:
        # MEMPALACE_PALACE_PATH is the variable mempalace actually reads
        # (MEMPALACE_PALACE never was). The early export above already set
        # it for the import; keep them consistent for anything spawned later.
        os.environ["MEMPALACE_PALACE_PATH"] = args.palace
    if args.api_key:
        os.environ["PALACE_API_KEY"] = args.api_key

    # timeout_graceful_shutdown bounds uvicorn's pre-lifespan wait for
    # in-flight connections + background asyncio tasks (watchdog, /backfill-age,
    # etc.). Without this it defaults to None (wait indefinitely), which on
    # 2026-05-28 produced a 20s wait between SIGTERM and the lifespan
    # shutdown handler firing — eating most of systemd's TimeoutStopSec=30s
    # budget even though the lifespan shutdown itself completes in <5s.
    #
    # 15s is the per-step budget; together with the ~5s lifespan teardown
    # this keeps total shutdown safely under TimeoutStopSec. Configurable
    # via PALACE_UVICORN_SHUTDOWN_TIMEOUT_S.
    uvicorn_shutdown_s = int(os.environ.get("PALACE_UVICORN_SHUTDOWN_TIMEOUT_S", "15"))
    uvicorn.run(
        "main:app",
        host=args.host,
        port=args.port,
        log_level="info",
        timeout_graceful_shutdown=uvicorn_shutdown_s,
    )


if __name__ == "__main__":
    main()
