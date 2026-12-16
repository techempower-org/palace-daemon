"""CHECK palace-mine-lag's bounded lookup, pinned against a real postgres.

Needs a scratch postgres: set ``MINE_LAG_TEST_DSN`` to run; skipped otherwise. Everything happens in a throwaway
schema that is dropped afterwards. It proves, on a mixed set of ``filed_at`` values (naive ISO with and without
fractions, offset ISO whose text order differs from their instant order, values of neither shape, none at all):

- the bounded query gives the same newest instant per path as the full-scan form it replaced;
- stamps of neither shape are counted, never read as a time;
- the plan uses both partial indexes and never scans the table.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "checks"))
import mine_lag as ml  # noqa: E402

DSN = os.environ.get("MINE_LAG_TEST_DSN")
SCHEMA = f"minelag_test_{os.getpid()}"
# the query this replaced: every drawer of every path, grouped (kept here only as the oracle)
FULL_SCAN = (
    "SELECT metadata->>'source_file',"
    " max(metadata->>'filed_at') FILTER (WHERE metadata->>'filed_at' ~ %(naive)s),"
    " max((metadata->>'filed_at')::timestamptz) FILTER (WHERE metadata->>'filed_at' ~ %(aware)s)"
    " FROM mempalace_drawers WHERE metadata->>'source_file' = ANY(%(paths)s) GROUP BY 1"
)
A, B, C, D = "/t/a.jsonl", "/t/b.jsonl", "/t/c.jsonl", "/t/d.jsonl"
STAMPS = {
    A: ["2026-12-10T08:00:00", "2026-12-10T08:00:00.5", "2026-12-09T23:59:59.999999", "2026-12-10T05:00:00Z",
        "yesterday", None],
    # text order puts +05:00 last; as instants the -03:00 one (07:00Z) is the later
    B: ["2026-12-10T10:00:00+05:00", "2026-12-10T04:00:00-03:00", "2026-12-01T00:00:00+0000"],
    C: ["soon", "2026-12-10 08:00:00"],
}


def _psycopg():
    try:
        import psycopg
        return psycopg
    except ImportError:  # pragma: no cover
        return None


@unittest.skipUnless(DSN and _psycopg(), "set MINE_LAG_TEST_DSN and install psycopg")
class BoundedLookup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg.types.json import Jsonb

        cls.conn = psycopg.connect(DSN, autocommit=True)
        c = cls.conn
        c.execute(f"CREATE SCHEMA {SCHEMA}")
        c.execute(f"SET search_path = {SCHEMA}")
        c.execute(f"CREATE TABLE {ml.TABLE} (id text PRIMARY KEY, metadata jsonb)")
        rows = []
        for path, stamps in STAMPS.items():
            for i, s in enumerate(stamps):
                meta = {"source_file": path} if s is None else {"source_file": path, "filed_at": s}
                rows.append((f"{path}#{i}", Jsonb(meta)))
        # filler: 400 other files x 50 naive drawers, so a seq scan is never the cheap plan
        for f in range(400):
            for i in range(50):
                rows.append((f"/f/{f}#{i}", Jsonb({"source_file": f"/f/{f}.jsonl",
                                                    "filed_at": f"2026-11-{1 + i % 28:02d}T12:00:{i % 60:02d}"})))
        with c.cursor() as cur:
            cur.executemany(f"INSERT INTO {ml.TABLE} VALUES (%s, %s)", rows)
        for ddl in ml.INDEX_DDL:
            c.execute(ddl)
        c.execute(f"ANALYZE {ml.TABLE}")

    @classmethod
    def tearDownClass(cls):
        cls.conn.execute(f"DROP SCHEMA {SCHEMA} CASCADE")
        cls.conn.close()

    def test_same_newest_instant_as_the_full_scan(self):
        paths = [A, B, C, D, "/f/7.jsonl"]
        got, excluded = ml.newest_drawers(self.conn, paths)
        oracle = {}
        for src, naive, aware in self.conn.execute(
                FULL_SCAN, {"naive": ml.NAIVE_RX, "aware": ml.AWARE_RX, "paths": paths}).fetchall():
            stamps = [t for t in (ml.instant(naive) if naive else None, ml.instant(aware) if aware else None) if t]
            if stamps:
                oracle[src] = max(stamps)
        self.assertEqual(got, oracle)
        self.assertEqual(got[B], ml.instant("2026-12-10T04:00:00-03:00"))     # the instant max, not the text max
        self.assertEqual(got[A], max(ml.instant("2026-12-10T08:00:00.5"), ml.instant("2026-12-10T05:00:00Z")))
        self.assertNotIn(C, got)
        self.assertNotIn(D, got)
        self.assertEqual(excluded, 3)  # "yesterday", "soon" and the space-separated one; a missing filed_at is not

    def test_the_plan_uses_both_partial_indexes_and_never_scans_the_table(self):
        plan = "\n".join(r[0] for r in self.conn.execute("EXPLAIN " + ml.SQL, {"paths": [A, B, C]}).fetchall())
        for name in ml.INDEXES:
            self.assertIn(name, plan)
        self.assertNotIn(f"Seq Scan on {ml.TABLE}", plan)

    def test_an_invalid_index_counts_as_missing(self):
        name = next(iter(ml.INDEXES))
        self.conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (name,))
        try:
            with self.assertRaises(ml.IndexesMissing):
                ml.newest_drawers(self.conn, [A])
        finally:
            self.conn.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = %s::regclass", (name,))


if __name__ == "__main__":
    unittest.main()
