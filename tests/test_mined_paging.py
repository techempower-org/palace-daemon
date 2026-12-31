"""mempalace_mined: ``limit: 0`` means all, and ``page_size`` / ``after`` page the sources (Flow c4d44b85, mempalace#620).

The CLI documents ``--limit 0`` as "show all" but the tool refused 0. And ``limit`` never bounded the query: the
whole ``GROUP BY wing, source_file`` ran under a 10 s statement timeout and the per-wing cut came after, so on a large
palace every call timed out. A page is a keyset slice ordered by ``(source_file, wing)``, which the source_file lookup
index serves (live proof: tests/test_mined_paging_live.py). Fakes only here.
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

import main  # noqa: E402
import daemon_tools  # noqa: E402
import postgres  # noqa: E402
from tests.test_daemon_native_tools import _FakeConn, _FakeCursor  # noqa: E402

ROWS = [("w", f"/f{i}.txt", 1, None) for i in range(5)] + [("v", "/g.txt", 2, 7.0)]


def _run(arguments, rows=ROWS):
    cur = _FakeCursor([("FROM mempalace_drawers", list(rows))])
    with patch.object(postgres, "postgres_dsn", return_value="x"), \
            patch("psycopg2.connect", return_value=_FakeConn(cur)):
        result = main._fast_mcp_mined(arguments)
    sql = [e for e in cur.executed if "FROM mempalace_drawers" in e[0]]
    return result, sql


class LimitZeroMeansAll(unittest.TestCase):
    def test_limit_zero_lists_every_source_untruncated(self):
        result, _ = _run({"limit": 0})
        self.assertEqual(len(result["sources_by_wing"]["w"]["sources"]), 5)
        self.assertFalse(result["sources_by_wing"]["w"]["truncated"])
        self.assertEqual(result["total_sources"], 6)

    def test_a_negative_limit_is_refused_and_names_zero(self):
        with self.assertRaises(main._DaemonToolError) as cm:
            main._fast_mcp_mined({"limit": -1})
        self.assertEqual(cm.exception.code, main._RPC_INVALID_PARAMS)
        self.assertIn("0", str(cm.exception))

    def test_a_positive_limit_still_truncates_per_wing(self):
        result, _ = _run({"limit": 2})
        self.assertEqual(len(result["sources_by_wing"]["w"]["sources"]), 2)
        self.assertTrue(result["sources_by_wing"]["w"]["truncated"])


class Paging(unittest.TestCase):
    def test_a_page_is_ordered_by_source_then_wing_and_limited_in_sql(self):
        _, sql = _run({"page_size": 6})
        text, params = sql[0]
        self.assertIn("ORDER BY metadata->>'source_file', wing", text)
        self.assertIn("LIMIT %s", text)
        self.assertEqual(params[-1], 6)

    def test_a_full_page_names_where_the_next_one_starts(self):
        rows = [("w", "/a", 1, None), ("v", "/b", 1, None), ("w", "/b", 1, None)]
        result, _ = _run({"page_size": 3}, rows)
        self.assertEqual(result["page"], {"size": 3, "returned": 3, "next_after": ["/b", "w"]})

    def test_a_short_page_is_the_last(self):
        rows = [("w", "/a", 1, None)]
        result, _ = _run({"page_size": 3}, rows)
        self.assertEqual(result["page"], {"size": 3, "returned": 1, "next_after": None})

    def test_after_starts_strictly_past_the_cursor(self):
        _, sql = _run({"page_size": 3, "after": ["/b", "w"]})
        text, params = sql[0]
        self.assertIn("metadata->>'source_file' >= %s", text)  # the index bound
        self.assertIn("(metadata->>'source_file' > %s OR wing > %s)", text)
        self.assertEqual(params, ["/b", "/b", "w", 3])

    def test_the_wing_filter_applies_to_pages(self):
        _, sql = _run({"page_size": 3, "wing": "w", "after": ["/b", "w"]})
        text, params = sql[0]
        self.assertIn("AND wing = %s", text)
        self.assertEqual(params, ["w", "/b", "/b", "w", 3])

    def test_without_page_size_the_query_is_unchanged(self):
        result, sql = _run({})
        self.assertNotIn("LIMIT", sql[0][0])
        self.assertNotIn("page", result)

    def test_bad_paging_arguments_are_refused(self):
        for args in ({"page_size": 0}, {"page_size": -3}, {"page_size": "ten"}, {"page_size": True},
                     {"page_size": daemon_tools.MINED_PAGE_MAX + 1},
                     {"after": ["/a", "w"]},  # after without page_size
                     {"page_size": 3, "limit": 2},  # a per-wing cut means nothing on a page
                     {"page_size": 3, "after": "/a"}, {"page_size": 3, "after": ["/a"]},
                     {"page_size": 3, "after": ["/a", 4]}, {"page_size": 3, "after": [None, "w"]}):
            with self.subTest(args=args):
                with self.assertRaises(main._DaemonToolError) as cm:
                    main._fast_mcp_mined(args)
                self.assertEqual(cm.exception.code, main._RPC_INVALID_PARAMS)

    def test_the_schema_declares_the_paging_arguments(self):
        tool = next(t for t in daemon_tools.DAEMON_NATIVE_TOOL_DESCRIPTORS if t["name"] == "mempalace_mined")
        props = tool["inputSchema"]["properties"]
        self.assertIn("page_size", props)
        self.assertIn("after", props)
        self.assertIn("0", props["limit"]["description"])


if __name__ == "__main__":
    unittest.main()
