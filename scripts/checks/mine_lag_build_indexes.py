#!/usr/bin/env python3
"""Build the two partial lookup indexes CHECK palace-mine-lag needs (mine_lag.INDEXES), once, off-peak.

``CREATE INDEX CONCURRENTLY`` reads the whole drawer table: heavy IO. Run it in a window the lead has given a go
for, and watch IO pressure while it runs. Ordinary reads and writes go on during the build, but it waits for every
transaction older than it (and conflicts with maintenance or DDL on the table), so each statement runs under an
explicit ``lock_timeout`` and an operator budget (``--budget-min``) instead of no limit.

Every name is qualified with the schema the table resolves to, so a same-named object in another schema on the
search_path is never commented on or named for a DROP. Order, one index at a time: a preflight (an existing index is
skipped only if it is valid, ready and carries its DDL's tag; any other one stops the run with the exact DROP to run
first), the CREATE (no IF NOT EXISTS: an index that appears in between makes it fail, never get tagged), a validity
check, then the tag (``COMMENT ON INDEX``). ``ANALYZE`` comes last, only after both are usable. Only this builder
tags: ``--dry-run`` prints the DDL for reading, with no tag statement.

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

SCHEMA_SQL = ("SELECT quote_ident(n.nspname) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
              " WHERE c.oid = %(table)s::regclass")


def _state(conn, name: str):
    """(exists, valid_and_ready, tag) of one lookup index on the table."""
    for relname, tag, ok in conn.execute(ml.INDEX_SQL, {"table": ml.TABLE, "names": [name]}).fetchall():
        if relname == name:
            return True, bool(ok), tag
    return False, False, None


def _qualified_ddl(ddl: str, schema: str) -> str:
    """INDEX_DDL with the table qualified (the index is created in the table's schema)."""
    return ddl.replace(f" ON {ml.TABLE} ", f" ON {schema}.{ml.TABLE} ", 1)


def build(conn, budget_s: int, lock_timeout_s: int, out=print) -> int:
    step, qname = "setting the timeouts", "-"
    try:
        conn.execute(f"SET statement_timeout = '{budget_s}s'")
        conn.execute(f"SET lock_timeout = '{lock_timeout_s}s'")
        step = "resolving the table's schema"
        schema = conn.execute(SCHEMA_SQL, {"table": ml.TABLE}).fetchone()[0]
        for name, ddl in zip(ml.INDEXES, ml.INDEX_DDL):
            qname = f"{schema}.{name}"
            step = "the preflight"
            exists, ok, tag = _state(conn, name)
            if exists and ok and tag == ml.INDEX_TAGS[name]:
                out(f"{qname}: already built and tagged; skipped")
                continue
            if exists:
                why = "invalid or not ready" if not ok else "not tagged with this DDL"
                out(f"{qname}: exists but {why}. Run DROP INDEX CONCURRENTLY {qname}; then run this again")
                return 1
            t0 = time.monotonic()
            step = "the build"
            conn.execute(_qualified_ddl(ddl, schema))
            step = "the validity check"
            exists, ok, _ = _state(conn, name)
            if not (exists and ok):
                out(f"{qname}: built but not valid. Run DROP INDEX CONCURRENTLY {qname}; then run this again")
                return 1
            step = "the tag"
            conn.execute(f"COMMENT ON INDEX {qname} IS {ml._lit(ml.INDEX_TAGS[name])}")
            out(f"{qname}: built and tagged in {time.monotonic() - t0:.0f} s")
        qname = f"{schema}.{ml.TABLE}"
        step = "ANALYZE"
        t0 = time.monotonic()
        conn.execute(f"ANALYZE {qname}")
        out(f"ANALYZE {qname}: {time.monotonic() - t0:.0f} s")
        step = "the final check"
        missing = sorted(set(ml.INDEXES) - ml.usable_indexes(conn))
    except Exception as exc:  # noqa: BLE001 -- one line naming the step and the object, and what to do
        fix = (f"; if {qname} exists now, it is untagged or invalid: DROP INDEX CONCURRENTLY {qname}; then run this "
               f"again" if step in ("the build", "the validity check", "the tag") else "")
        out(f"{step} failed for {qname} ({type(exc).__name__}){fix}")
        return 1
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
        print("-- for reading only: run the builder itself, which checks each index before it tags it")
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
