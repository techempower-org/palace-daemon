"""``/window`` and ``/source`` — time-ordered and by-file drawer listings.

mempalace#500 wants "what happened between these two timestamps", and
#502 wants "the drawers from THAT file, in order". Neither exists today:
``search --since`` *filters a ranked* search, so inside the window you get
whatever scores highest (a 2g session kept landing on the same three
high-scoring drawers instead of the sequence), and ``/list`` is
insertion-ordered with no time filter at all — against a 201K-drawer wing
a date is ~200 pages away.

**What these routes change, precisely: the performance envelope, not the
semantics.** The time contract already exists and is deliberate:

- ``mempalace/date_window.parse_window`` — *"any timezone offset on the
  input is dropped… comparison is therefore wall-clock"*, used by
  ``searcher.py``, ``provenance.py`` and ``mcp_server.py``;
- ``tool_list_drawers`` — ``since`` inclusive, ``before`` exclusive
  (#1128), and a drawer whose ``filed_at`` is missing is excluded while a
  bound is active.

Those bounds are parsed here by *calling that helper*, not by a second
parser, so ``/window`` cannot drift from ``list --since``. What was slow
is that the filter ran in Python after fetching every row — a ChromaDB-era
constraint. In postgres it is a predicate, which is the whole win.

The remaining correctness problem is upstream of these routes and is filed
separately: ``filed_at`` holds two timezone conventions (915,562 naive
host-local, 5,474 ``Z``/UTC), so a wall-clock walk places 0.6 % of drawers
up to 7 h out of position (mempalace#506). ``window_query`` keeps the
ordering key in one function so that fix is a small diff here.
"""

from __future__ import annotations

import asyncio
import concurrent.futures as _futures
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query

import bg_cache
import rooms as _rooms
import window_query as wq
from postgres import connect_postgres

try:  # the daemon runs alongside mempalace; the helper is the contract
    from mempalace.date_window import parse_window
except ImportError:  # pragma: no cover - mempalace always present in deploy

    def parse_window(since=None, before=None):  # type: ignore[misc]
        raise RuntimeError(
            "mempalace.date_window is unavailable; /window refuses to parse "
            "bounds with a second implementation because it would drift from "
            "list --since"
        )


router = APIRouter()


def _envelope(row) -> dict:
    """One drawer, in the shape the CLI renderers already understand."""
    from pathlib import Path

    drawer_id, wing, room, document, metadata, filed_at = row
    meta = dict(metadata or {})
    meta["wing"] = wing or ""
    meta["room"] = room or ""
    if meta.get("source_file"):
        meta["source_file"] = Path(str(meta["source_file"])).name
    doc = document or ""
    return {
        "drawer_id": drawer_id,
        "wing": wing or "",
        "room": room or "",
        "filed_at": filed_at,
        "content_preview": doc[:200] + "..." if len(doc) > 200 else doc,
        "metadata": meta,
    }


# Both routes read with synchronous psycopg2, and on the production palace a bounded /window is two
# parallel sequential scans (no index covers metadata->>'filed_at'): the page and the count of drawers with
# no filed_at, about 8.4 s each (measured 2026-12-17). They ran on the event loop, so every request the
# daemon had, /health included, waited the whole ~18 s. They now run on their own small pool, so a burst
# of listings queues there rather than holding the loop or the default pool other routes share.
WINDOW_WORKERS_DEFAULT = 2


def _make_window_executor() -> _futures.ThreadPoolExecutor:
    # PALACE_WINDOW_WORKERS: 1..8, 2 by default; anything unreadable is the default (bg_cache.env_int).
    workers = bg_cache.env_int("PALACE_WINDOW_WORKERS", WINDOW_WORKERS_DEFAULT, 1, 8)
    return _futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="palace-window")


_WINDOW_EXECUTOR = _make_window_executor()

# Page queries (the listings themselves, not the cached count) admitted to that pool: the ones running
# plus PAGE_QUEUE_PER_WORKER waiting per worker. One more gets 503 with Retry-After instead of a place at
# the back of an unbounded queue. A slot is freed when its query ends, or when it is dropped before it
# starts because its caller went away.
PAGE_QUEUE_PER_WORKER = 4
RETRY_AFTER_S = 10


