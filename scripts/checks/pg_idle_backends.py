#!/usr/bin/env python3
"""CHECK palace-pg-idle-backends: how many client backends does the palace's postgres hold idle, and for how long?

Each palace client keeps its own connection open between queries: there is no pool, and so no pool size, overflow or
idle timeout to cap. The daemon holds a few, and a mine child or a check holds its own while it runs. On 2026-12-30
the palace host showed eleven idle backends and was short of memory, so a row asked to cap them. Measured, an idle
backend's own memory was 0-15 MiB. Its resident size is mostly the shared buffers, which ``ps`` counts once per
process (all postgres processes: RSS 7334 MiB, proportional 1738, private 95). A cap would free under 100 MiB. A
connection that stays idle for a day, or a count that keeps growing, is still a leak worth knowing about, so this
check reads ``pg_stat_activity`` once a night.

It runs one read-only query through ``docker exec`` in the database container: counts and the oldest idle age only.
No client address, application name, query text or user name reaches the line.

- **fail**: the query could not run or its answer could not be read, or the thresholds are invalid.
- **warn**: more than ``PG_IDLE_WARN_COUNT`` idle backends (default 8), or any backend idle, or idle in a
  transaction, for longer than ``PG_IDLE_MAX_AGE_H`` hours (default 24). A transaction left open holds its locks and
  snapshot, so it is the likelier leak of the two.
- **ok**: otherwise.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, line, run

NAME = "palace-pg-idle-backends"
CONTAINER = os.environ.get("PG_IDLE_CONTAINER", "mempalace-db")
SQL = (
    "SELECT count(*),"
    " count(*) FILTER (WHERE state = 'idle'),"
    " count(*) FILTER (WHERE state LIKE 'idle in transaction%'),"
    " count(*) FILTER (WHERE state = 'active'),"
    " coalesce(max(extract(epoch FROM now() - state_change)) FILTER (WHERE @IDLE@), 0)::bigint,"
    " count(*) FILTER (WHERE (@IDLE@) AND now() - state_change > make_interval(hours => @AGE_H@))"
    " FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()"
)


IDLE = "state = 'idle' OR state LIKE 'idle in transaction%'"  # both idle states: the age rule covers either


def sql(age_h: int) -> str:
    """The query, with the idle-age limit in hours (an int, never text from outside)."""
    return SQL.replace("@IDLE@", IDLE).replace("@AGE_H@", str(int(age_h)))


def thresholds() -> tuple[int, int]:
    count = int(os.environ.get("PG_IDLE_WARN_COUNT", "8"))
    age_h = int(os.environ.get("PG_IDLE_MAX_AGE_H", "24"))
    if count < 0 or age_h < 1:
        raise ValueError("need PG_IDLE_WARN_COUNT >= 0 and PG_IDLE_MAX_AGE_H >= 1")
    return count, age_h


def parse(out: str) -> tuple[int, int, int, int, int, int] | None:
    """The six counts of one answer row ``total|idle|idle-in-transaction|active|oldest-idle-s|idle-over-age``.

    The oldest age and the over-age count cover both idle states, so the over-age count is at most idle + in_tx.
    """
    rows = [r for r in out.splitlines() if r.strip()]
    if len(rows) != 1:
        return None
    parts = rows[0].split("|")
    if len(parts) != 6 or not all(p.strip().isdigit() for p in parts):
        return None
    total, idle, in_tx, active, oldest, over = (int(p) for p in parts)
    if idle + in_tx + active > total or over > idle + in_tx:
        return None
    return total, idle, in_tx, active, oldest, over


def assess(counts: tuple[int, int, int, int, int, int] | None, warn_count: int = 8, age_h: int = 24) -> tuple[str, str]:
    if counts is None:
        return "fail", "pg_stat_activity could not be read"
    total, idle, in_tx, active, oldest, over = counts
    fact = (
        f"{total} client backend(s): {idle} idle, {in_tx} idle in transaction, {active} active; "
        f"idle or idle in transaction: oldest {oldest // 3600} h, {over} over {age_h} h"
    )
    if idle > warn_count or over:
        return "warn", fact
    return "ok", fact


def _query(age_h: int) -> str | None:
    cmd = ["docker", "exec", CONTAINER, "psql", "-U", "palace", "-d", "postgres", "-X", "-At", "-F", "|",
           "-v", "ON_ERROR_STOP=1", "-c", sql(age_h)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def body() -> None:
    try:
        warn_count, age_h = thresholds()
    except ValueError:
        emit(NAME, line(NAME, "fail", "invalid thresholds (PG_IDLE_WARN_COUNT / PG_IDLE_MAX_AGE_H)"))
        return
    out = _query(age_h)
    state, fact = assess(parse(out) if out is not None else None, warn_count, age_h)
    emit(NAME, line(NAME, state, fact))


if __name__ == "__main__":
    sys.exit(run(NAME, body))
