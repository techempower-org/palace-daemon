#!/usr/bin/env python3
"""CHECK palace-mine-lag: are the session transcripts written in the last day still being mined?

On 2026-12-14 two live sessions on a lane host (266 and 336 MiB) had had no drawer for 15-16 days, and nothing
said so: the Stop hook there sent every save to localhost (no ``~/.mempalace/hook_settings.json`` on the lane
hosts), was refused, and journaled the save for a replay that only runs at session start (Flow 8db8cf5c).
Mining can stop per host and fail quietly, so this check compares the output, drawers, with the input,
transcripts.

What it measures, and what it does not. It lists the session transcripts
``~/.claude/projects/<project>/<session>.jsonl`` (one level deep; regular files of at least 100 bytes, since a
shorter file holds no exchange) modified in the last ``WINDOW_H`` hours. It walks by descriptor: each project dir
and each transcript is opened relative to its parent's descriptor with O_NOFOLLOW, so a symlink at either level
is never followed, even one swapped in after listing; every listed transcript is opened and its head read. It then
asks postgres for each one's newest drawer: the latest ``filed_at`` among drawers
whose ``source_file`` is that path. The convo miner stamps ``filed_at`` with the mining time, so this is the
last mine that added a drawer. It is an activity heuristic with a ``LAG_DAYS`` grace, not a watermark: a
transcript mined yesterday reads fresh until its newest drawer is ``LAG_DAYS`` old even if mining broke since,
and a transcript nobody writes for ``WINDOW_H`` leaves the window.

``filed_at`` comes in two forms. ISO with an offset is cast to ``timestamptz`` in SQL and maximised as an
instant; naive local time (the miner's ``datetime.now().isoformat()``) is maximised as fixed-shape text, which
sorts chronologically, and read as this host's local time. Values matching neither strict shape are not counted,
and the line says how many there were. Ages are computed between timezone-aware instants, so DST does not skew them.

The lookup goes through two partial indexes (``INDEXES``; built once, off-peak, by ``mine_lag_build_indexes.py``):
one index probe per path for its newest naive stamp, plus a read of that path's other stamps (offset ISO or neither
shape, about 0.5 % of drawers overall; a path made mostly of them costs its own share). The results are the old
query's: naive stamps keep text-max semantics under the database's collation, offset stamps instant-max.

Threat model, stated so nothing here overclaims: the two indexes are made and dropped only by the builder, and the
palace database has no other DDL author. Before the lookup the check asks the catalog whether both exist on the
table, valid and ready; if not it fails ("not built") without running the lookup. That is a detector for "not built
yet" or "a build failed", not a guarantee against someone replacing an index meanwhile. The lookup has a
statement timeout per transcript of the lesser of ``QUERY_TIMEOUT_S`` (5 s) and the ``RUN_BUDGET_S`` (60 s) left: the
check runs one lookup per transcript and starts none once the budget has passed since the first (the time left is read
again after the SET). The budget is soft: the SET round trip, a stalled connection and result processing are outside
the server's statement timeout; connecting, the catalog check and the transcript walk are outside the budget. With the indexes gone or wrong, an inefficient plan may do substantial IO, up to
repeated table scans for a path, before cancellation; a lookup that completes returns its normal result. A wrong
index changes the cost, not the answer.

A cancelled lookup (an instance of the driver's ``psycopg.errors.QueryCanceled``, never matched by class name) is
counted, never retried (Sen 2026-12-24 06:33, Flow 8846ed23: a retry uses the symptom to hide
its cause). The line says "N of M lookups cancelled at 5 s" when every cancel was the statement timeout at its full limit;
otherwise it counts the kinds apart, each cancel once: "N of M lookups cancelled (F at the 5 s statement timeout, C cut
by the run budget to as little as X s, O other than the statement timeout)" (a user cancel shares the SQLSTATE; the
server's message tells them apart); it is a warn, with those transcripts left out of the lag
verdict (the head still counts every transcript found, and says how many were not judged); lookups the budget left
unrun are counted with them. It fails only when the median lookup itself breaks the bound: the median of all M lookup
times, a cancelled or unrun lookup counted at ``QUERY_TIMEOUT_S``, at or over it, whether or not any was cancelled.
Measured 2026-12-24 08:05 on familiar, 32 transcripts: per-path lookups median 0.002 s, max 0.14 s, 0.91 s in all;
the same 32 in one statement took 13.71 s, then 0.88 s.
The builder reports the plan of one sample lookup after building (mine_lag.plan_problem on EXPLAIN (FORMAT JSON)).

A transcript LAGS when its newest drawer is over ``LAG_DAYS`` old, or it has no drawer and its first message is
over ``LAG_DAYS`` old. A drawer or first message more than ``FUTURE_SKEW_MIN`` in the future is clock skew.

- **fail**: the database or the transcript root could not be read, the lookup indexes are missing or invalid, the
  median lookup reached its timeout, no DSN, or invalid settings.
- **warn**: any transcript lags (project, session-id prefix, age, size: ``NAMED_MAX`` named, the rest counted); or
  some lookups were cancelled or not run (counted, those transcripts not judged);
  or the inspection was incomplete: a project dir or transcript could not be read, a transcript has no drawer
  and no readable first timestamp, or a timestamp is in the future; or 0 transcripts were written in the window,
  or none has a drawer newer than ``LAG_DAYS`` (blind: no positive control).
- **ok**: every transcript written in the window was read, and each has a drawer from the last ``LAG_DAYS`` or
  started less than ``LAG_DAYS`` ago.

The line carries project names (the project dir with the home-and-Projects prefix removed, labelled), session
id prefixes, ages, sizes and counts: no transcript or drawer text, no full path. A killed run writes no line;
the plan side reads the line's age (FOR-AGENTS §24).
"""

