"""mempalace_mined's pages, pinned against a real postgres (Flow c4d44b85, mempalace#620).

Needs a scratch postgres: set ``MINED_TEST_DSN`` to run; skipped otherwise. Everything happens in a throwaway schema
dropped afterwards, with mempalace's source_file lookup index (``((metadata->>'source_file'), id)``). It proves:

- walking every page with a small ``page_size`` gives exactly the full listing (every source once, the same counts and
  newest mtimes), including a source filed under two wings and a page boundary between them;
- a page's plan reads the source_file index under its LIMIT, with no sequential scan of the table, both for the first
  page and for a page after a cursor.
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import daemon_tools  # noqa: E402

DSN = os.environ.get("MINED_TEST_DSN")
SCHEMA = "mined_paging_test"


def _psycopg2():
    try:
        import psycopg2

        return psycopg2
    except ImportError:  # pragma: no cover
        return None


@unittest.skipUnless(DSN and _psycopg2(), "set MINED_TEST_DSN and install psycopg2")
class MinedPagesLive(unittest.TestCase):
    @classmethod
    def _connect(cls):
        import psycopg2

        return psycopg2.connect(DSN, options=f"-c search_path={SCHEMA}")

    @classmethod
    def setUpClass(cls):
        import psycopg2

        admin = psycopg2.connect(DSN)
        admin.autocommit = True
        with admin.cursor() as c:
            c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            c.execute(f"CREATE SCHEMA {SCHEMA}")
        admin.close()
        conn = cls._connect()
        conn.autocommit = True
        with conn.cursor() as c:
            c.execute("CREATE TABLE mempalace_drawers (id text PRIMARY KEY, wing text NOT NULL, metadata jsonb)")
            c.execute("CREATE INDEX mempalace_drawers_source_file_id_idx "
                      "ON mempalace_drawers ((metadata->>'source_file'), id)")
            # 3000 sources x 20 drawers in 3 wings; /shared is filed under two wings; drawers with no or a blank
            # source_file are skipped; one malformed mtime is ignored by max().
            c.execute("""
                INSERT INTO mempalace_drawers (id, wing, metadata)
                SELECT 'd' || s || '_' || k, 'wing_' || (s % 3),
                       jsonb_build_object('source_file', '/src/' || lpad(s::text, 5, '0') || '.md',
                                          'source_mtime', (1700000000 + s * 10 + k)::text)
                FROM generate_series(1, 3000) s, generate_series(1, 20) k""")
            c.execute("""
                INSERT INTO mempalace_drawers (id, wing, metadata) VALUES
                ('s1', 'wing_0', '{"source_file": "/shared", "source_mtime": "5"}'),
                ('s2', 'wing_1', '{"source_file": "/shared", "source_mtime": "9"}'),
                ('s3', 'wing_1', '{"source_file": "/shared", "source_mtime": "NaN"}'),
                ('n1', 'wing_2', '{"topic": "diary"}'),
                ('n2', 'wing_2', '{"source_file": ""}')""")
            c.execute("ANALYZE mempalace_drawers")
        conn.close()

    @classmethod
    def tearDownClass(cls):
        import psycopg2

        admin = psycopg2.connect(DSN)
        admin.autocommit = True
        with admin.cursor() as c:
            c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()

    def _mined(self, arguments):
        with patch.object(daemon_tools, "connect_postgres", side_effect=self._connect):
            return daemon_tools.fast_mcp_mined(arguments)

    @staticmethod
    def _flat(result):
        return sorted((wing, s["source_file"], s["drawer_count"], s["max_source_mtime"])
                      for wing, slot in result["sources_by_wing"].items() for s in slot["sources"])

    def test_every_page_together_is_the_full_listing(self):
        full = self._flat(self._mined({"limit": 0}))
        self.assertEqual(len(full), 3002)  # 3000 sources + /shared in two wings
        got, after, pages = [], None, 0
        while True:
            args = {"page_size": 7} | ({"after": after} if after else {})
            result = self._mined(args)
            got += self._flat(result)
            pages += 1
            after = result["page"]["next_after"]
            if after is None:
                break
            self.assertLess(pages, 1000)
        self.assertEqual(sorted(got), full)
        self.assertEqual(len(got), len(set(got)))
        self.assertIn(("wing_1", "/shared", 2, 9.0), full)

    def test_the_wing_filter_pages_one_wing(self):
        full = self._flat(self._mined({"wing": "wing_1"}))
        got, after = [], None
        while True:
            result = self._mined({"page_size": 50, "wing": "wing_1"} | ({"after": after} if after else {}))
            got += self._flat(result)
            after = result["page"]["next_after"]
            if after is None:
                break
        self.assertEqual(sorted(got), full)

    def test_a_page_reads_the_source_file_index_with_no_sequential_scan(self):
        conn = self._connect()
        try:
            with conn.cursor() as c:
                for after in (None, ["/src/01500.md", "wing_0"]):
                    with self.subTest(after=after):
                        sql, params = daemon_tools.mined_sql(None, 100, after)
                        c.execute("EXPLAIN " + sql, params)
                        plan = "\n".join(r[0] for r in c.fetchall())
                        self.assertIn("mempalace_drawers_source_file_id_idx", plan, plan)
                        self.assertIn("Limit", plan, plan)
                        self.assertNotIn("Seq Scan", plan, plan)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
