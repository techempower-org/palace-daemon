"""CHECK palace-mine-lag's indexed lookup, pinned against a real postgres.

Needs a scratch postgres: set ``MINE_LAG_TEST_DSN`` to run; skipped otherwise. Everything happens in a throwaway
schema that is dropped afterwards; the indexes are made by the real builder (mine_lag_build_indexes.build). On a
mixed set of ``filed_at`` values (naive ISO with several fractional precisions, offset ISO whose text order differs
from their instant order, values of neither shape, JSON null, none at all, a path made mostly of offset stamps), it
proves:

- the same newest value per path as the full-scan form it replaced, under standard_conforming_strings on and off,
  and with generic and custom plans;
- stamps of neither shape are counted, never read as a time;
- the plan uses both partial indexes and never scans the table, under each of those settings;
- an index that is invalid, or untagged, counts as missing; the builder skips a usable one and stops on a bad one.
"""

from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "checks"))
import mine_lag as ml  # noqa: E402
import mine_lag_build_indexes as bi  # noqa: E402

DSN = os.environ.get("MINE_LAG_TEST_DSN")
SCHEMA = f"minelag_test_{os.getpid()}"
# the query this replaced: every drawer of every path, grouped (kept here only as the oracle)
FULL_SCAN = (
    "SELECT metadata->>'source_file',"
    " max(metadata->>'filed_at') FILTER (WHERE metadata->>'filed_at' ~ %(naive)s),"
    " max((metadata->>'filed_at')::timestamptz) FILTER (WHERE metadata->>'filed_at' ~ %(aware)s)"
    " FROM mempalace_drawers WHERE metadata->>'source_file' = ANY(%(paths)s) GROUP BY 1"
)
A, B, C, D, E, F, G = (f"/t/{x}.jsonl" for x in "abcdefg")
NULL = object()  # an explicit JSON null filed_at
STAMPS = {
    A: ["2026-12-10T08:00:00", "2026-12-10T08:00:00.5", "2026-12-09T23:59:59.999999", "2026-12-10T05:00:00Z",
        "yesterday", None],
    # text order puts +05:00 last; as instants the -03:00 one (07:00Z) is the later
    B: ["2026-12-10T10:00:00+05:00", "2026-12-10T04:00:00-03:00", "2026-12-01T00:00:00+0000"],
    C: ["soon", "2026-12-10 08:00:00"],
    # naive only, several fractional precisions (text-max semantics, as before)
    E: ["2026-12-10T08:00:00.1", "2026-12-10T08:00:00.10", "2026-12-10T08:00:00.09", "2026-12-10T08:00:00"],
    F: [NULL, "2026-12-08T08:00:00"],
    # skewed: a path made mostly of offset stamps
    G: [f"2026-11-{1 + i % 28:02d}T{i % 24:02d}:00:00+01:00" for i in range(300)] + ["2026-11-02T00:00:00"],
}
PATHS = [A, B, C, D, E, F, G, "/f/7.jsonl"]


def _psycopg():
    try:
        import psycopg
        return psycopg
    except ImportError:  # pragma: no cover
        return None