from __future__ import annotations

import datetime as dt
import errno
import json
import os
import stat
import statistics
import sys
import time
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, label, line, read_var, run

NAME = "palace-mine-lag"
NEXT = "owner palace lane: on the host that writes it, check ~/.mempalace/hook_settings.json and hook_state/hook.log"
ENV_FILE = Path.home() / ".config" / "palace-daemon" / "env"
NAMED_MAX = 6  # lagging transcripts named on the line; the rest are counted
HEAD_BYTES = 256 * 1024  # how far into a transcript to look for its first timestamp
FUTURE_SKEW_MIN = 10
# strict shapes (the same pattern text works in python re and postgres ~)
NAIVE_RX = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?$"
AWARE_RX = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:?[0-9]{2})$"
TABLE = "mempalace_drawers"
# psycopg's read_only applies to the transactions it starts, and this check connects with autocommit, where a statement
# starts none: the session default is what makes every lookup read-only (found by review on #426)
READ_ONLY_SQL = "SET default_transaction_read_only = on"
QUERY_TIMEOUT_S = 5  # each transcript's lookup's statement_timeout, and the median's bound (docstring)
RUN_BUDGET_S = 60  # no lookup starts after this (soft; docstring); the unit's TimeoutStartSec is 5 min
_clock = time.monotonic  # the lookups' clock (tests replace it)


def _lit(s: str) -> str:
    """An escape-string SQL literal (E'...'): its value does not depend on standard_conforming_strings, so the
    index predicates and the query's clauses are the same constant under any session setting."""
    return "E'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


# Two partial lookup indexes replace a scan of every drawer of the day's transcripts (2026-12-16 06:27: that scan
# read 457k drawers, about 5.4 GB of buffers, and passed the palace role's 30 s statement_timeout under swap and IO
# pressure; Flow 05102b85). Per path: one index probe for the newest naive stamp, and a read of that path's other
# stamps (offset ISO or neither shape; about 0.5 % of drawers overall, so its cost is that path's share of them, not
# a bound in general). The query's WHERE clauses repeat the index predicates from one literal, so the planner can
# prove them. Built once, off-peak, by mine_lag_build_indexes.py. Threat model: see the module docstring.
_NAIVE = f"(metadata->>'filed_at') ~ {_lit(NAIVE_RX)}"
INDEXES = {
    # newest naive stamp per file: top-1 of (source_file, filed_at), naive stamps only (about 99.5 % of drawers)
    f"{TABLE}_minelag_naive_idx":
        f"((metadata->>'source_file'), (metadata->>'filed_at')) WHERE {_NAIVE}",
    # every other stamp (offset ISO, or neither shape): a small set, read whole per file
    f"{TABLE}_minelag_other_idx":
        f"((metadata->>'source_file')) WHERE NOT ({_NAIVE})",
}
# No IF NOT EXISTS: a same-named index that exists already makes the CREATE fail rather than be skipped silently.
INDEX_DDL = [f"CREATE INDEX CONCURRENTLY {name} ON {TABLE} {cols}" for name, cols in INDEXES.items()]