def _make_page_admission(executor: _futures.ThreadPoolExecutor) -> bg_cache.Admission:
    return bg_cache.Admission(executor._max_workers * (1 + PAGE_QUEUE_PER_WORKER))


_PAGES = _make_page_admission(_WINDOW_EXECUTOR)

# The count of drawers with no filed_at changes only when drawers are filed without one, so it is kept
# PALACE_WINDOW_MISSING_TTL_S (300 s) per wing, at most 64 wings; freshness, single-flight and failure
# rules are bg_cache's. Requests are authenticated, but a wing is any string, hence the bounds: at most
# 64 wings kept and 8 counts in flight. A count refused for that reason, with no value young enough to
# serve, is reported as unavailable (None) rather than failing the listing. A failure is logged by class
# only.
_MISSING = bg_cache.TtlCache("window no-filed_at count refresh")


async def _query(sql: str, params: list, admit: bool = True) -> list:
    """Run on the window pool. A page query (``admit``) needs a slot; the count's refreshes are bounded
    by ``_MISSING`` instead.

    A driver exception propagates as before, so as on ``main`` its text reaches the server's request
    traceback (uvicorn's error log), not the client; it is not redacted here."""
    if admit and not _PAGES.try_enter():
        raise HTTPException(
            status_code=503,
            detail="too many listings queued; retry shortly",
            headers={"Retry-After": str(RETRY_AFTER_S)},
        )
    try:
        job = _WINDOW_EXECUTOR.submit(_run, sql, params)
    except BaseException:
        if admit:
            _PAGES.leave()
        raise
    if admit:
        job.add_done_callback(lambda _job: _PAGES.leave())
    return await asyncio.wrap_future(job)


async def _count_missing(wing: Optional[str]) -> "tuple[int, float]":
    """(count of drawers with no filed_at in ``wing``, age of that count in seconds)."""

    async def read() -> int:
        csql, cparams = wq.count_missing_filed_at_sql(wing=wing)
        found = await _query(csql, cparams, admit=False)
        return int(found[0][0]) if found else 0

    return await _MISSING.get(wing or "", read, ttl=bg_cache.env_seconds("PALACE_WINDOW_MISSING_TTL_S", 300.0))


def _run(sql: str, params: list) -> list:
    conn = connect_postgres()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '30s'")
                cur.execute(sql, params)
                return cur.fetchall()
    finally:
        conn.close()


@router.get("/window")
async def window(
    wing: str | None = Depends(_rooms.wing_filter_dep),
    room: str | None = Depends(_rooms.room_validator_dep),
    since: Optional[str] = None,
    before: Optional[str] = None,
    source_file: Optional[str] = None,
    limit: int = 100,
    cursor: Optional[str] = None,
    x_api_key: str | None = Header(default=None),
):
    """Drawers in filed order between two bounds. Unranked, keyset-paged.

    ``since`` inclusive, ``before`` exclusive, wall-clock — the existing
    contract, parsed by ``mempalace.date_window.parse_window`` rather than
    reimplemented. Drawers with no ``filed_at`` are excluded while a bound
    is active, and the count of them is reported in
    ``excluded_no_filed_at`` so the exclusion is visible rather than silent.
    """
    import main as _main

    _main._check_auth(x_api_key)

    # Bounds first: a 400 here must not depend on reaching the database.
    try:
        parse_window(since, before)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        sql, params = wq.build_window_sql(
            wing=wing,
            room=room,
            since=since,
            before=before,
            source_file=source_file,
            cursor=cursor,
            limit=limit,
        )
    except ValueError as exc:  # corrupt cursor, bad ordering/zone config
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rows = await _query(sql, params)
    drawers = [_envelope(r) for r in rows]

    effective_limit = max(1, min(int(limit), wq.MAX_PAGE))
    next_cursor = None
    if len(rows) == effective_limit and rows:
        next_cursor = wq.encode_cursor(rows[-1][5], rows[-1][0])

    excluded, excluded_age = 0, None
    if since or before:
        try:
            excluded, age = await _count_missing(wing)
            excluded_age = round(age, 1)
        except bg_cache.Busy:
            excluded = None  # unavailable: too many counts in flight and none young enough to serve

    return {
        "drawers": drawers,
        "count": len(drawers),
        "wing": wing,
        "room": room,
        "since": since,
        "before": before,
        "limit": effective_limit,
        "next_cursor": next_cursor,
        # Which time semantics answered this. The contract may move to
        # normalised instants (mempalace#506); a caller must be able to tell
        # which answer it got rather than infer it from the version.
        "ordering": wq.DEFAULT_ORDERING,
        "excluded_no_filed_at": excluded,
        # How old that count is (it is cached); None when no bound is active and nothing was counted.
        # With a bound active, ``excluded_no_filed_at`` is None when the count was unavailable.
        "excluded_no_filed_at_age_s": excluded_age,
    }


