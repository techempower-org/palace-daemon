"""A driver error's message reaches no response body: each answer names the class, with a fixed text.

A psycopg/psycopg2 error can quote the DSN and its password. Each test raises a driver error that
quotes a per-run fake DSN (password included) at one kind of site, then looks for the password and the
DSN in what the caller receives. JSON-RPC codes are unchanged: callers branch on the code, not the text.

Run with::

    PYTHONPATH=. venv/bin/python -m pytest tests/test_class_only_response_bodies.py -q
"""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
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
    import class_only_errors
    import daemon_tools
    import db_errors
    import fast_intercept
    import kg_reader
    import main
    import novelty
    import postgres
    import status_snapshot


def _from_server(cls, message: str, sqlstate: str):
    """An instance of ``cls`` as a server would raise it: its ``diag.sqlstate`` is set. A driver error built
    in Python (psycopg2 or psycopg 3) has no server SQLSTATE, whatever its class says."""
    server_cls = type(f"Server{cls.__name__}", (cls,), {"diag": types.SimpleNamespace(sqlstate=sqlstate)})
    return server_cls(message)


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
        """/list: its 503 detail was ``/list fast path failed ({str(e)[:200]})``, and its warning logged
        the message."""
        with patch.object(main, "_fast_list_payload", side_effect=self.driver_error()), _Logs() as logs:
            response = TestClient(main.app).get("/list")
        self.assert_no_secret(response.text)
        self.assertEqual(response.status_code, 503)
        self.assertIn("/list fast path failed (OperationalError);", response.json()["detail"])
        self.assert_no_secret(logs.text)
        self.assertIn("/list fast path failed (OperationalError); 503", logs.text)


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
        error = _from_server(psycopg2.errors.SyntaxError, f'syntax error at or near "{self.dsn}"', "42601")

        class _Failing(_StubKG):
            def _run_cypher(self, cypher, params=None, fetch=False):
                raise error

        e = self.cypher(_Failing)
        self.assertEqual(e.status_code, 400)
        self.assertEqual(e.detail["error"], "bad-query")
        self.assertIn("syntax error at or near", e.detail["postgres"])
        self.assertIn("[REDACTED]", e.detail["postgres"])


    # (kind, HTTP status, the psycopg2 class, the psycopg 3 class name, its SQLSTATE)
    SERVER_KINDS = (
        ("read-only", 403, psycopg2.errors.ReadOnlySqlTransaction, "ReadOnlySqlTransaction", "25006"),
        ("shared-memory-exhausted", 507, psycopg2.errors.OutOfMemory, "OutOfMemory", "53200"),
        ("timeout", 504, psycopg2.errors.QueryCanceled, "QueryCanceled", "57014"),
        ("bad-query", 400, psycopg2.errors.SyntaxError, "SyntaxError", "42601"),
    ) if HAVE_DEPS else ()

    def _raising(self, error):
        class _Failing(_StubKG):
            def _run_cypher(self, cypher, params=None, fetch=False):
                raise error

        return self.cypher(_Failing)

    def test_a_client_side_instance_of_a_server_class_answers_by_class(self):
        """Review round 1: the four kinds matched classes, so a driver error built in Python (no SQLSTATE
        from a server) kept its message. psycopg 3 sets ``sqlstate`` on the class itself."""
        for kind, status, cls2, name3, _code in self.SERVER_KINDS:
            for cls in (cls2, getattr(psycopg.errors, name3)):
                with self.subTest(kind=kind, driver=cls.__module__):
                    e = self._raising(cls("client-side failure containing " + self.dsn))
                    self.assertEqual(e.status_code, status)
                    text = json.dumps(e.detail)
                    self.assertNotIn("client-side failure", text)
                    self.assertIn(cls.__name__, text)

    def test_only_a_real_sqlstate_counts_as_from_the_server(self):
        for code in (None, "", "4260", "426011", "42 01", "abcde"):
            with self.subTest(sqlstate=code):
                e = self._raising(_from_server(psycopg2.errors.SyntaxError, "near " + self.dsn, code))
                # the server subclass is built at run time, so no module holds it: its driver base is named
                # (xreview r5 on class identity)
                self.assertEqual(e.detail, {"error": "bad-query", "postgres": "SyntaxError"})

    def test_a_server_instance_of_each_kind_keeps_its_message_redacted(self):
        for kind, status, cls2, name3, code in self.SERVER_KINDS:
            for cls in (cls2, getattr(psycopg.errors, name3)):
                with self.subTest(kind=kind, driver=cls.__module__):
                    e = self._raising(_from_server(cls, "server said: near " + self.dsn, code))
                    self.assertEqual(e.status_code, status)
                    text = json.dumps(e.detail)
                    self.assertIn("server said: near", text)
                    self.assertIn("[REDACTED]", text)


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
        with patch("networkx.algorithms.community.louvain_communities", side_effect=self.driver_error()), \
                _Logs() as logs:
            stats = kg_reader.compute_structural_stats([(1, 2), (2, 3)], total_entities=3)
        self.assert_no_secret(json.dumps(stats, default=str))
        self.assertEqual(stats["modularity_note"], "modularity computation failed (OperationalError)")
        self.assert_no_secret(logs.text)
        self.assertIn("compute_structural_stats: modularity failed (OperationalError)", logs.text)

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

        # A caller that waited on that computation raises SnapshotUnavailable built from the shared text.
        gate, slot = threading.Event(), _Slot()

        def gated_compute():
            gate.wait(5)
            raise error

        cache = status_snapshot.SnapshotCache(gated_compute, ttl_s=60, max_age_s=900)
        cache._sync = slot
        outcomes: dict = {}

        def get(who):
            try:
                cache.get()
            except Exception as e:  # noqa: BLE001 - collected for the assertions
                outcomes[who] = e

        computing = threading.Thread(target=get, args=("computing",))
        with patch.object(status_snapshot._log, "warning"), patch.object(status_snapshot._log, "error"):
            computing.start()
            slot.wait_for(1)  # the first caller holds the slot, its computation on the gate
            waiting = threading.Thread(target=get, args=("waiting",))
            waiting.start()
            slot.wait_for(2)  # the second caller is queued behind it
            gate.set()
            computing.join(5)
            waiting.join(5)
        self.assertIs(outcomes["computing"], error)
        self.assertIsInstance(outcomes["waiting"], status_snapshot.SnapshotUnavailable)
        self.assert_no_secret(str(outcomes["waiting"]))
        self.assertIn("failed (OperationalError)", str(outcomes["waiting"]))

    def test_the_snapshot_warnings_log_the_class_only(self):
        """status_snapshot's fallback warning and its background refresh's line logged the message
        (``_error_text``, ``_log.exception``)."""
        calls = []

        def compute():
            calls.append(1)
            if len(calls) > 1:
                raise self.driver_error()
            return {"n": 1}

        cache = status_snapshot.SnapshotCache(compute, ttl_s=0.0, max_age_s=0.01)
        cache.get()
        with _Logs() as logs:
            time.sleep(0.03)
            self.assertEqual(cache.get()[0], {"n": 1})  # past max_age: recomputes, fails, serves the last good
            for _ in range(200):  # the background refresh it started
                if not cache._refreshing:
                    break
                time.sleep(0.01)
        self.assert_no_secret(logs.text)
        self.assertIn("status snapshot recompute failed (OperationalError)", logs.text)
        self.assertIn("status snapshot refresh failed (OperationalError)", logs.text)
        self.assertNotIn("Traceback", logs.text)

    def test_a_refresh_that_cannot_start_logs_the_class_only(self):
        """``_start_refresh``'s warning when the thread cannot start named the error with its message."""
        cache = status_snapshot.SnapshotCache(lambda: {"n": 1}, ttl_s=0.0, max_age_s=60.0)

        class Unstartable:
            def __init__(self, *a, **k):
                pass

            def start(this):
                raise self.driver_error(RuntimeError)

        with _Logs() as logs, patch.object(status_snapshot.threading, "Thread", Unstartable):
            cache._start_refresh()  # never raises
        self.assert_no_secret(logs.text)
        self.assertIn("status snapshot refresh could not start (RuntimeError)", logs.text)
        self.assertFalse(cache._refreshing)  # a later request retries