NAIVE_IDX, OTHER_IDX = INDEXES
# both lookup indexes on the table, valid and ready (the check's "not built yet" detector)
INDEX_SQL = (
    "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
    " WHERE i.indrelid = %(table)s::regclass AND i.indisvalid AND i.indisready AND c.relname = ANY(%(names)s)"
)


def _plan_nodes(node: dict):
    yield node
    for child in node.get("Plans", []):
        yield from _plan_nodes(child)


def plan_problem(plan_json) -> str | None:
    """For the builder's report: why EXPLAIN (FORMAT JSON) of SQL is not the indexed lookup, or None. Exact index
    names on scan nodes: a backward scan of the naive index whose Index Cond is on source_file (the top-1 probe per
    path), a scan of the other index whose condition is on source_file, and no sequential scan of the table."""
    nodes = [n for top in plan_json for n in _plan_nodes(top["Plan"])]
    naive = [n for n in nodes if n.get("Index Name") == NAIVE_IDX]
    if not any(n.get("Scan Direction") == "Backward" and "source_file" in n.get("Index Cond", "") for n in naive):
        return f"no backward scan of {NAIVE_IDX} keyed on source_file"
    if not any(n.get("Index Name") == OTHER_IDX and "source_file" in n.get("Index Cond", "") for n in nodes):
        return f"no scan of {OTHER_IDX} keyed on source_file"
    if any(n.get("Node Type") == "Seq Scan" and n.get("Relation Name") == TABLE for n in nodes):
        return f"a sequential scan of {TABLE}"
    return None
# Per path: the newest naive stamp (an index probe, ordered as fixed-shape text), the latest offset stamp as an
# instant, and a count of stamps of neither shape (excluded, and said so on the line). Drawers with no filed_at at
# all are in neither index and ignored, as before.
SQL = (
    "SELECT p.path,"
    f" (SELECT d.metadata->>'filed_at' FROM {TABLE} d"
    f"   WHERE d.metadata->>'source_file' = p.path AND (d.metadata->>'filed_at') ~ {_lit(NAIVE_RX)}"
    "   ORDER BY d.metadata->>'filed_at' DESC LIMIT 1),"
    " o.aware, o.other"
    " FROM unnest(%(paths)s::text[]) AS p(path)"
    " LEFT JOIN LATERAL ("
    f"   SELECT max((d.metadata->>'filed_at')::timestamptz) FILTER (WHERE d.metadata->>'filed_at' ~ {_lit(AWARE_RX)})"
    "     AS aware,"
    f"   count(*) FILTER (WHERE NOT (d.metadata->>'filed_at' ~ {_lit(AWARE_RX)})) AS other"
    f"   FROM {TABLE} d"
    f"   WHERE d.metadata->>'source_file' = p.path AND NOT ((d.metadata->>'filed_at') ~ {_lit(NAIVE_RX)})"
    " ) o ON true"
)


def settings() -> tuple[Path, float, float]:
    root = Path(os.environ.get("PALACE_MINE_LAG_ROOT") or Path.home() / ".claude" / "projects")
    window_h = float(os.environ.get("PALACE_MINE_LAG_WINDOW_H", "24"))
    lag_days = float(os.environ.get("PALACE_MINE_LAG_DAYS", "2"))
    if not (0 < window_h <= 24 * 30 and 0 < lag_days <= 365):
        raise ValueError("need 0 < PALACE_MINE_LAG_WINDOW_H <= 720 and 0 < PALACE_MINE_LAG_DAYS <= 365")
    return root, window_h, lag_days


