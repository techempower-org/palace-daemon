"""A driver error's message reaches no response body: each answer names the class, with a fixed text.

A psycopg/psycopg2 error can quote the DSN and its password. Each test raises a driver error that
quotes a per-run fake DSN (password included) at one kind of site, then looks for the password and the
DSN in what the caller receives. JSON-RPC codes are unchanged: callers branch on the code, not the text.

Run with::

    PYTHONPATH=. venv/bin/python -m pytest tests/test_class_only_response_bodies.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    import psycopg
    import psycopg2
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    HAVE_DEPS = True
except ImportError:  # pragma: no cover
    HAVE_DEPS = False

if HAVE_DEPS:
    import daemon_tools
    import kg_reader
    import main
    import novelty
    import postgres
    import status_snapshot


def _fake_dsn() -> tuple[str, str]:
    password = f"FAKE-{secrets.token_hex(8)}"
    return f"postgresql://u:{password}@h/db", password


@unittest.skipUnless(HAVE_DEPS, "fastapi, psycopg and psycopg2 only")
class _Case(unittest.TestCase):
    def setUp(self):
        self.dsn, self.password = _fake_dsn()
        env = patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": self.dsn})
        env.start()
        self.addCleanup(env.stop)
        auth = patch.object(main, "_check_auth", lambda *_a, **_k: None)
        auth.start()
        self.addCleanup(auth.stop)

    def driver_error(self, cls=None):
        cls = cls or psycopg2.OperationalError
        return cls(f'connection to server at "h" failed: invalid connection string "{self.dsn}"')

    def assert_no_secret(self, text: str):
        self.assertNotIn(self.password, text)
        self.assertNotIn(self.dsn, text)

    def mcp_call(self, tool: str) -> dict:
        response = TestClient(main.app).post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": {}}},
        )
        self.assert_no_secret(response.text)
        return response.json()


class TestJsonRpcAnswers(_Case):
    def test_a_daemon_native_tool_raising_a_driver_error_answers_by_class(self):
        """main.py's generic -32000: was ``internal error: {e}``."""
        tool = next(iter(main._DAEMON_NATIVE_TOOLS))
        with patch.dict(main._DAEMON_NATIVE_TOOLS, {tool: MagicMock(side_effect=self.driver_error())}):
            body = self.mcp_call(tool)
        self.assertEqual(body["error"]["code"], -32000)
        self.assertEqual(body["error"]["message"], "internal error (OperationalError)")

    def test_a_connect_failure_in_a_daemon_native_tool_answers_backend_down_by_class(self):
        """postgres.connect_postgres: was ``postgres connection failed: {e}``, passed on as the message."""
        tool = next(iter(main._DAEMON_NATIVE_TOOLS))
        with (
            patch.dict(main._DAEMON_NATIVE_TOOLS, {tool: lambda _args: postgres.connect_postgres()}),
            patch("psycopg2.connect", side_effect=self.driver_error()),
        ):
            body = self.mcp_call(tool)
        self.assertEqual(body["error"]["code"], postgres._RPC_BACKEND_DOWN)
        self.assertEqual(body["error"]["message"], "postgres connection failed (OperationalError)")

    def test_wake_up_failing_on_the_backend_answers_internal_by_class(self):
        """daemon_tools wake_up: was ``wake_up failed: {e}``."""
        layers = types.ModuleType("mempalace.layers")
        layers.MemoryStack = MagicMock(side_effect=self.driver_error(psycopg.OperationalError))
        with patch.dict(sys.modules, {"mempalace.layers": layers}):
            with self.assertRaises(daemon_tools._DaemonToolError) as cm:
                daemon_tools.fast_mcp_wakeup({})
        self.assert_no_secret(str(cm.exception))
        self.assertEqual(cm.exception.code, daemon_tools._RPC_INTERNAL)
        self.assertEqual(str(cm.exception), "wake_up failed (OperationalError)")

    def test_a_failed_fast_intercept_answers_by_class(self):
        """main._fast_failure_envelope: was ``({kind}: {str(exc)[:200]})``."""
        envelope = main._fast_failure_envelope(7, "mempalace_list_wings", self.driver_error())
        self.assert_no_secret(json.dumps(envelope))
        self.assertEqual(envelope["error"]["code"], -32004)
        self.assertIn("fast path failed (OperationalError);", envelope["error"]["message"])


class TestListAnswer(_Case):
    def test_a_failed_list_fast_path_answers_503_by_class(self):
        """/list: its 503 detail was ``/list fast path failed ({str(e)[:200]})``."""
        with patch.object(main, "_fast_list_payload", side_effect=self.driver_error()):
            response = TestClient(main.app).get("/list")
        self.assert_no_secret(response.text)
        self.assertEqual(response.status_code, 503)
        self.assertIn("/list fast path failed (OperationalError);", response.json()["detail"])


