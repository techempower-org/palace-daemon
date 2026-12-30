"""GET /session after Oracle round 1 on pd#422, one test per finding.

- L1: /session is behind the API key: no key or a wrong key is a 401 and no SQL runs (as /window and /source).
- L2: some writers store the session id RAW (the session-mode miner, the sweeper, the opencode/warp/hermes adapters),
  others sanitised: the lookup asks for both, so a dotted or overlong id stored raw is found.
- L4: the index check is the SQL that reads ``indisready`` and ties the index to the drawers table.
"""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import main
import window_query as wq
from tests.test_session_route import HAVE_FASTAPI, _FakeConn, _row

if HAVE_FASTAPI:
    from fastapi.testclient import TestClient

_KEY = "fake-key-built-for-the-test"


def _session_queries(conn):
    return [(s, p) for s, p in conn.executed if "metadata->>'session_id'" in s]


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestL1SessionNeedsTheKey(unittest.TestCase):
    def test_no_key_and_a_wrong_key_are_401_and_run_no_sql(self):
        conn = _FakeConn(rows=[_row("d1", "2026-12-19T10:00:00")])
        with patch.dict(os.environ, {"PALACE_API_KEY": _KEY}), \
                patch("window_routes.connect_postgres", return_value=conn):
            client = TestClient(main.app)
            for headers in ({}, {"x-api-key": "not-the-key"}):
                with self.subTest(headers=headers):
                    r = client.get("/session", params={"session_id": "s-1"}, headers=headers)
                    self.assertEqual(r.status_code, 401, r.text)
            self.assertEqual(conn.executed, [])
            r = client.get("/session", params={"session_id": "s-1"}, headers={"x-api-key": _KEY})
            self.assertEqual(r.status_code, 200, r.text)  # the control: the right key reaches the database


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestL2RawAndSanitised(unittest.TestCase):
    def _params(self, raw):
        conn = _FakeConn(rows=[_row("d1", "2026-12-19T10:00:00")])
        with patch.object(main, "_check_auth", lambda *_a, **_k: None), \
                patch("window_routes.connect_postgres", return_value=conn):
            r = TestClient(main.app).get("/session", params={"session_id": raw})
        self.assertEqual(r.status_code, 200, r.text)
        [(sql, params)] = _session_queries(conn)
        return sql, params

    def test_a_dotted_id_stored_raw_is_asked_for_too(self):
        sql, params = self._params("rollout-2026-12-01T10:00:00")
        self.assertIn("metadata->>'session_id' IN (%s, %s)", sql)
        self.assertEqual(params[:2], ["rollout-2026-12-01T100000", "rollout-2026-12-01T10:00:00"])

    def test_an_overlong_id_stored_raw_is_asked_for_whole(self):
        raw = "z" * 140
        _sql, params = self._params(raw)
        self.assertEqual(params[:2], ["z" * 128, raw])

    def test_the_raw_id_is_stripped(self):
        _sql, params = self._params("  s-1  ")
        self.assertEqual(params[:2], ["s-1", "s-1"])

    def test_a_raw_id_past_the_bound_is_400_before_the_database(self):
        conn = _FakeConn()
        with patch.object(main, "_check_auth", lambda *_a, **_k: None), \
                patch("window_routes.connect_postgres", return_value=conn):
            r = TestClient(main.app).get("/session", params={"session_id": "q" * (wq.RAW_SESSION_ID_MAX_LEN + 1)})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(conn.executed, [])


class TestL2TheBuilderGuardsTheRawId(unittest.TestCase):
    def test_a_blank_or_overlong_raw_id_is_refused_by_the_builder_too(self):
        for raw in ("   ", "q" * (wq.RAW_SESSION_ID_MAX_LEN + 1)):
            with self.subTest(n=len(raw)), self.assertRaises(ValueError):
                wq.build_session_sql(session_id="s-1", raw_session_id=raw)


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestL4TheIndexCheckSql(unittest.TestCase):
    def test_the_state_query_reads_indisready_and_ties_the_index_to_the_table(self):
        conn = _FakeConn(rows=[])
        with patch.object(main, "_check_auth", lambda *_a, **_k: None), \
                patch("window_routes.connect_postgres", return_value=conn):
            TestClient(main.app).get("/session", params={"session_id": "s-1"})
        [(sql, params)] = [(s, p) for s, p in conn.executed if "pg_index" in s]
        self.assertIn("i.indisvalid AND i.indisready", sql)
        self.assertIn("i.indexrelid = to_regclass(%s)", sql)
        self.assertIn("i.indrelid = to_regclass(%s)", sql)
        self.assertEqual(params, [wq.SESSION_INDEX, wq.TABLE])


if __name__ == "__main__":
    unittest.main()