def instant(value) -> dt.datetime | None:
    """A timezone-aware instant: an aware datetime as is, a naive one or naive ISO text as this host's local time,
    ISO text with an offset as that instant. None when it does not parse."""
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, dt.datetime):
        return None
    return value if value.tzinfo else value.astimezone()  # naive: local time, with that date's DST rule


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
_NOT_FOLLOWED = (errno.ELOOP, errno.ENOTDIR)  # O_NOFOLLOW met a symlink, or O_DIRECTORY a non-directory


def recent_transcripts(root: Path, now: float, window_h: float
                       ) -> tuple[dict[str, tuple[int, dt.datetime | None]], int]:
    """``({path: (size, first_timestamp)}, unreadable)`` for ``root/<project>/<session>.jsonl`` modified in the
    window, every one opened and read.

    Traversal is by descriptor: each project dir is opened relative to root's descriptor with O_DIRECTORY |
    O_NOFOLLOW, and each transcript relative to its project's descriptor with O_NOFOLLOW, so the open is the
    symlink test (nothing is checked first and opened later). An entry that is a symlink, or not a directory or
    regular file, at open time is skipped: not followed, and not a session. Raises OSError when root itself
    cannot be opened or listed (a fail, never a zero); any other failure to open, list, stat or read a project
    dir or a ``.jsonl`` is counted in ``unreadable`` (a warn, never dropped). Size and mtime come from fstat of
    the open file."""
    out: dict[str, tuple[int, dt.datetime | None]] = {}
    unreadable = 0
    rfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    try:
        with os.scandir(rfd) as it:
            projects = [e.name for e in it]
        for pname in projects:
            try:
                pfd = os.open(pname, _DIR_FLAGS, dir_fd=rfd)
            except OSError as exc:
                if exc.errno not in _NOT_FOLLOWED:
                    unreadable += 1
                continue
            try:
                try:
                    with os.scandir(pfd) as it:
                        names = [e.name for e in it if e.name.endswith(".jsonl")]
                except OSError:
                    unreadable += 1
                    continue
                for name in names:
                    try:
                        ffd = os.open(name, _FILE_FLAGS, dir_fd=pfd)
                    except OSError as exc:
                        if exc.errno not in _NOT_FOLLOWED:
                            unreadable += 1
                        continue
                    try:
                        st = os.fstat(ffd)
                        if not (stat.S_ISREG(st.st_mode) and st.st_size >= 100
                                and now - st.st_mtime <= window_h * 3600):
                            continue
                        head = os.read(ffd, HEAD_BYTES)
                    except OSError:
                        unreadable += 1
                        continue
                    finally:
                        os.close(ffd)
                    out[os.path.join(str(root), pname, name)] = (st.st_size, first_timestamp(head))
            finally:
                os.close(pfd)
    finally:
        os.close(rfd)
    return out, unreadable


def first_timestamp(head: bytes) -> dt.datetime | None:
    """The first parseable ``timestamp`` in a transcript's first bytes; None when there is none."""
    for raw in head.split(b"\n"):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("timestamp"), str):
            t = instant(obj["timestamp"])
            if t is not None:
                return t
    return None


class IndexesMissing(Exception):
    """A lookup index is not on the table, valid and ready (not built yet, or a build failed); args[0] names them."""


def _check_indexes(conn) -> None:
    have = {r[0] for r in conn.execute(INDEX_SQL, {"table": TABLE, "names": list(INDEXES)}).fetchall()}
    if have != set(INDEXES):
        raise IndexesMissing(", ".join(sorted(set(INDEXES) - have)))


def newest_drawers(conn, paths: list[str]) -> tuple[dict[str, dt.datetime], int]:
    """({path: newest drawer instant}, drawers whose filed_at is of neither shape). Asks the catalog first and does
    not run the lookup unless both indexes are there, valid and ready (see the threat model in the docstring)."""
    _check_indexes(conn)
    return _lookup(conn, paths)


def is_cancel(exc: BaseException) -> bool:
    """A cancelled statement: an instance of the driver's ``psycopg.errors.QueryCanceled``. Never the class name
    (a class of that name from anywhere else is a database failure, xreview r1 #3 on #446). False when the driver
    is not importable: nothing could have been cancelled by it."""
    try:
        import psycopg

        return isinstance(exc, psycopg.errors.QueryCanceled)
    except (ImportError, AttributeError):
        return False