@router.get("/source")
async def source(
    source_file: str = Query(...),
    wing: str | None = Depends(_rooms.wing_filter_dep),
    limit: int = wq.MAX_PAGE,
    x_api_key: str | None = Header(default=None),
):
    """Every drawer from one source file, in chunk order (mempalace#502).

    Chunk order, not time order: ``chunk_index`` cast to int so chunk 10
    follows chunk 2 rather than preceding it, then ``filed_at``, then id.
    A drawer with no ``chunk_index`` (an unchunked single from the same
    file) sorts last rather than being dropped.
    """
    import main as _main

    _main._check_auth(x_api_key)

    if not source_file or not source_file.strip():
        raise HTTPException(status_code=400, detail="source_file must not be blank")

    try:
        sql, params = wq.build_source_sql(
            source_file=source_file.strip(), wing=wing, limit=limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rows = await _query(sql, params)
    return {
        "drawers": [_envelope(r) for r in rows],
        "count": len(rows),
        "source_file": source_file.strip(),
        "wing": wing,
    }


@router.get("/session")
async def session(
    session_id: str = Query(...),
    limit: int = wq.MAX_PAGE,
    x_api_key: str | None = Header(default=None),
):
    """Every drawer and diary entry carrying one ``session_id``, in filed order (#240).

    Indexed, never scanned: the lookup is answered only when
    ``mempalace_drawers_meta_session_id_idx`` exists and is valid. Without
    it the same query would read every drawer into the statement timeout,
    so the route answers 503 naming the index instead
    (docs/ops/mempalace-drawers-session-id-index.md).
    """
    import main as _main

    _main._check_auth(x_api_key)

    # Asked for both as the sanitising writers store it (the Oracle REVISE on #422) and raw, as the session miner,
    # the sweeper and the adapters store it (Oracle r1 L2). Nothing usable, or the "unknown" placeholder, is a 400
    # before the database; so is a raw id past its bound.
    raw = (session_id or "").strip()
    if len(raw) > wq.RAW_SESSION_ID_MAX_LEN:
        raise HTTPException(status_code=400, detail=f"session_id is longer than {wq.RAW_SESSION_ID_MAX_LEN} characters")
    sid = wq.normalize_session_id(raw)
    if not sid:
        raise HTTPException(
            status_code=400,
            detail="session_id has no characters a writer stores ([A-Za-z0-9_-]), or is the 'unknown' placeholder",
        )
    try:
        sql, params = wq.build_session_sql(session_id=sid, raw_session_id=raw, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    state = await _query(wq.SESSION_INDEX_STATE_SQL, wq.session_index_state_params())
    if not state or not state[0][0]:
        why = "absent" if not state else "present but not valid"
        raise HTTPException(
            status_code=503,
            detail=(
                f"session lookup needs the index {wq.SESSION_INDEX} ({why}); without it the "
                "lookup is a scan of every drawer. Build it per "
                "docs/ops/mempalace-drawers-session-id-index.md"
            ),
        )

    rows = await _query(sql, params)
    return {
        "drawers": [_envelope(r) for r in rows],
        "count": len(rows),
        "session_id": sid,
        "limit": params[-1],
        # True when the page is full: there may be more than `limit`.
        "page_full": len(rows) == params[-1],
    }
