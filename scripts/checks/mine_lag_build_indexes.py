#!/usr/bin/env python3
"""Build the two partial lookup indexes CHECK palace-mine-lag needs (mine_lag.INDEXES), once, off-peak.

``CREATE INDEX CONCURRENTLY`` reads the whole drawer table: heavy IO. Run it in a window the lead has given a go
for, and watch IO pressure while it runs. Ordinary reads and writes go on during the build, but it waits for every
transaction older than it (and conflicts with maintenance or DDL on the table), so each statement runs under an
explicit ``lock_timeout`` and an operator budget (``--budget-min``) instead of no limit.

This builder is the only author of these indexes (the threat model in mine_lag's docstring). Its last step plans the
check's query for ONE sample path (EXPLAIN (FORMAT JSON) with paths=["/"], nothing read) and reports whether that
plan is the indexed lookup: a report on that sample, not a certificate for future runs
(mine_lag.plan_problem: exact index names, a backward probe keyed on source_file, no sequential scan); rc 1 if not.

Names are qualified with the schema the table resolves to. Per index: one that exists on the table and is valid is
left as it is; one that exists on the table and is invalid (a failed earlier build) stops the run with the exact
``DROP INDEX CONCURRENTLY`` to run first; a name taken by anything else (an index on another table, any other
object) stops the run with no DROP suggested. ``ANALYZE`` comes after both builds.

Usage: mine_lag_build_indexes.py [--dry-run] [--budget-min N] [--lock-timeout-s N]
       (the DSN comes from the daemon env file; it is never printed)
Exit: 0 built and the check's plan is the indexed one · 1 a step failed or the plan is not · 2 no DSN · 22 bad usage
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mine_lag as ml  # noqa: E402
from checklib import read_var  # noqa: E402

SCHEMA_SQL = ("SELECT quote_ident(n.nspname) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
              " WHERE c.oid = %(table)s::regclass")
# what a qualified name is now: (exists, an index on the table, valid and ready)
STATE_SQL = ("SELECT true, coalesce(i.indrelid = %(table)s::regclass, false), coalesce(i.indisvalid AND i.indisready,"
             " false) FROM pg_class c LEFT JOIN pg_index i ON i.indexrelid = c.oid WHERE c.oid = to_regclass(%(q)s)")


def _state(conn, qtable: str, qname: str) -> tuple[bool, bool, bool]:
    row = conn.execute(STATE_SQL, {"table": qtable, "q": qname}).fetchone()
    return (False, False, False) if row is None else (bool(row[0]), bool(row[1]), bool(row[2]))


def _blocked(state, qname: str) -> str | None:
    """What stops the build of qname, or None when it can go ahead (absent) or be left (valid on the table)."""
    exists, on_table, ok = state
    if not exists or (on_table and ok):
        return None
    if on_table:
        return f"{qname}: exists on the table but is invalid. Run DROP INDEX CONCURRENTLY {qname}; then run this again"
    return f"{qname}: the name is taken by another object (not an index on the table); nothing done, no DROP suggested"


def build(conn, budget_s: int, lock_timeout_s: int, out=print) -> int:
    step, qname = "setting the timeouts", "-"
    try:
        conn.execute(f"SET statement_timeout = '{budget_s}s'")
        conn.execute(f"SET lock_timeout = '{lock_timeout_s}s'")
        step = "resolving the table's schema"
        schema = conn.execute(SCHEMA_SQL, {"table": ml.TABLE}).fetchone()[0]
        qtable = f"{schema}.{ml.TABLE}"
        for name, ddl in zip(ml.INDEXES, ml.INDEX_DDL):
            qname = f"{schema}.{name}"
            step = "the preflight"
            state = _state(conn, qtable, qname)
            stop = _blocked(state, qname)
            if stop:
                out(stop)
                return 1
            if state[0]:
                out(f"{qname}: present and valid; left as it is (the plan test below decides if it serves)")
                continue
            t0 = time.monotonic()
            step = "the build"
            try:
                conn.execute(ddl.replace(f" ON {ml.TABLE} ", f" ON {qtable} ", 1))
            except Exception as exc:  # noqa: BLE001 -- say what the name is now, and only then what to do
                stop = _blocked(_state(conn, qtable, qname), qname)
                out(f"the build failed for {qname} ({type(exc).__name__})" + (f"; {stop}" if stop else ""))
                return 1
            out(f"{qname}: built in {time.monotonic() - t0:.0f} s")
        step, qname = "ANALYZE", qtable
        t0 = time.monotonic()
        conn.execute(f"ANALYZE {qtable}")
        out(f"ANALYZE {qtable}: {time.monotonic() - t0:.0f} s")
        step = "the plan test"
        plan = conn.execute("EXPLAIN (FORMAT JSON) " + ml.SQL, {"paths": ["/"]}).fetchone()[0]
        why = ml.plan_problem(plan)
    except Exception as exc:  # noqa: BLE001 -- one line naming the step and the object
        out(f"{step} failed for {qname} ({type(exc).__name__})")
        return 1
    out("the check's plan: indexed lookup, both indexes" if not why else f"the check's plan is NOT the indexed lookup: {why}")
    return 0 if not why else 1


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
        for ddl in ml.INDEX_DDL:
            print(ddl + ";")
        print(f"ANALYZE {ml.TABLE};")
        return 0
    dsn = read_var(ml.ENV_FILE, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        print("no MEMPALACE_POSTGRES_DSN in the daemon env file")
        return 2
    try:
        import psycopg

        conn = psycopg.connect(dsn, connect_timeout=20, autocommit=True)
    except Exception as exc:  # noqa: BLE001
        print(f"could not connect ({type(exc).__name__}); nothing was done")
        return 1
    with conn:
        return build(conn, a.budget_min * 60, a.lock_timeout_s)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