@unittest.skipUnless(DSN and _psycopg(), "set MINE_LAG_TEST_DSN and install psycopg")
class IndexedLookup(unittest.TestCase):
    @classmethod
    def _connect(cls, *settings):
        import psycopg

        c = psycopg.connect(DSN, autocommit=True)
        c.execute(f"SET search_path = {SCHEMA}")
        for s in settings:
            c.execute(s)
        return c

    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg.types.json import Jsonb

        admin = psycopg.connect(DSN, autocommit=True)
        admin.execute(f"CREATE SCHEMA {SCHEMA}")
        admin.close()
        cls.conn = cls._connect()
        c = cls.conn
        c.execute(f"CREATE TABLE {ml.TABLE} (id text PRIMARY KEY, metadata jsonb)")
        rows = []
        for path, stamps in STAMPS.items():
            for i, s in enumerate(stamps):
                meta = {"source_file": path}
                if s is NULL:
                    meta["filed_at"] = None
                elif s is not None:
                    meta["filed_at"] = s
                rows.append((f"{path}#{i}", Jsonb(meta)))
        # filler: 400 other files x 50 naive drawers, so a seq scan is never the cheap plan
        for f in range(400):
            for i in range(50):
                rows.append((f"/f/{f}#{i}", Jsonb({"source_file": f"/f/{f}.jsonl",
                                                    "filed_at": f"2026-11-{1 + i % 28:02d}T12:00:{i % 60:02d}"})))
        with c.cursor() as cur:
            cur.executemany(f"INSERT INTO {ml.TABLE} VALUES (%s, %s)", rows)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bi.build(c, 600, 30)
        assert rc == 0, buf.getvalue()
        c.execute("RESET statement_timeout")
        c.execute("RESET lock_timeout")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        import psycopg

        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f"DROP SCHEMA {SCHEMA} CASCADE")

    def _oracle(self, conn):
        out = {}
        for src, naive, aware in conn.execute(
                FULL_SCAN, {"naive": ml.NAIVE_RX, "aware": ml.AWARE_RX, "paths": PATHS}).fetchall():
            stamps = [t for t in (ml.instant(naive) if naive else None, ml.instant(aware) if aware else None) if t]
            if stamps:
                out[src] = max(stamps)
        return out

    SETTINGS = {
        "defaults": (),
        "standard_conforming_strings off": ("SET standard_conforming_strings = off",),
        "generic plans": ("SET plan_cache_mode = force_generic_plan",),
        "custom plans": ("SET plan_cache_mode = force_custom_plan",),
    }

    def test_same_newest_instant_as_the_full_scan_under_each_setting(self):
        for what, settings in self.SETTINGS.items():
            with self.subTest(what), self._connect(*settings) as conn:
                for _ in range(6):  # past the plan cache's five custom plans
                    got, excluded = ml.newest_drawers(conn, PATHS)
                self.assertEqual(got, self._oracle(conn))
                self.assertEqual(got[B], ml.instant("2026-12-10T04:00:00-03:00"))   # instant max, not text max
                self.assertEqual(got[A], max(ml.instant("2026-12-10T08:00:00.5"), ml.instant("2026-12-10T05:00:00Z")))
                self.assertEqual(got[E], ml.instant("2026-12-10T08:00:00.10"))      # text max, as the old query
                self.assertEqual(got[F], ml.instant("2026-12-08T08:00:00"))         # a JSON null is ignored
                self.assertEqual(got[G], max(ml.instant(s) for s in STAMPS[G]))
                self.assertNotIn(C, got)
                self.assertNotIn(D, got)
                self.assertEqual(excluded, 3)  # "yesterday", "soon", the space-separated one; null and absent are not

    def test_the_plan_uses_both_partial_indexes_and_never_scans_the_table(self):
        for what, settings in self.SETTINGS.items():
            with self.subTest(what), self._connect(*settings) as conn:
                plan = "\n".join(r[0] for r in conn.execute("EXPLAIN " + ml.SQL, {"paths": [A, B, C]}).fetchall())
                for name in ml.INDEXES:
                    self.assertIn(name, plan)
                self.assertNotIn(f"Seq Scan on {ml.TABLE}", plan)

    def test_an_invalid_or_untagged_index_counts_as_missing(self):
        name = next(iter(ml.INDEXES))
        self.conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (name,))
        try:
            with self.assertRaises(ml.IndexesMissing):
                ml.newest_drawers(self.conn, [A])
        finally:
            self.conn.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = %s::regclass", (name,))
        self.conn.execute(f"COMMENT ON INDEX {name} IS NULL")
        try:
            with self.assertRaises(ml.IndexesMissing):
                ml.newest_drawers(self.conn, [A])
        finally:
            self.conn.execute(f"COMMENT ON INDEX {name} IS {ml._lit(ml.INDEX_TAGS[name])}")
        self.assertEqual(ml.usable_indexes(self.conn), set(ml.INDEXES))

    def test_the_builder_skips_usable_indexes_and_stops_on_a_bad_one(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(bi.build(self.conn, 600, 30), 0)
        self.assertEqual(buf.getvalue().count("already built and tagged; skipped"), 2)
        name = list(ml.INDEXES)[1]
        self.conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (name,))
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(bi.build(self.conn, 600, 30), 1)
            out = buf.getvalue()
            self.assertIn(f"{name}: exists but invalid or not ready. Run DROP INDEX CONCURRENTLY {name};", out)
            self.assertNotIn("ANALYZE", out)
            self.assertNotIn("built and tagged in", out)
        finally:
            self.conn.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = %s::regclass", (name,))
            self.conn.execute("RESET statement_timeout")
            self.conn.execute("RESET lock_timeout")


if __name__ == "__main__":
    unittest.main()