class _Slot:
    """A lock that counts how many callers have tried to take it."""

    def __init__(self):
        self._lock, self._tries, self._cond = threading.Lock(), 0, threading.Condition()

    def _tried(self):
        with self._cond:
            self._tries += 1
            self._cond.notify_all()

    def wait_for(self, n):
        with self._cond:
            assert self._cond.wait_for(lambda: self._tries >= n, 5), f"{n} callers never reached the slot"

    def acquire(self, *a, **k):
        self._tried()
        return self._lock.acquire(*a, **k)

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_exc):
        self.release()


class _Logs(logging.Handler):
    """Every record on the loggers that could carry the failure, formatted with its traceback."""

    NAMES = ("", "palace-daemon", "palace-daemon.errors", "uvicorn", "uvicorn.error", "main")

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))

    def emit(self, record):
        self.lines.append(self.format(record))

    def __enter__(self):
        self._saved = []
        for name in self.NAMES:
            logger = logging.getLogger(name)
            self._saved.append((logger, logger.level))
            logger.addHandler(self)
            logger.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *_exc):
        for logger, level in self._saved:
            logger.removeHandler(self)
            logger.setLevel(level)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


class TestTheRemainingSites(_Case):
    """The second review's list: every site still passing ``str(e)`` to a client or a log."""

    def call(self, tool: str):
        request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
        with _Logs() as logs:
            envelope = asyncio.run(main._call(request))
        self.assert_no_secret(json.dumps(envelope))
        self.assert_no_secret(logs.text)
        return envelope, logs

    def test_an_upstream_tool_raising_answers_internal_by_class(self):
        """main._call's first -32000: was ``str(e)``."""
        with patch.object(main._mp, "handle_request", side_effect=self.driver_error()):
            envelope, logs = self.call("mempalace_check_duplicate")
        self.assertEqual(envelope["error"]["code"], -32000)
        self.assertEqual(envelope["error"]["message"], "internal error (OperationalError)")
        self.assertIn("POST /mcp failed: OperationalError", logs.text)

    def test_an_hnsw_retry_raising_answers_internal_by_class(self):
        """main._call's second -32000, after the tool answered (the HNSW auto-repair): was ``str(e)``."""
        hnsw = {"jsonrpc": "2.0", "id": 7, "error": {"code": -32603, "message": "Internal error: Error finding id"}}

        async def repair_fails():
            raise self.driver_error()

        with (
            patch.object(main._mp, "handle_request", return_value=hnsw),
            patch.object(main, "_auto_repair", repair_fails),
        ):
            envelope, _logs = self.call("mempalace_check_duplicate")
        self.assertEqual(envelope["error"]["code"], -32000)
        self.assertEqual(envelope["error"]["message"], "internal error (OperationalError)")

    def test_a_daemon_native_tool_failure_logs_no_message(self):
        """The native-tool path logged ``_log.exception``: the message and the traceback text."""
        tool = next(iter(main._DAEMON_NATIVE_TOOLS))
        with patch.dict(main._DAEMON_NATIVE_TOOLS, {tool: MagicMock(side_effect=self.driver_error())}), _Logs() as logs:
            self.mcp_call(tool)
        self.assert_no_secret(logs.text)
        self.assertIn(f"POST /mcp {tool} failed: OperationalError", logs.text)

    def test_a_connect_programming_error_answers_backend_down_by_class(self):
        """connect_postgres caught OperationalError only; an unparseable DSN's ProgrammingError escaped."""
        with (
            patch("psycopg2.connect", side_effect=self.driver_error(psycopg2.ProgrammingError)),
            self.assertRaises(postgres._DaemonToolError) as cm,
        ):
            postgres.connect_postgres()
        self.assertEqual(cm.exception.code, postgres._RPC_BACKEND_DOWN)
        self.assertEqual(str(cm.exception), "postgres connection failed (ProgrammingError)")

    def test_a_failed_backup_answers_500_by_class(self):
        """/backup: was ``Backup failed: {str(e)}``."""
        with tempfile.TemporaryDirectory() as tmp:
            config = types.SimpleNamespace(palace_path=os.path.join(tmp, "palace"))
            with (
                patch.object(main._mp, "_config", config),
                patch.object(main.sqlite3, "connect", side_effect=self.driver_error()),
                _Logs() as logs,
            ):
                response = TestClient(main.app).post("/backup")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response.text)
        self.assert_no_secret(logs.text)
        self.assertEqual(response.json()["detail"], "Backup failed (OperationalError)")

    def test_a_failed_repair_answers_500_by_class_and_logs_no_message(self):
        """/repair: was ``repair failed: {e}``, after ``_log.exception``."""

        async def warn_fails():
            raise self.driver_error()

        with patch.object(main, "_warn_if_hnsw_threads_unset", warn_fails), _Logs() as logs:
            response = TestClient(main.app).post("/repair", json={"mode": "light"})
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response.text)
        self.assert_no_secret(logs.text)
        self.assertEqual(response.json()["detail"], "repair failed (OperationalError)")
        self.assertIn("POST /repair (light) failed: OperationalError", logs.text)

    def test_a_missing_viz_template_answers_500_by_class(self):
        """/viz: was ``viz template missing: {e}``; an OSError's message quotes the path."""
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, self.password, "viz.html")
            with (
                patch.object(main, "_VIZ_HTML_CACHE", None),
                patch.object(main, "_VIZ_HTML_PATH", missing),
                _Logs() as logs,
            ):
                response = TestClient(main.app).get("/viz")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn(self.password, response.text)
        self.assertNotIn(self.password, logs.text)
        self.assertEqual(response.json()["detail"], "viz template missing (FileNotFoundError)")


