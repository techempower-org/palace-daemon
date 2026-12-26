"""CHECK palace-mine-lag's indexed lookup, pinned against a real postgres.

Needs a scratch postgres: set ``MINE_LAG_TEST_DSN`` to run; skipped otherwise. Everything happens in a throwaway
schema that is dropped afterwards; the indexes are made by the real builder (mine_lag_build_indexes.build). On a
mixed set of ``filed_at`` values (naive ISO with several fractional precisions, offset ISO whose text order differs
from their instant order, values of neither shape, JSON null, none at all, a path made mostly of offset stamps), it
proves:

- the same newest value per path as the full-scan form it replaced, under standard_conforming_strings on and off,
  and with generic and custom plans;
- stamps of neither shape are counted, never read as a time;
- the plan uses both partial indexes and has no sequential scan of the table, under each of those settings;
- the check runs the lookup only when both indexes are built and valid; the builder reports whether the plan is the
  indexed lookup (exact names, a backward probe keyed on source_file), and never suggests dropping what is not its own.
"""

from __future__ import annotations

import io
import os
import sys
import unittest
import unittest.mock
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

    def test_the_check_plan_is_the_indexed_lookup_under_each_setting(self):
        for what, settings in self.SETTINGS.items():
            with self.subTest(what), self._connect(*settings) as conn:
                plan = conn.execute("EXPLAIN (FORMAT JSON) " + ml.SQL, {"paths": [A, B, C]}).fetchone()[0]
                self.assertIsNone(ml.plan_problem(plan), plan)

    def test_a_real_cancel_is_counted_and_the_next_lookup_on_the_same_connection_succeeds(self):
        """pd#446 r1 #6 (Flow f4619207): the real driver cancels pg_sleep past a 100 ms statement_timeout, the check
        counts it as the statement timeout's, and the next lookup on that autocommit connection still works."""
        conn = self._connect()
        first = {"done": False}

        class SleepFirst:
            def execute(self, sql, params=None):
                if params and "paths" in params and not first["done"]:
                    first["done"] = True
                    return conn.execute("SELECT pg_sleep(2)")  # past the 100 ms timeout: the driver cancels it
                return conn.execute(sql, params)

        with unittest.mock.patch.object(ml, "QUERY_TIMEOUT_S", 0.1):
            got = ml.lookup_each(SleepFirst(), [A, E])
            # the line names the timeout in force, which is read when it is written: inside the patch
            self.assertEqual(ml._lookups_counted(got, 2), "1 of 2 lookups cancelled at 0.1 s (not retried)")
        self.assertEqual((got.cancelled, got.timed_out), ([A], 1))
        self.assertEqual(got.not_run, [])
        self.assertIn(E, got.newest)  # the next lookup, same connection, ran and found its drawer
        conn.close()

    def test_an_invalid_index_counts_as_not_built_so_the_lookup_never_runs(self):
        name = ml.NAIVE_IDX
        self.conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (name,))
        try:
            with self.assertRaises(ml.IndexesMissing):
                ml.newest_drawers(self.conn, [A])
        finally:
            self.conn.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = %s::regclass", (name,))
        ml.newest_drawers(self.conn, [A])  # and back to normal

    def test_the_builder_leaves_valid_indexes_and_stops_on_an_invalid_one(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(bi.build(self.conn, 600, 30), 0)
        self.assertEqual(buf.getvalue().count("present and valid; left as it is"), 2)
        self.assertIn("the check's plan: indexed lookup, both indexes", buf.getvalue())
        name = ml.OTHER_IDX
        self.conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (name,))
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(bi.build(self.conn, 600, 30), 1)
            out = buf.getvalue()
            self.assertIn(f"{SCHEMA}.{name}: exists on the table but is invalid. Run DROP INDEX CONCURRENTLY "
                          f"{SCHEMA}.{name};", out)
            self.assertNotIn("ANALYZE", out)
        finally:
            self.conn.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = %s::regclass", (name,))
            self.conn.execute("RESET statement_timeout")
            self.conn.execute("RESET lock_timeout")


