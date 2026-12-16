#!/usr/bin/env python3
"""Build the two partial lookup indexes CHECK palace-mine-lag needs (mine_lag.INDEXES), once, off-peak.

``CREATE INDEX CONCURRENTLY`` reads the whole drawer table: heavy IO. Run it in a window the lead has given a go
for, and watch IO pressure while it runs. Ordinary reads and writes go on during the build, but it waits for every
transaction older than it (and conflicts with maintenance or DDL on the table), so each statement runs under an
explicit ``lock_timeout`` and an operator budget (``--budget-min``) instead of no limit.

Order, one index at a time: a preflight (an existing index is skipped only if it is valid, ready and carries its DDL's
tag; an INVALID or untagged one stops the run with the exact DROP to run first, never "built"), the build, a
validity check, then the tag (``COMMENT ON INDEX``). ``ANALYZE`` comes last, only after both are valid.

Usage: mine_lag_build_indexes.py [--dry-run] [--budget-min N] [--lock-timeout-s N]
       (the DSN comes from the daemon env file; it is never printed)
Exit: 0 both usable · 1 a step failed or an index is not usable (the line says which) · 2 no DSN · 22 bad usage
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mine_lag as ml  # noqa: E402
from checklib import read_var  # noqa: E402


def _state(conn, name: str):
    """(exists, valid_and_ready, tag) of one lookup index on the table."""
    for relname, tag, ok in conn.execute(ml.INDEX_SQL, {"table": ml.TABLE, "names": [name]}).fetchall():
        if relname == name:
            return True, bool(ok), tag
    return False, False, None


def build(conn, budget_s: int, lock_timeout_s: int, out=print) -> int:
    conn.execute(f"SET statement_timeout = '{budget_s}s'")
    conn.execute(f"SET lock_timeout = '{lock_timeout_s}s'")
    for name, ddl in zip(ml.INDEXES, ml.INDEX_DDL):
        exists, ok, tag = _state(conn, name)
        if exists and ok and tag == ml.INDEX_TAGS[name]:
            out(f"{name}: already built and tagged; skipped")
            continue
        if exists:
            why = "invalid or not ready" if not ok else "not tagged with this DDL"
            out(f"{name}: exists but {why}. Run DROP INDEX CONCURRENTLY {name}; then run this again")
            return 1
        t0 = time.monotonic()
        try:
            conn.execute(ddl)
        except Exception as exc:  # noqa: BLE001 -- a failed CONCURRENTLY build leaves an invalid index: say so
            out(f"{name}: build failed after {time.monotonic() - t0:.0f} s ({type(exc).__name__}); it may be left "
                f"invalid: DROP INDEX CONCURRENTLY {name}; then run this again")
            return 1
        exists, ok, _ = _state(conn, name)
        if not (exists and ok):
            out(f"{name}: built but not valid; DROP INDEX CONCURRENTLY {name}; then run this again")
            return 1
        conn.execute(f"COMMENT ON INDEX {name} IS {ml._lit(ml.INDEX_TAGS[name])}")
        out(f"{name}: built and tagged in {time.monotonic() - t0:.0f} s")
    t0 = time.monotonic()
    conn.execute(f"ANALYZE {ml.TABLE}")
    out(f"ANALYZE {ml.TABLE}: {time.monotonic() - t0:.0f} s")
    missing = sorted(set(ml.INDEXES) - ml.usable_indexes(conn))
    out("usable: both" if not missing else f"NOT usable: {', '.join(missing)}")
    return 0 if not missing else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--budget-min", type=int, default=60)
    ap.add_argument("--lock-timeout-s", type=int, default=60)
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return 22
    if not (1 <= a.budget_min <= 600 and 1 <= a.lock_timeout_s <= 3600):
        print("need 1 <= --budget-min <= 600 and 1 <= --lock-timeout-s <= 3600")
        return 22
    if a.dry_run:
        for name, ddl in zip(ml.INDEXES, ml.INDEX_DDL):
            print(ddl + ";")
            print(f"COMMENT ON INDEX {name} IS {ml._lit(ml.INDEX_TAGS[name])};")
        print(f"ANALYZE {ml.TABLE};")
        return 0
    dsn = read_var(ml.ENV_FILE, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        print("no MEMPALACE_POSTGRES_DSN in the daemon env file")
        return 2
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
            return build(conn, a.budget_min * 60, a.lock_timeout_s)
    except Exception as exc:  # noqa: BLE001 -- connection, ANALYZE or final check: one reported failure
        print(f"failed ({type(exc).__name__}); nothing past the last line above was done")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