def cancel_is_timeout(exc: BaseException) -> bool:
    """Whether a cancel was the statement timeout. SQLSTATE 57014 also covers a user cancel (pg_cancel_backend,
    SIGINT), so the server's message says which: 'canceling statement due to statement timeout'."""
    diag = getattr(exc, "diag", None)
    return "statement timeout" in (getattr(diag, "message_primary", None) or str(exc))


class Lookups(NamedTuple):
    newest: dict           # {path: newest drawer instant} for the lookups that completed
    excluded: int          # drawers whose filed_at is of neither shape, over those lookups
    seconds: list          # each completed lookup's time; a cancelled one counted at QUERY_TIMEOUT_S
    cancelled: list        # paths whose lookup was cancelled (not retried)
    not_run: list          # paths the run budget left unrun
    timed_out: int = 0     # how many of the cancelled were the statement timeout's (the rest: another cancel)
    cut: tuple = ()        # the budget-cut limits (s, under QUERY_TIMEOUT_S) of the lookups cancelled by the timeout


def lookup_each(conn, paths: list[str], clock=None) -> Lookups:
    """One lookup per path, within RUN_BUDGET_S, each under its own statement timeout: the lesser of
    QUERY_TIMEOUT_S and the budget left, and none is started on a budget already spent (the time left is read again
    after the SET round trip). The budget stays soft: the SET round trip, a stalled connection and the result
    processing are outside the server's statement timeout. A cancel is counted and never retried; any other error
    raises. The catalog check comes first, as in newest_drawers."""
    _check_indexes(conn)
    clock = clock or _clock
    newest: dict[str, dt.datetime] = {}
    excluded = 0
    seconds: list[float] = []
    cancelled: list[str] = []
    timed_out = 0
    cut: list[float] = []
    start = clock()
    for i, path in enumerate(paths):
        left = RUN_BUDGET_S - (clock() - start)
        if left <= 0:
            return Lookups(newest, excluded, seconds, cancelled, list(paths[i:]), timed_out, tuple(cut))
        limit = min(QUERY_TIMEOUT_S, left)
        conn.execute(f"SET statement_timeout = '{max(1, int(limit * 1000))}ms'")
        if RUN_BUDGET_S - (clock() - start) <= 0:  # the SET itself used up the budget
            return Lookups(newest, excluded, seconds, cancelled, list(paths[i:]), timed_out, tuple(cut))
        t0 = clock()
        try:
            got, n = _lookup(conn, [path])
        except Exception as exc:
            if not is_cancel(exc):
                raise
            if cancel_is_timeout(exc):
                timed_out += 1
                if limit < QUERY_TIMEOUT_S:
                    cut.append(limit)
            cancelled.append(path)
            seconds.append(float(QUERY_TIMEOUT_S))
            continue
        seconds.append(clock() - t0)
        newest.update(got)
        excluded += n
    return Lookups(newest, excluded, seconds, cancelled, [], timed_out, tuple(cut))


def _lookup(conn, paths: list[str]) -> tuple[dict[str, dt.datetime], int]:
    out: dict[str, dt.datetime] = {}
    excluded = 0
    for src, naive, aware, other in conn.execute(SQL, {"paths": paths}).fetchall():
        excluded += other or 0
        stamps = [t for t in (instant(naive) if naive else None, instant(aware) if aware else None) if t]
        if stamps:
            out[src] = max(stamps)
    return out, excluded


def _project(dirname: str) -> str:
    """The project dir as Claude Code encodes it, minus this home's ``-home-<user>-Projects-`` (or home) prefix."""
    home = str(Path.home()).replace("/", "-")
    for prefix in (home + "-Projects-", home + "-"):
        if dirname.startswith(prefix) and len(dirname) > len(prefix):
            return dirname[len(prefix):]
    return "home" if dirname == home else dirname


def _name(path: str) -> str:
    p = Path(path)
    return f"{label(_project(p.parent.name))}/{label(p.stem[:8])}"


