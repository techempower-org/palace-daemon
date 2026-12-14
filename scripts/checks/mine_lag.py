#!/usr/bin/env python3
"""CHECK palace-mine-lag: are the session transcripts written in the last day still being mined?

On 2026-12-14 two live sessions on a lane host (266 and 336 MiB) had had no drawer for 15-16 days, and nothing
said so: the Stop hook there sent every save to localhost (no ``~/.mempalace/hook_settings.json`` on the lane
hosts), was refused, and journaled the save for a replay that only runs at session start (Flow 8db8cf5c).
Mining can stop per host and fail quietly, so this check compares the output, drawers, with the input,
transcripts.

What it measures, and what it does not. It lists the session transcripts
``~/.claude/projects/<project>/<session>.jsonl`` (one level deep; regular files of at least 100 bytes, since a
shorter file holds no exchange; symlinks are not followed, and a file is opened with O_NOFOLLOW) modified in the
last ``WINDOW_H`` hours, and asks postgres for each one's newest drawer: the latest ``filed_at`` among drawers
whose ``source_file`` is that path. The convo miner stamps ``filed_at`` with the mining time, so this is the
last mine that added a drawer. It is an activity heuristic with a ``LAG_DAYS`` grace, not a watermark: a
transcript mined yesterday reads fresh until its newest drawer is ``LAG_DAYS`` old even if mining broke since,
and a transcript nobody writes for ``WINDOW_H`` leaves the window.

``filed_at`` comes in two forms. ISO with an offset is cast to ``timestamptz`` in SQL and maximised as an
instant; naive local time (the miner's ``datetime.now().isoformat()``) is maximised as fixed-shape text, which
sorts chronologically, and read as this host's local time. Values matching neither strict shape are ignored.
Ages are computed between timezone-aware instants, so DST does not skew them.

A transcript LAGS when its newest drawer is over ``LAG_DAYS`` old, or it has no drawer and its first message is
over ``LAG_DAYS`` old. A drawer or first message more than ``FUTURE_SKEW_MIN`` in the future is clock skew.

- **fail**: the database or the transcript root could not be read, no DSN, or invalid settings.
- **warn**: any transcript lags (project, session-id prefix, age, size: ``NAMED_MAX`` named, the rest counted);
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
import json
import os
import stat
import sys
import time
from pathlib import Path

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
SQL = (
    "SELECT metadata->>'source_file',"
    " max(metadata->>'filed_at') FILTER (WHERE metadata->>'filed_at' ~ %(naive)s),"
    " max((metadata->>'filed_at')::timestamptz) FILTER (WHERE metadata->>'filed_at' ~ %(aware)s)"
    " FROM mempalace_drawers WHERE metadata->>'source_file' = ANY(%(paths)s) GROUP BY 1"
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


def recent_transcripts(root: Path, now: float, window_h: float) -> tuple[dict[str, int], int]:
    """``({path: size}, unreadable)`` for ``root/<project>/<session>.jsonl`` modified in the window. Raises OSError
    when root itself cannot be listed (a fail, never a zero); a project dir or entry that cannot be read is
    counted in ``unreadable`` (a warn, never silently dropped)."""
    out: dict[str, int] = {}
    unreadable = 0
    with os.scandir(root) as it:
        projects = list(it)
    for proj in projects:
        try:
            if not proj.is_dir(follow_symlinks=False):
                continue
            with os.scandir(proj.path) as it:
                entries = list(it)
        except OSError:
            unreadable += 1
            continue
        for e in entries:
            if not e.name.endswith(".jsonl"):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                unreadable += 1
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size >= 100 and now - st.st_mtime <= window_h * 3600:
                out[e.path] = st.st_size
    return out, unreadable


def first_timestamp(path: str) -> dt.datetime | None:
    """The first parseable ``timestamp`` in the transcript's first ``HEAD_BYTES`` (opened without following a
    symlink); None when there is none or the file cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            head = f.read(HEAD_BYTES)
    except OSError:
        return None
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


def newest_drawers(conn, paths: list[str]) -> dict[str, dt.datetime]:
    out: dict[str, dt.datetime] = {}
    rows = conn.execute(SQL, {"naive": NAIVE_RX, "aware": AWARE_RX, "paths": paths}).fetchall()
    for src, naive, aware in rows:
        stamps = [t for t in (instant(naive) if naive else None, instant(aware) if aware else None) if t]
        if stamps:
            out[src] = max(stamps)
    return out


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
           now: dt.datetime, window_h: float, lag_days: float, unreadable: int = 0) -> tuple[str, str]:
    if not recent and not unreadable:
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
    head = (f"{len(recent)} session transcripts written in the last {window_h:g} h: {fresh} mined within "
            f"{lag_days:g} d, {young} new and not mined yet")
    gaps = [f"{n} {what}" for n, what in ((unknown, "with no drawer and no timestamp"),
                                          (unreadable, "project dirs or transcripts unreadable"),
                                          (future, "with a timestamp in the future")) if n]
    tail = f"; incomplete: {', '.join(gaps)}" if gaps else ""
    if lagging:
        named = ", ".join(t for _, t, _ in lagging[:NAMED_MAX])
        more = f", +{len(lagging) - NAMED_MAX} more" if len(lagging) > NAMED_MAX else ""
        return "warn", f"{len(lagging)} lagging over {lag_days:g} d: {named}{more}; {head}{tail}"
    if gaps:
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
        recent, unreadable = recent_transcripts(root, time.time(), window_h)
    except OSError as exc:
        emit(NAME, line(NAME, "fail", f"the transcript root could not be listed ({type(exc).__name__})", NEXT))
        return
    dsn = read_var(ENV_FILE, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        emit(NAME, line(NAME, "fail", "no MEMPALACE_POSTGRES_DSN in the daemon env file", NEXT))
        return
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
            conn.read_only = True
            newest = newest_drawers(conn, list(recent)) if recent else {}
    except Exception as exc:  # noqa: BLE001 -- any database failure is a fail line
        emit(NAME, line(NAME, "fail", f"the palace database could not be read ({type(exc).__name__})", NEXT))
        return
    first = {p: first_timestamp(p) for p in recent if p not in newest}
    now = dt.datetime.now(dt.timezone.utc)
    state, fact = assess(recent, newest, first, now, window_h, lag_days, unreadable)
    emit(NAME, line(NAME, state, fact, NEXT))


if __name__ == "__main__":
    sys.exit(run(NAME, body))