class TestTheRingRecordsAreRedacted(_Case):
    """The DB-error ring buffer's previews: fast_intercept's four records and kg_reader's one."""

    def records_after(self, run, raises: bool = True) -> list:
        db_errors.DB_ERROR_LOG.clear()
        if raises:
            with self.assertRaises(psycopg2.Error):  # each site records, then raises the driver error again
                run()
        else:
            run()  # kg_reader degrades: it records, then answers without the counts
        return [preview for _t, _pattern, preview in db_errors.DB_ERROR_LOG]

    def assert_recorded_redacted(self, previews: list):
        self.assertTrue(previews, "nothing was recorded")
        for preview in previews:
            self.assert_no_secret(preview)
            self.assertIn("[REDACTED]", preview)

    def test_the_fast_status_connect_record_is_redacted(self):
        with patch("psycopg2.connect", side_effect=self.driver_error()):
            self.assert_recorded_redacted(self.records_after(fast_intercept.fast_status_payload))

    def test_the_fast_taxonomy_connect_record_is_redacted(self):
        with patch("psycopg2.connect", side_effect=self.driver_error()):
            self.assert_recorded_redacted(self.records_after(fast_intercept.fast_mcp_get_taxonomy_payload))

    def test_the_fast_list_connect_record_is_redacted(self):
        with patch("psycopg2.connect", side_effect=self.driver_error()):
            self.assert_recorded_redacted(self.records_after(fast_intercept.fast_list_payload))

    def test_the_fast_list_query_record_is_redacted(self):
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value.execute.side_effect = self.driver_error(psycopg2.DatabaseError)
        with patch("psycopg2.connect", return_value=conn):
            self.assert_recorded_redacted(self.records_after(fast_intercept.fast_list_payload))

    def test_the_kg_reader_connect_record_is_redacted(self):
        with patch("psycopg2.connect", side_effect=self.driver_error()):
            self.assert_recorded_redacted(self.records_after(kg_reader.read_wings_rooms_postgres, raises=False))