class _StubKG:
    def __init__(self, dsn=None):
        self._conn = MagicMock()
        self._conn.cursor.return_value.__enter__.return_value = MagicMock()
        self._conn.cursor.return_value.__exit__.return_value = False

    def close(self):
        pass


class TestCypherAnswers(_Case):
    def cypher(self, kg_class) -> HTTPException:
        fake_mod = types.ModuleType("mempalace.knowledge_graph_age")
        fake_mod.KnowledgeGraphAGE = kg_class
        fake_mp = types.SimpleNamespace(_config=types.SimpleNamespace(backend="postgres", postgres_dsn=self.dsn))
        request = MagicMock()

        async def _json():
            return {"cypher": "MATCH (n) RETURN n"}

        request.json = _json
        with patch.dict(sys.modules, {"mempalace.knowledge_graph_age": fake_mod}), patch.object(main, "_mp", fake_mp):
            try:
                asyncio.run(main.cypher_query(request, x_api_key=None))
            except HTTPException as e:
                self.assert_no_secret(json.dumps(e.detail))
                return e
        self.fail("expected HTTPException")

    def test_a_connect_failure_answers_502_by_class(self):
        """/cypher constructor: was ``postgres connect failed: {e}``."""
        error = self.driver_error(psycopg.OperationalError)

        class _Failing(_StubKG):
            def __init__(self, dsn=None):
                raise error

        e = self.cypher(_Failing)
        self.assertEqual(e.status_code, 502)
        self.assertEqual(e.detail, {"error": "postgres-error", "postgres": "postgres connect failed (OperationalError)"})

    def test_a_generic_driver_error_answers_502_by_class(self):
        """/cypher's generic kind: was ``str(e)``."""
        error = self.driver_error(psycopg2.Error)

        class _Failing(_StubKG):
            def _run_cypher(self, cypher, params=None, fetch=False):
                raise error

        e = self.cypher(_Failing)
        self.assertEqual(e.status_code, 502)
        self.assertEqual(e.detail, {"error": "postgres-error", "postgres": "Error"})

    def test_a_bad_query_keeps_the_servers_message_with_the_dsn_replaced(self):
        """The server-side kinds keep their message (the caller fixes the query from it), redacted."""
        error = psycopg2.errors.SyntaxError(f'syntax error at or near "{self.dsn}"')

        class _Failing(_StubKG):
            def _run_cypher(self, cypher, params=None, fetch=False):
                raise error

        e = self.cypher(_Failing)
        self.assertEqual(e.status_code, 400)
        self.assertEqual(e.detail["error"], "bad-query")
        self.assertIn("syntax error at or near", e.detail["postgres"])
        self.assertIn("[REDACTED]", e.detail["postgres"])


class TestPayloadFields(_Case):
    def test_novelty_reason_names_the_class(self):
        """novelty: was ``reason: "{type}: {e}"``."""

        async def failing_call(*_a, **_k):
            raise self.driver_error()

        with patch.dict(os.environ, {"PALACE_NOVELTY_ENABLED": "true"}):
            info = asyncio.run(novelty.compute_novelty_for_write("content", "wing_test", "sessions", failing_call))
        self.assert_no_secret(json.dumps(info))
        self.assertEqual(info["status"], "failed")
        self.assertEqual(info["reason"], "OperationalError")

    def test_the_modularity_note_names_the_class(self):
        """kg_reader structural stats: was ``modularity computation failed: {e}``."""
        try:
            import networkx.algorithms.community  # noqa: F401
        except ImportError:  # pragma: no cover
            self.skipTest("networkx not installed")
        with patch("networkx.algorithms.community.louvain_communities", side_effect=self.driver_error()):
            stats = kg_reader.compute_structural_stats([(1, 2), (2, 3)], total_entities=3)
        self.assert_no_secret(json.dumps(stats, default=str))
        self.assertEqual(stats["modularity_note"], "modularity computation failed (OperationalError)")

    def test_a_cold_snapshot_failure_carries_the_class_only(self):
        """status_snapshot: the SnapshotUnavailable a cold caller raises carried ``Type: message``."""
        error = self.driver_error()

        def compute():
            raise error

        cache = status_snapshot.SnapshotCache(compute, ttl_s=60, max_age_s=900)
        with patch.object(status_snapshot._log, "warning"), patch.object(status_snapshot._log, "exception"):
            with self.assertRaises(Exception) as first:
                cache.get()
        self.assertIs(first.exception, error)  # the caller that computed gets the error itself
        self.assertEqual(cache._last_error, "OperationalError")
        self.assert_no_secret(cache._last_error)


if __name__ == "__main__":
    unittest.main()