@unittest.skipUnless(DSN and _psycopg(), "set MINE_LAG_TEST_DSN and install psycopg")
class WrongIndexesAreNeverUsed(unittest.TestCase):
    """Each test gets its own schemas (a table with enough rows for real plans), so every build starts from nothing."""

    def setUp(self):
        import psycopg
        from psycopg.types.json import Jsonb

        self.main = f"mlb_main_{os.getpid()}"
        self.shadow = f"mlb_shadow_{os.getpid()}"
        self.admin = psycopg.connect(DSN, autocommit=True)
        for s in (self.main, self.shadow):
            self.admin.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
            self.admin.execute(f"CREATE SCHEMA {s}")
        self.admin.execute(f"CREATE TABLE {self.main}.{ml.TABLE} (id text PRIMARY KEY, metadata jsonb)")
        with self.admin.cursor() as cur:
            cur.executemany(f"INSERT INTO {self.main}.{ml.TABLE} VALUES (%s, %s)",
                            [(f"r{f}-{i}", Jsonb({"source_file": f"/f/{f}",
                                                  "filed_at": f"2026-12-0{1 + i % 9}T00:00:{i % 60:02d}"}))
                             for f in range(200) for i in range(50)])
        self.conn = psycopg.connect(DSN, autocommit=True)
        self.conn.execute(f"SET search_path = {self.main}")

    def tearDown(self):
        self.conn.close()
        for s in (self.main, self.shadow):
            self.admin.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
        self.admin.close()

    def _build(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bi.build(self.conn, 600, 30)
        self.conn.execute("RESET statement_timeout")
        self.conn.execute("RESET lock_timeout")
        return rc, buf.getvalue()

    def test_a_same_named_index_of_another_definition_is_left_and_the_builders_plan_report_says_so(self):
        self.admin.execute(f"CREATE INDEX {ml.NAIVE_IDX} ON {self.main}.{ml.TABLE} ((metadata->>'source_file'))")
        rc, out = self._build()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"{self.main}.{ml.NAIVE_IDX}: present and valid; left as it is", out)
        self.assertIn(f"the check's plan is NOT the indexed lookup: no backward scan of {ml.NAIVE_IDX}", out)

    def test_outside_the_threat_model_a_wrong_index_still_gives_right_answers_under_the_timeout(self):
        # an index replaced by another author (out of scope: see the docstring) costs time, never correctness
        rc, out = self._build()
        self.assertEqual(rc, 0, out)
        before = ml.newest_drawers(self.conn, ["/f/1", "/f/2"])
        self.admin.execute(f"DROP INDEX {self.main}.{ml.NAIVE_IDX}")
        self.admin.execute(f"CREATE INDEX {ml.NAIVE_IDX} ON {self.main}.{ml.TABLE} ((metadata->>'source_file'))")
        self.conn.execute(f"SET statement_timeout = '{ml.QUERY_TIMEOUT_S}s'")
        self.assertEqual(ml.newest_drawers(self.conn, ["/f/1", "/f/2"]), before)
        self.conn.execute("RESET statement_timeout")

    def test_a_name_taken_on_another_table_stops_with_no_drop_suggested(self):
        self.admin.execute(f"CREATE TABLE {self.main}.other_t (metadata jsonb)")
        self.admin.execute(f"CREATE INDEX {ml.NAIVE_IDX} ON {self.main}.other_t ((metadata->>'x'))")
        rc, out = self._build()
        self.assertEqual(rc, 1)
        self.assertIn(f"{self.main}.{ml.NAIVE_IDX}: the name is taken by another object", out)
        self.assertNotIn("DROP INDEX", out)

    def test_an_index_that_appears_after_the_preflight_makes_the_build_fail_with_no_drop_of_it(self):
        real_state = bi._state
        seen = []

        def blind_once(conn, qtable, qname):
            if qname.endswith(ml.NAIVE_IDX) and not seen:
                seen.append(1)
                self.admin.execute(f"CREATE INDEX {ml.NAIVE_IDX} ON {self.main}.{ml.TABLE} ((metadata->>'source_file'))")
                return False, False, False
            return real_state(conn, qtable, qname)

        with unittest.mock.patch.object(bi, "_state", blind_once):
            rc, out = self._build()
        self.assertEqual(rc, 1)
        self.assertIn(f"the build failed for {self.main}.{ml.NAIVE_IDX} (", out)
        self.assertNotIn("DROP INDEX", out)  # the index there is valid and not ours to drop
        with self.assertRaises(ml.IndexesMissing):
            ml.newest_drawers(self.conn, ["/f/1"])

    def test_names_are_qualified_so_a_shadow_schema_is_never_touched(self):
        self.admin.execute(f"CREATE TABLE {self.shadow}.other_t (metadata jsonb)")
        self.admin.execute(f"CREATE INDEX {ml.NAIVE_IDX} ON {self.shadow}.other_t ((metadata->>'x'))")
        self.conn.execute(f"SET search_path = {self.shadow}, {self.main}")
        rc, out = self._build()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{self.main}.{ml.NAIVE_IDX}: built in", out)
        n = self.admin.execute("SELECT count(*) FROM pg_index WHERE indexrelid = %s::regclass AND indrelid = %s::regclass",
                               (f"{self.shadow}.{ml.NAIVE_IDX}", f"{self.shadow}.other_t")).fetchone()[0]
        self.assertEqual(n, 1)  # the shadow index is still there, on its own table

    def test_dry_run_prints_only_the_ddl(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(bi.main(["--dry-run"]), 0)
        out = buf.getvalue()
        self.assertNotIn("COMMENT", out)
        self.assertNotIn("IF NOT EXISTS", out)
        self.assertEqual(out.count("CREATE INDEX CONCURRENTLY "), 2)


if __name__ == "__main__":
    unittest.main()
