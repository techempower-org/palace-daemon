#!/usr/bin/env python3
"""Build the two partial lookup indexes CHECK palace-mine-lag needs (mine_lag.INDEXES), once, off-peak.

``CREATE INDEX CONCURRENTLY`` reads the whole drawer table, so it is heavy IO: run it in a window the lead has
given a go for, and watch IO pressure while it runs. It takes no lock that blocks writes. Each statement runs
outside a transaction with no statement timeout; a build that fails leaves an INVALID index behind, which the check
treats as missing: drop it (``DROP INDEX CONCURRENTLY <name>``) and run this again. Then ``ANALYZE``, and a check
that both are valid.

Usage: mine_lag_build_indexes.py [--dry-run]   (the DSN comes from the daemon env file; it is never printed)
Exit: 0 both valid · 1 a build failed or an index is not valid · 2 no DSN
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mine_lag as ml  # noqa: E402
from checklib import read_var  # noqa: E402


def main(argv: list[str]) -> int:
    if "--dry-run" in argv:
        for ddl in ml.INDEX_DDL:
            print(ddl + ";")
        print(f"ANALYZE {ml.TABLE};")
        return 0
    dsn = read_var(ml.ENV_FILE, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        print("no MEMPALACE_POSTGRES_DSN in the daemon env file")
        return 2
    import psycopg

    with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
        conn.execute("SET statement_timeout = 0")
        for name, ddl in zip(ml.INDEXES, ml.INDEX_DDL):
            t0 = time.monotonic()
            try:
                conn.execute(ddl)
            except Exception as exc:  # noqa: BLE001 -- report and stop; an invalid index is left for the operator
                print(f"{name}: failed after {time.monotonic() - t0:.0f} s ({type(exc).__name__})")
                return 1
            print(f"{name}: built in {time.monotonic() - t0:.0f} s")
        t0 = time.monotonic()
        conn.execute(f"ANALYZE {ml.TABLE}")
        print(f"ANALYZE {ml.TABLE}: {time.monotonic() - t0:.0f} s")
        have = {r[0] for r in conn.execute(ml.INDEX_SQL, {"table": ml.TABLE, "names": list(ml.INDEXES)}).fetchall()}
    missing = sorted(set(ml.INDEXES) - have)
    print("valid: both" if not missing else f"NOT valid: {', '.join(missing)}")
    return 0 if not missing else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
