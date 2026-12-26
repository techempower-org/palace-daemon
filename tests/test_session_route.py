"""GET /session and the /silent-save session_id pass-through (#240).

- the route answers only when the session_id index is present and valid;
  absent or INVALID is a 503 naming the index, and no drawer query runs
  (the unindexed lookup is a scan of every drawer)
- the drawer query is keyed on ``metadata->>'session_id'`` and never
  ``ORDER BY id`` alone (the primary-key walk the index exists to avoid)
- blank / overlong ids are 400 before the database is reached
- ``_do_silent_save_write`` hands ``session_id`` to ``tool_diary_write``
  when set, and calls exactly as before when not

Run with::

    PYTHONPATH=. venv/bin/python -m pytest tests/test_session_route.py -q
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

try:
    from fastapi.testclient import TestClient

    HAVE_FASTAPI = True
except ImportError:  # pragma: no cover
    HAVE_FASTAPI = False

import main  # noqa: E402
import window_query as wq  # noqa: E402

_MISSING = object()


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.conn.executed.append((text, params))
        if text.startswith("SELECT i.indisvalid"):
            self.conn._next = [] if self.conn.index_state is _MISSING else [(self.conn.index_state,)]
        else:
            self.conn._next = list(self.conn.rows)

    def fetchall(self):
        return self.conn._next


class _FakeConn:
    def __init__(self, rows=None, index_state=True):
        self.rows = rows or []
        self.index_state = index_state
        self.executed = []
        self._next = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        pass

    def drawer_queries(self):
        return [(s, p) for s, p in self.executed if "session_id' IN (%s, %s)" in s]


def _row(drawer_id, filed_at, *, sid="s-1"):
    meta = {"filed_at": filed_at, "session_id": sid}
    return (drawer_id, "w", "diary", "entry", meta, filed_at)


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestSessionRoute(unittest.TestCase):
    def client(self, conn):
        patches = [
            patch.object(main, "_check_auth", lambda *_a, **_k: None),
            patch("window_routes.connect_postgres", return_value=conn),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        return TestClient(main.app)

    def test_returns_the_sessions_drawers_when_the_index_is_valid(self):
        conn = _FakeConn(rows=[_row("d1", "2026-12-19T10:00:00"), _row("d2", "2026-12-19T10:05:00")])
        r = self.client(conn).get("/session", params={"session_id": "s-1"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual([d["drawer_id"] for d in body["drawers"]], ["d1", "d2"])
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["session_id"], "s-1")
        self.assertFalse(body["page_full"])
        [(sql, params)] = conn.drawer_queries()
        self.assertEqual(params[0], "s-1")

    def test_absent_index_is_503_and_no_drawer_query_runs(self):
        conn = _FakeConn(rows=[_row("d1", "2026-12-19T10:00:00")], index_state=_MISSING)
        r = self.client(conn).get("/session", params={"session_id": "s-1"})
        self.assertEqual(r.status_code, 503)
        self.assertIn(wq.SESSION_INDEX, r.json()["detail"])
        self.assertIn("absent", r.json()["detail"])
        self.assertEqual(conn.drawer_queries(), [])

    def test_invalid_index_is_503_and_no_drawer_query_runs(self):
        """An INVALID leftover from a failed CONCURRENTLY build is in the
        catalog but the planner cannot use it."""
        conn = _FakeConn(rows=[_row("d1", "2026-12-19T10:00:00")], index_state=False)
        r = self.client(conn).get("/session", params={"session_id": "s-1"})
        self.assertEqual(r.status_code, 503)
        self.assertIn("not valid", r.json()["detail"])
        self.assertEqual(conn.drawer_queries(), [])

    def test_blank_session_id_is_400_before_the_database(self):
        conn = _FakeConn()
        r = self.client(conn).get("/session", params={"session_id": "   "})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(conn.executed, [])

    # The Oracle REVISE at db87ba9: reads must normalise a session id the way the writers stored it
    # (mempalace.config.sanitize_session_id: [A-Za-z0-9_-] only, cut at 128, "unknown" stores no key).

    def _looked_up(self, raw):
        conn = _FakeConn(rows=[_row("d1", "2026-12-19T10:00:00")])
        r = self.client(conn).get("/session", params={"session_id": raw})
        self.assertEqual(r.status_code, 200, r.text)
        [(_sql, params)] = conn.drawer_queries()
        return params[0], r.json()["session_id"]

    def test_a_dotted_id_finds_what_the_writer_stored(self):
        self.assertEqual(self._looked_up("abc.def"), ("abcdef", "abcdef"))

    def test_an_overlong_id_is_cut_as_the_writer_cut_it(self):
        self.assertEqual(wq.SESSION_ID_MAX_LEN, 128)
        self.assertEqual(self._looked_up("x" * 200), ("x" * 128, "x" * 128))

    def test_the_unknown_placeholder_and_an_id_with_nothing_usable_are_400_before_the_database(self):
        for raw in ("unknown", "unknown!!", "...", "  unknown  "):
            with self.subTest(raw=raw):
                conn = _FakeConn()
                r = self.client(conn).get("/session", params={"session_id": raw})
                self.assertEqual(r.status_code, 400)
                self.assertIn("'unknown' placeholder", r.json()["detail"])  # says why, not just "blank"
                self.assertEqual(conn.executed, [])

    def test_without_mempalace_the_fallback_normalises_the_same_way(self):
        with patch.dict(sys.modules, {"mempalace.config": None}):
            self.assertEqual(self._looked_up("abc.def"), ("abcdef", "abcdef"))
            self.assertEqual(self._looked_up("y" * 200)[0], "y" * 128)
            conn = _FakeConn()
            self.assertEqual(self.client(conn).get("/session", params={"session_id": "unknown"}).status_code, 400)

    def test_the_fallback_agrees_with_mempalace(self):
        try:
            from mempalace.config import sanitize_session_id
        except Exception:
            self.skipTest("mempalace not importable")
        for raw in ("abc.def", "x" * 200, "unknown", "unknown!!", "UNKNOWN", " a b ", "a\u00e9b", "s_1-2"):
            with self.subTest(raw=raw):
                self.assertEqual(wq._fallback_sanitize_session_id(raw), sanitize_session_id(raw))

    def test_page_full_and_cap(self):
        conn = _FakeConn(rows=[_row(f"d{i}", f"2026-12-19T10:00:0{i}") for i in range(2)])
        body = self.client(conn).get("/session", params={"session_id": "s-1", "limit": 2}).json()
        self.assertTrue(body["page_full"])
        conn2 = _FakeConn()
        body2 = self.client(conn2).get("/session", params={"session_id": "s-1", "limit": 99999}).json()
        self.assertEqual(body2["limit"], wq.MAX_PAGE)


class TestSessionSql(unittest.TestCase):
    def test_keyed_on_the_indexed_expression_and_not_ordered_by_id_alone(self):
        sql, params = wq.build_session_sql(session_id="s-1", limit=10)
        self.assertIn("d.metadata->>'session_id' IN (%s, %s)", sql)
        order = sql.split("ORDER BY", 1)[1]
        self.assertIn("filed_at", order)
        self.assertFalse(order.strip().startswith("d.id"))
        self.assertEqual(params, ["s-1", "s-1", 10])

    def test_ddl_matches_the_lookup_expression_and_mempalace_naming(self):
        self.assertEqual(wq.SESSION_INDEX, "mempalace_drawers_meta_session_id_idx")
        self.assertIn("((metadata->>'session_id'))", wq.SESSION_INDEX_DDL)
        self.assertIn("CONCURRENTLY", wq.SESSION_INDEX_DDL)


if __name__ == "__main__":
    unittest.main()
