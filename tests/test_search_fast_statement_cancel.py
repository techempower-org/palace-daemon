"""/search/fast: a statement postgres cancels at its cap is a 503 with Retry-After, not a 500.

The BM25 query runs under ``SET LOCAL statement_timeout = '5s'``. Right after a restart the daemon's own startup work
(the pending-mines drain, the room graph's first build) shares the database with the first searches, and one of them
ran past the cap. Postgres cancelled it and the route answered 500 ("GET /search/fast failed: QueryCanceled"). Nothing
inside the daemon had failed: the statement was refused for time, and the same search a few seconds later answered
200. So a cancelled statement is a 503 with Retry-After, which tells a caller "busy, try again" in the status itself.
Every other failure is still a 500, and the cap itself stays where it is: it is what keeps a stalled lookup from
holding the route's threads.

Callers are unchanged: the mempalace CLI reports any 5xx from /search/fast as an error and exits 2 (no retry, no
fallback), the auto-query hook fails open at its own 2 s deadline (before the 5 s cap), and the /search/hybrid
budget fallback turns any failure of this query into its own 504.

Run with::

    python -m unittest tests.test_search_fast_statement_cancel -v
"""
from __future__ import annotations

import os
import secrets
import sys
import types
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    import psycopg2
    import psycopg2.errors
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    HAVE_DEPS = True
except ImportError:  # pragma: no cover
    HAVE_DEPS = False

if HAVE_DEPS:
    import main


def _from_server(cls, message: str, sqlstate: str):
    """``cls`` as a server raises it: its ``diag.sqlstate`` is set."""
    server_cls = type(f"Server{cls.__name__}", (cls,), {"diag": types.SimpleNamespace(sqlstate=sqlstate)})
    return server_cls(message)


class _Cursor:
    """Accepts the ``SET LOCAL statement_timeout``; raises ``error`` on the BM25 lookup."""

    def __init__(self, error):
        self.error = error
        self.sql: list = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if "statement_timeout" not in sql and self.error is not None:
            raise self.error

    def fetchall(self):
        return []


class _Conn:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def cursor(self):
        return self._cursor

    def close(self):
        pass


@unittest.skipUnless(HAVE_DEPS, "fastapi and psycopg2 only")
class SearchFastStatementCancel(unittest.TestCase):
    def setUp(self):
        self.password = f"FAKE-{secrets.token_hex(8)}"
        self.dsn = f"postgresql://u:{self.password}@h/db"
        for p in (
            patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": self.dsn}),
            patch.object(main, "_check_auth", lambda *_a, **_k: None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def get(self, error):
        self.cur = _Cursor(error)
        with patch("psycopg2.connect", return_value=_Conn(self.cur)):
            response = TestClient(main.app).get("/search/fast", params={"q": "cold start", "limit": 3})
        self.assertNotIn(self.password, response.text)
        return response

    def cancelled(self):
        return _from_server(
            psycopg2.errors.QueryCanceled, "canceling statement due to statement timeout", "57014"
        )

    def test_a_statement_cancelled_at_its_cap_answers_503_with_retry_after(self):
        response = self.get(self.cancelled())
        self.assertEqual(response.status_code, 503, response.text)
        retry_after = response.headers.get("retry-after")
        self.assertIsNotNone(retry_after, "a 503 for a cancelled statement must say when to try again")
        self.assertTrue(retry_after.isdigit() and int(retry_after) > 0, retry_after)
        self.assertIn("QueryCanceled", response.json()["detail"])

    def test_the_cap_is_still_set_before_the_lookup(self):
        """The fix is the status, not a longer or missing cap: the 5 s cap still comes first."""
        self.get(self.cancelled())
        self.assertGreaterEqual(len(self.cur.sql), 2)
        self.assertIn("statement_timeout = '5s'", self.cur.sql[0])

    def test_any_other_driver_error_is_still_a_500(self):
        for error in (
            _from_server(psycopg2.errors.UndefinedTable, 'relation "mempalace_drawers" does not exist', "42P01"),
            psycopg2.OperationalError("server closed the connection unexpectedly"),
            RuntimeError("not a database error"),
        ):
            with self.subTest(error=type(error).__name__):
                response = self.get(error)
                self.assertEqual(response.status_code, 500, response.text)
                self.assertNotIn("retry-after", response.headers)

    def test_a_connect_failure_is_still_a_500(self):
        with patch("psycopg2.connect", side_effect=psycopg2.OperationalError(f"bad dsn {self.dsn}")):
            response = TestClient(main.app).get("/search/fast", params={"q": "cold start"})
        self.assertEqual(response.status_code, 500)
        self.assertNotIn(self.password, response.text)
        self.assertNotIn("retry-after", response.headers)

    def test_an_in_process_caller_gets_the_503_and_its_header(self):
        """search_routes' /search/hybrid fallback calls bm25_fast directly and reads the HTTPException."""
        import asyncio

        cur = _Cursor(self.cancelled())
        with patch("psycopg2.connect", return_value=_Conn(cur)):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(main.bm25_fast("cold start", 3, None))
        self.assertEqual(caught.exception.status_code, 503)
        self.assertIn("Retry-After", caught.exception.headers or {})


if __name__ == "__main__":
    unittest.main()