class TestAnExceptionGroup(_Case):
    def test_a_driver_error_inside_a_group_is_described_and_recorded_redacted(self):
        """_chain walked cause and context only; a TaskGroup hands the route an ExceptionGroup."""
        group = builtins.ExceptionGroup("tasks failed", [ValueError("other"), self.driver_error()])
        self.assertIn("OperationalError", [class_only_errors.class_name(e) for e in class_only_errors._chain(group)])
        db_errors.DB_ERROR_LOG.clear()
        class_only_errors.record_driver_error(group, lambda: self.dsn)
        previews = [preview for _t, _pattern, preview in db_errors.DB_ERROR_LOG]
        self.assertEqual(len(previews), 1)
        self.assert_no_secret(previews[0])

    def test_a_driver_error_after_many_members_is_still_recorded(self):
        """Review round 1: the walk stopped at 8, so the 8th member of a group was never found to record."""
        group = builtins.ExceptionGroup("batch", [*[ValueError("benign") for _ in range(40)], self.driver_error()])
        db_errors.DB_ERROR_LOG.clear()
        class_only_errors.record_driver_error(group, lambda: self.dsn)
        previews = [preview for _t, _pattern, preview in db_errors.DB_ERROR_LOG]
        self.assertEqual(len(previews), 1)
        self.assert_no_secret(previews[0])

    def test_the_log_line_stays_bounded(self):
        group = builtins.ExceptionGroup("batch", [ValueError(str(i)) for i in range(40)])
        self.assertEqual(len(class_only_errors._chain(group)), class_only_errors._CHAIN_MAX)

    def test_the_walk_is_breadth_first(self):
        a, b, c, d = ValueError("a"), KeyError("b"), OSError("c"), TypeError("d")
        group = builtins.ExceptionGroup("g", [a, b])
        group.__cause__ = c
        c.__cause__ = d  # one level further down: after a and b, not before
        self.assertEqual(class_only_errors._chain(group), [group, c, a, b, d])

    def test_a_wide_group_is_read_only_as_far_as_the_walk_goes(self):
        """Review round 2: every member was copied into the queue, a million of them for a million-member
        group, whatever the bound."""
        # The model after #408's review: members are read as the interpreter stores them (an exact tuple,
        # through BaseExceptionGroup's own descriptor), by index as the walk reaches them; a look-alike class
        # with an ``exceptions`` attribute is no group at all.
        limit = class_only_errors._SEARCH_MAX
        wide = _EXCEPTION_GROUP("wide", [ValueError(str(i)) for i in range(100_000)])
        self.assertEqual(len(class_only_errors._chain(wide, limit)), limit)
        same = ValueError("the same one")
        repeats = _EXCEPTION_GROUP("repeats", [same] * 100_000)  # repeats count against the bound too
        self.assertEqual(class_only_errors._chain(repeats, limit), [repeats, same])
        self.assertEqual(class_only_errors._chain(_Group([ValueError("x")]), limit)[1:], [], "not a group")


# the builtin, read so linters that target older Pythons see a name (3.11+ has it; CI runs 3.12)
_EXCEPTION_GROUP = getattr(__import__("builtins"), "ExceptionGroup", None)


class _Members(list):
    """A group's member list that counts how many members were read."""

    read = 0

    def __iter__(self):
        for member in list.__iter__(self):
            self.read += 1
            yield member


class _Group(Exception):
    def __init__(self, members):
        super().__init__("group")
        self.exceptions = _Members(members)


if __name__ == "__main__":
    unittest.main()