def assess(recent: dict[str, int], newest: dict[str, dt.datetime], first: dict[str, dt.datetime | None],
           now: dt.datetime, window_h: float, lag_days: float, unreadable: int = 0,
           not_judged: int = 0) -> tuple[str, str]:
    """``recent`` holds the transcripts to judge; ``not_judged`` more were found whose lookup was cancelled or not
    run: the head counts them in its total and names them, and they make the line incomplete (xreview r1 on #446)."""
    if not recent and not unreadable and not not_judged:
        return "warn", f"0 session transcripts written in the last {window_h:g} h (blind?)"
    lagging: list[tuple[float, str, int]] = []
    fresh = unknown = young = future = 0
    skew = dt.timedelta(minutes=FUTURE_SKEW_MIN)
    for path, size in recent.items():
        t = newest.get(path)
        started = t is None
        if started:
            t = first.get(path)
            if t is None:
                unknown += 1
                continue
        if t > now + skew:
            future += 1
            continue
        age = (now - t).total_seconds() / 86400
        if age > lag_days:
            what = f"no drawer, started {age:.1f} d ago" if started else f"{age:.1f} d"
            lagging.append((age, f"{_name(path)} ({what}, {size // 2**20} MiB)", size))
        elif started:
            young += 1
        else:
            fresh += 1
    lagging.sort(key=lambda x: (-x[0], -x[2]))
    head = (f"{len(recent) + not_judged} session transcripts written in the last {window_h:g} h: {fresh} mined within "
            f"{lag_days:g} d, {young} new and not mined yet")
    if not_judged:
        head += f", {not_judged} not judged (lookup cancelled or not run)"
    gaps = [f"{n} {what}" for n, what in ((unknown, "with no drawer and no timestamp"),
                                          (unreadable, "project dirs or transcripts unreadable"),
                                          (future, "with a timestamp in the future")) if n]
    tail = f"; incomplete: {', '.join(gaps)}" if gaps else ""
    if lagging:
        named = ", ".join(t for _, t, _ in lagging[:NAMED_MAX])
        more = f", +{len(lagging) - NAMED_MAX} more" if len(lagging) > NAMED_MAX else ""
        return "warn", f"{len(lagging)} lagging over {lag_days:g} d: {named}{more}; {head}{tail}"
    if gaps or not_judged:
        return "warn", f"{head}{tail}"
    if not fresh:
        return "warn", f"no recent transcript has a drawer newer than {lag_days:g} d (blind?); {head}"
    return "ok", head


