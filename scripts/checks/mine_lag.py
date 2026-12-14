#!/usr/bin/env python3
"""CHECK palace-mine-lag: is every session transcript written in the last day reaching the palace?

On 2026-12-14 two live sessions on a lane host (266 and 336 MiB) had had no drawer for 15-16 days, and nothing
said so: the Stop hook there sent every save to localhost (no ``~/.mempalace/hook_settings.json`` on the lane
hosts), was refused, and journaled the save for a replay that only runs at session start (Flow 8db8cf5c). Mining can stop per host and fail quietly, so this check measures
the output, drawers, against the input, transcripts.

It lists the session transcripts under ``~/.claude/projects/<project>/<session>.jsonl`` (one level deep, regular
files only, symlinks not followed) modified in the last ``WINDOW_H`` hours, and asks postgres for each one's
newest drawer: the largest ``filed_at`` among drawers whose ``source_file`` is that path. The convo miner
stamps ``filed_at`` with the mining time, so that is the last mine that added anything. ``filed_at`` comes in
two forms (naive local time, and ISO with an offset); the newest of each is read and compared after parsing.

A transcript LAGS when its newest drawer is older than ``LAG_DAYS``, or when it has no drawer at all and its
first message is older than ``LAG_DAYS`` (a new short session is not lagging yet). One with no drawer and no
readable first timestamp is counted as unknown, not lagging.

- **fail**: the database or the transcript root could not be read, or the settings are invalid.
- **warn**: any transcript lags (named: project, session id prefix, age, size), or 0 transcripts were written
  in the window, or none of them has a drawer newer than ``LAG_DAYS`` (blind: no positive control).
- **ok**: every recent transcript was mined within ``LAG_DAYS``.

Paths, ages and counts only: no transcript or drawer text reaches the line.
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
_AWARE = r"(Z|[+-][0-9][0-9]:?[0-9][0-9])$"
SQL = (
    "SELECT metadata->>'source_file',"
    " max(metadata->>'filed_at') FILTER (WHERE metadata->>'filed_at' !~ %(rx)s),"
    " max(metadata->>'filed_at') FILTER (WHERE metadata->>'filed_at' ~ %(rx)s)"
    " FROM mempalace_drawers WHERE metadata->>'source_file' = ANY(%(paths)s) GROUP BY 1"
)


def settings() -> tuple[Path, float, float]:
    root = Path(os.environ.get("PALACE_MINE_LAG_ROOT") or Path.home() / ".claude" / "projects")
    window_h = float(os.environ.get("PALACE_MINE_LAG_WINDOW_H", "24"))
    lag_days = float(os.environ.get("PALACE_MINE_LAG_DAYS", "2"))
    if not (0 < window_h <= 24 * 30 and 0 < lag_days <= 365):
        raise ValueError("need 0 < PALACE_MINE_LAG_WINDOW_H <= 720 and 0 < PALACE_MINE_LAG_DAYS <= 365")
    return root, window_h, lag_days


def local_naive(text: str) -> dt.datetime | None:
    """A filed_at or transcript timestamp as naive local time; None when it does not parse."""
    try:
        t = dt.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


def recent_transcripts(root: Path, now: float, window_h: float) -> dict[str, int]:
    """``{path: size}`` of ``root/<project>/<session>.jsonl`` modified in the window. Raises OSError when root
    itself cannot be listed (a fail, never a zero); an unreadable project dir or file is skipped."""
    out: dict[str, int] = {}
    for proj in os.scandir(root):
        if not proj.is_dir(follow_symlinks=False):
            continue
        try:
            entries = list(os.scandir(proj.path))
        except OSError:
            continue
        for e in entries:
            if not e.name.endswith(".jsonl"):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size >= 100 and now - st.st_mtime <= window_h * 3600:
                out[e.path] = st.st_size
    return out


def first_timestamp(path: str) -> dt.datetime | None:
    """The first ``timestamp`` field in the transcript's first ``HEAD_BYTES``; None when there is none."""
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD_BYTES)
    except OSError:
        return None
    for raw in head.split(b"\n"):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("timestamp"), str):
            t = local_naive(obj["timestamp"])
            if t is not None:
                return t
    return None


def newest_drawers(conn, paths: list[str]) -> dict[str, dt.datetime]:
    out: dict[str, dt.datetime] = {}
    for src, naive, aware in conn.execute(SQL, {"rx": _AWARE, "paths": paths}).fetchall():
        stamps = [t for t in (local_naive(naive) if naive else None, local_naive(aware) if aware else None) if t]
        if stamps:
            out[src] = max(stamps)
    return out


def _name(path: str) -> str:
    p = Path(path)
    return f"{label(p.parent.name)}/{label(p.stem[:8])}"


def assess(recent: dict[str, int], newest: dict[str, dt.datetime], first: dict[str, dt.datetime | None],
           now: dt.datetime, window_h: float, lag_days: float) -> tuple[str, str]:
    if not recent:
        return "warn", f"0 session transcripts written in the last {window_h:g} h (blind?)"
    lagging: list[tuple[float, str, int]] = []
    fresh = unknown = young = 0
    for path, size in recent.items():
        if path in newest:
            age = (now - newest[path]).total_seconds() / 86400
            if age > lag_days:
                lagging.append((age, f"{_name(path)} ({age:.1f} d, {size // 2**20} MiB)", size))
            else:
                fresh += 1
            continue
        start = first.get(path)
        if start is None:
            unknown += 1
            continue
        age = (now - start).total_seconds() / 86400
        if age > lag_days:
            lagging.append((age, f"{_name(path)} (no drawer, started {age:.1f} d ago, {size // 2**20} MiB)", size))
        else:
            young += 1
    lagging.sort(key=lambda x: (-x[0], -x[2]))
    head = (f"{len(recent)} session transcripts written in the last {window_h:g} h: {fresh} mined within "
            f"{lag_days:g} d, {young} new and not mined yet, {unknown} with no drawer and no timestamp")
    if lagging:
        named = ", ".join(t for _, t, _ in lagging[:NAMED_MAX])
        more = f", +{len(lagging) - NAMED_MAX} more" if len(lagging) > NAMED_MAX else ""
        return "warn", f"{len(lagging)} lagging over {lag_days:g} d: {named}{more}; {head}"
    if not fresh:
        return "warn", f"no recent transcript has a drawer newer than {lag_days:g} d (blind?); {head}"
    return "ok", head


def body() -> None:
    try:
        root, window_h, lag_days = settings()
    except ValueError:
        emit(NAME, line(NAME, "fail", "invalid PALACE_MINE_LAG_* settings", NEXT))
        return
    now = time.time()
    try:
        recent = recent_transcripts(root, now, window_h)
    except OSError as exc:
        emit(NAME, line(NAME, "fail", f"the transcript root {root} could not be listed ({type(exc).__name__})", NEXT))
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
    state, fact = assess(recent, newest, first, dt.datetime.now(), window_h, lag_days)
    emit(NAME, line(NAME, state, fact, NEXT))


if __name__ == "__main__":
    sys.exit(run(NAME, body))