def body() -> None:
    try:
        root, window_h, lag_days = settings()
    except ValueError:
        emit(NAME, line(NAME, "fail", "invalid PALACE_MINE_LAG_* settings", NEXT))
        return
    try:
        found, unreadable = recent_transcripts(root, time.time(), window_h)
    except OSError as exc:
        emit(NAME, line(NAME, "fail", f"the transcript root could not be listed ({type(exc).__name__})", NEXT))
        return
    recent = {p: size for p, (size, _) in found.items()}
    dsn = read_var(ENV_FILE, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        emit(NAME, line(NAME, "fail", "no MEMPALACE_POSTGRES_DSN in the daemon env file", NEXT))
        return
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
            conn.execute(READ_ONLY_SQL)
            conn.execute(f"SET statement_timeout = '{QUERY_TIMEOUT_S}s'")
            looked = lookup_each(conn, list(recent)) if recent else Lookups({}, 0, [], [], [], 0)
    except IndexesMissing as exc:
        emit(NAME, line(NAME, "fail", f"the drawer lookup indexes are not built or not valid ({exc.args[0]}); not run."
                                      " Build them off-peak with scripts/checks/mine_lag_build_indexes.py", NEXT))
        return
    except Exception as exc:  # noqa: BLE001 -- any database failure is a fail line
        if not is_cancel(exc):
            why = "the palace database could not be read"
        elif cancel_is_timeout(exc):
            # not only a lookup: the catalog check and a SET run outside the per-lookup handler, possibly under a cut limit
            why = "a palace database statement ran past its statement timeout"
        else:
            why = "the palace database lookup was cancelled"
        emit(NAME, line(NAME, "fail", f"{why} ({type(exc).__name__})", NEXT))
        return
    unread = set(looked.cancelled) | set(looked.not_run)
    times = looked.seconds + [float(QUERY_TIMEOUT_S)] * len(looked.not_run)
    median = statistics.median(times) if times else 0.0
    counted = _lookups_counted(looked, len(recent))
    # the bound holds whether or not any lookup was cancelled: a completed lookup's wall time can pass the statement
    # timeout too (xreview r1 on #446)
    if times and median >= QUERY_TIMEOUT_S:
        emit(NAME, line(NAME, "fail", f"the median drawer lookup reached its {QUERY_TIMEOUT_S} s bound"
                                      f" ({median:.2f} s): {counted}", NEXT))
        return
    first = {p: t for p, (_, t) in found.items()}
    now = dt.datetime.now(dt.timezone.utc)
    judged = {p: size for p, size in recent.items() if p not in unread}
    state, fact = assess(judged, looked.newest, first, now, window_h, lag_days, unreadable, len(unread))
    if unread:
        fact += f"; {counted}; median lookup {median:.2f} s"
    if looked.excluded:
        fact += f"; {looked.excluded} drawers with a filed_at of neither shape not counted"
    state, fact = with_memory_holds(state, fact, memory_holds(_memory_hold_journal(window_h)), window_h)
    emit(NAME, line(NAME, state, fact, NEXT))


def _lookups_counted(looked: Lookups, total: int) -> str:
    """'N of M lookups cancelled at the bound (not retried)', plus the ones the budget left unrun. A cancel that was
    not the statement timeout is not said to be at the bound: the count then says how many were."""
    # a lookup the run budget cut short was cancelled at its shorter limit, not at the bound: say so
    full = looked.timed_out - len(looked.cut)
    other = len(looked.cancelled) - looked.timed_out
    if not looked.cut and not other:
        text = f"{len(looked.cancelled)} of {total} lookups cancelled at {QUERY_TIMEOUT_S} s (not retried)"
    else:
        parts = []
        if full:
            parts.append(f"{full} at the {QUERY_TIMEOUT_S} s statement timeout")
        if looked.cut:
            parts.append(f"{len(looked.cut)} cut by the run budget to as little as {min(looked.cut):g} s")
        if other:
            parts.append(f"{other} other than the statement timeout")
        text = f"{len(looked.cancelled)} of {total} lookups cancelled ({', '.join(parts)}, not retried)"
    if looked.not_run:
        text += f", {len(looked.not_run)} not run (the {RUN_BUDGET_S} s budget)"
    return text


MEMORY_HOLD = "mining memory floor"   # the daemon's drain-mine pause line for the memory floor (main.py)


def _memory_hold_journal(window_h: float) -> list[str] | None:
    """The daemon journal's memory-floor pause lines in the window, or None when it cannot be read."""
    import subprocess

    cmd = ["journalctl", "-u", "palace-daemon", "--since", f"-{max(1, int(window_h * 60))}min", "--no-pager", "-o", "cat",
           "--grep", MEMORY_HOLD]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode not in (0, 1):   # journalctl --grep exits 1 when nothing matches
        return None
    return out.stdout.splitlines()


def memory_holds(journal: list[str] | None) -> int | None:
    """How many memory-floor pauses the drain logged (one line per pause notice), or None when unread."""
    if journal is None:
        return None
    return sum(1 for ln in journal if "drain-mine: pausing," in ln and MEMORY_HOLD in ln)


def with_memory_holds(state: str, fact: str, holds: int | None, window_h: float) -> tuple[str, str]:
    """Name mines the drain held for memory (they wait in the queue, none is dropped): a held mine is
    lag the transcripts above do not show yet, so an ok line becomes a warn."""
    if holds is None:
        return state, fact + "; memory holds not read (daemon journal unreadable)"
    if not holds:
        return state, fact
    fact += f"; mines held for memory {holds} time(s) in the last {window_h:g} h (queued, not dropped)"
    return ("warn" if state == "ok" else state), fact


if __name__ == "__main__":
    sys.exit(run(NAME, body))
