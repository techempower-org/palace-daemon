"""An exception that escapes a route reaches no log record and no response body with its message.

A psycopg/psycopg2 error can quote the DSN and its password. Unhandled, uvicorn logs "Exception in ASGI
application" with the full traceback, message included; a route that answers ``HTTPException(500,
detail=str(e))`` puts it in the body. These tests start a real uvicorn server in a thread (lifespan off,
so nothing touches a palace), send real HTTP requests, capture every log record (the root logger and the
uvicorn loggers), and look for a per-run fake password and the fake DSN in each formatted record,
traceback text included, and in each response body.

Run with::

    PYTHONPATH=. venv/bin/python -m pytest tests/test_class_only_errors.py -q
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sys
import threading
import time
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    import httpx
    import psycopg2
    import uvicorn
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import StreamingResponse

    HAVE_DEPS = True
except ImportError:  # pragma: no cover
    HAVE_DEPS = False

if HAVE_DEPS:
    import class_only_errors
    import db_errors
    import main


def _fake_dsn() -> tuple[str, str]:
    password = f"FAKE-{secrets.token_hex(8)}"
    return f"postgresql://u:{password}@h/db", password


def _driver_error(dsn: str) -> Exception:
    # The shape that matters: a driver error whose message quotes the DSN it could not use.
    return psycopg2.OperationalError(f'connection to server at "h" failed: invalid connection string "{dsn}"')


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.texts: list[str] = []
        self._fmt = logging.Formatter("%(name)s %(levelname)s %(message)s")

    def emit(self, record):
        # format() appends the traceback text when the record carries exc_info.
        self.texts.append(self._fmt.format(record))


_LOGGERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "palace-daemon", "palace-daemon.errors")


class _Server:
    """A real uvicorn server for ``app`` on a free port, in a thread."""

    def __init__(self, app):
        config = uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_config=None, access_log=True)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.02)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(10)


@unittest.skipUnless(HAVE_DEPS, "fastapi, uvicorn, httpx and psycopg2 only")
class _Case(unittest.TestCase):
    def setUp(self):
        self.dsn, self.password = _fake_dsn()
        self.capture = _Capture()
        self._levels = {}
        for name in _LOGGERS:
            logger = logging.getLogger(name)
            self._levels[name] = logger.level
            logger.addHandler(self.capture)
            logger.setLevel(logging.DEBUG)
        self.addCleanup(self._restore_logging)
        env = patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": self.dsn})
        env.start()
        self.addCleanup(env.stop)
        auth = patch.object(main, "_check_auth", lambda *_a, **_k: None)
        auth.start()
        self.addCleanup(auth.stop)
        self._ring_before = len(db_errors.DB_ERROR_LOG)

    def _restore_logging(self):
        for name in _LOGGERS:
            logger = logging.getLogger(name)
            logger.removeHandler(self.capture)
            logger.setLevel(self._levels[name])

    def get(self, app, path, settle=0.3):
        with _Server(app) as server:
            response = httpx.get(server.url + path, timeout=10)
            time.sleep(settle)  # uvicorn logs after the response is sent
        return response

    def assert_no_secret(self, response):
        logs = "\n".join(self.capture.texts)
        for secret in (self.password, self.dsn):
            self.assertNotIn(secret, response.text, "a secret in the response body")
            self.assertNotIn(secret, logs, "a secret in a log record")

    def assert_logged_by_class(self, name, route):
        lines = [t for t in self.capture.texts if t.startswith("palace-daemon.errors ERROR")]
        self.assertTrue(any(f"{route} failed: {name}" in t for t in lines), self.capture.texts)
        self.assertFalse(any("Exception in ASGI application" in t for t in self.capture.texts))

    def new_ring_entries(self):
        return list(db_errors.DB_ERROR_LOG)[self._ring_before:]


class TestADriverErrorThatEscapesARoute(_Case):
    def test_window_answers_500_by_class_and_logs_no_secret(self):
        with patch("window_routes.connect_postgres", side_effect=_driver_error(self.dsn)):
            response = self.get(main.app, "/window")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertEqual(response.json(), {"detail": "Internal Server Error", "error_class": "OperationalError"})
        self.assert_logged_by_class("OperationalError", "/window")

    def test_it_is_recorded_with_the_dsn_replaced(self):
        with patch("window_routes.connect_postgres", side_effect=_driver_error(self.dsn)):
            self.get(main.app, "/window")
        entries = self.new_ring_entries()
        self.assertEqual(len(entries), 1, entries)
        preview = entries[0][2]
        self.assertIn("[REDACTED]", preview)
        self.assertNotIn(self.password, preview)

    def test_window_through_the_real_connect_is_recorded_once_and_redacted(self):
        """In production /window connects through postgres.connect_postgres, which records the driver
        error itself and raises it wrapped (with the message) in _DaemonToolError."""
        with patch("psycopg2.connect", side_effect=_driver_error(self.dsn)):
            response = self.get(main.app, "/window")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertEqual(response.json()["error_class"], "_DaemonToolError")
        self.assertTrue(any("chain: _DaemonToolError <- OperationalError" in t for t in self.capture.texts))
        entries = self.new_ring_entries()
        self.assertEqual(len(entries), 1, "one failure, one record")
        self.assertIn("[REDACTED]", entries[0][2])
        self.assertNotIn(self.password, entries[0][2])

    def test_the_middleware_is_the_outermost(self):
        self.assertIs(main.app.user_middleware[0].cls, class_only_errors.ClassOnlyErrors)


class TestARouteThatAnswersItsOwn500(_Case):
    def test_status_fast_names_the_class_only(self):
        with patch.object(main._STATUS_SNAPSHOT, "get", side_effect=_driver_error(self.dsn)):
            response = self.get(main.app, "/status/fast")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertEqual(response.json(), {"detail": "OperationalError"})
        self.assert_logged_by_class("OperationalError", "/status/fast")

    def test_status_source_names_the_class_only(self):
        with (
            patch.object(main._instruments, "resolve_source_path", return_value="/x.jsonl"),
            patch.object(main._instruments, "source_status", side_effect=_driver_error(self.dsn)),
        ):
            response = self.get(main.app, "/status/source?path=/x.jsonl")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertEqual(response.json(), {"detail": "OperationalError"})

    def test_search_fast_names_the_class_and_records_the_connect_failure_redacted(self):
        with patch("psycopg2.connect", side_effect=_driver_error(self.dsn)):
            response = self.get(main.app, "/search/fast?q=x")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertEqual(response.json(), {"detail": "OperationalError"})
        entries = self.new_ring_entries()
        self.assertEqual(len(entries), 1, entries)
        self.assertNotIn(self.password, entries[0][2])


class TestTheMcpBackendDownAnswer(_Case):
    def test_a_connect_failure_in_a_daemon_native_tool_names_no_connection_detail(self):
        """connect_postgres's _DaemonToolError text is the /mcp JSON-RPC error message: the class only."""
        import postgres

        tag = secrets.token_hex(4)
        host, user, password, dbname = f"h-{tag}", f"u-{tag}", f"FAKE-{secrets.token_hex(8)}", f"db-{tag}"
        dsn = f"postgresql://{user}:{password}@{host}/{dbname}"
        error = psycopg2.OperationalError(
            f'connection to server at "{host}" (10.0.0.1), port 5432 failed: FATAL:  password authentication '
            f'failed for user "{user}" (database "{dbname}", dsn "{dsn}")'
        )
        tool = next(iter(main._DAEMON_NATIVE_TOOLS))
        with (
            patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": dsn}),
            patch.dict(main._DAEMON_NATIVE_TOOLS, {tool: lambda _args: postgres.connect_postgres()}),
            patch("psycopg2.connect", side_effect=error),
            _Server(main.app) as server,
        ):
            response = httpx.post(
                server.url + "/mcp",
                json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": {}}},
                timeout=10,
            )
        for piece in (host, user, password, dbname, dsn):
            self.assertNotIn(piece, response.text)
        body = response.json()
        self.assertEqual(body["error"]["code"], postgres._RPC_BACKEND_DOWN)
        self.assertIn("OperationalError", body["error"]["message"])


class TestTheAppsOwnAnswersAreUnchanged(_Case):
    def test_a_400_keeps_its_message(self):
        response = self.get(main.app, "/window?since=not-a-date")
        self.assertEqual(response.status_code, 400)
        self.assertIn("not-a-date", response.json()["detail"])

    def test_a_503_keeps_its_message(self):
        with patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": ""}), patch.object(main, "_postgres_dsn", lambda: None):
            response = self.get(main.app, "/status/fast")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "postgres backend not configured"})

    def test_a_422_is_still_a_validation_answer(self):
        response = self.get(main.app, "/window?limit=not-a-number")
        self.assertEqual(response.status_code, 422)


def _app_with(route):
    app = FastAPI()
    app.add_api_route("/r", route)
    class_only_errors.install(app, dsn=lambda: os.environ.get("MEMPALACE_POSTGRES_DSN"))
    return app


class TestWhatAClassHandlerWouldMiss(_Case):
    def test_a_wrapper_raised_from_a_driver_error_logs_no_secret(self):
        dsn = self.dsn

        def route():
            try:
                raise _driver_error(dsn)
            except psycopg2.Error as e:
                raise RuntimeError("the window query failed") from e

        response = self.get(_app_with(route), "/r")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertEqual(response.json()["error_class"], "RuntimeError")
        self.assert_logged_by_class("RuntimeError", "/r")
        self.assertTrue(any("chain: RuntimeError <- OperationalError" in t for t in self.capture.texts))
        self.assertEqual(len(self.new_ring_entries()), 1)

    def test_a_psycopg3_driver_error_is_handled_the_same_way(self):
        try:
            import psycopg
        except ImportError:  # pragma: no cover - psycopg 3 is optional
            self.skipTest("psycopg 3 not installed")
        dsn = self.dsn

        def route():
            raise psycopg.OperationalError(f'connection failed: invalid connection string "{dsn}"')

        response = self.get(_app_with(route), "/r")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertEqual(response.json()["error_class"], "OperationalError")
        self.assert_logged_by_class("OperationalError", "/r")
        entries = self.new_ring_entries()
        self.assertEqual(len(entries), 1, entries)
        self.assertIn("[REDACTED]", entries[0][2])
        self.assertNotIn(self.password, entries[0][2])

    def test_a_class_named_after_its_message_is_not_named(self):
        password = self.password

        def route():
            raise type(f"Leak {password}", (Exception,), {})()

        response = self.get(_app_with(route), "/r")
        self.assert_no_secret(response)
        self.assertEqual(response.json()["error_class"], "Exception")

    def test_a_class_whose_name_cannot_be_read_still_answers_by_class(self):
        password = self.password

        class _NamelessMeta(type):
            def __getattribute__(cls, name):
                if name == "__name__":
                    raise ValueError("no name")
                return super().__getattribute__(name)

        class _Nameless(Exception, metaclass=_NamelessMeta):
            pass

        def route():
            raise _Nameless(f"secret {password}")

        response = self.get(_app_with(route), "/r")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        # read through type's own descriptor, never the metaclass's getter (xreview r4)
        self.assertEqual(response.json()["error_class"], "_Nameless")
        self.assertFalse(any("Exception in ASGI application" in t for t in self.capture.texts))

    def test_class_name_is_total(self):
        class _Meta(type):
            def __getattribute__(cls, name):
                if name == "__name__":
                    raise ValueError("no name")
                return super().__getattribute__(name)

        class _Nameless(Exception, metaclass=_Meta):
            pass

        self.assertEqual(class_only_errors.class_name(_Nameless()), "_Nameless")  # the metaclass is not asked

    def test_a_failure_while_describing_the_error_still_answers_500_and_logs_no_secret(self):
        dsn = self.dsn

        def route():
            raise _driver_error(dsn)

        with patch.object(class_only_errors, "log_failure", side_effect=RuntimeError("describe failed")):
            response = self.get(_app_with(route), "/r")
        self.assertEqual(response.status_code, 500)
        self.assert_no_secret(response)
        self.assertFalse(any("Exception in ASGI application" in t for t in self.capture.texts))
        self.assertTrue(any("could not be described" in t for t in self.capture.texts), self.capture.texts)

    def test_an_error_after_the_response_started_logs_no_secret(self):
        dsn = self.dsn

        async def body():
            yield b"first"
            await asyncio.sleep(0)
            raise _driver_error(dsn)

        def route():
            return StreamingResponse(body())

        with _Server(_app_with(route)) as server:
            with self.assertRaises(httpx.HTTPError):
                httpx.get(server.url + "/r", timeout=10)
            time.sleep(0.3)
        logs = "\n".join(self.capture.texts)
        self.assertNotIn(self.password, logs)
        self.assertNotIn("Exception in ASGI application", logs)
        self.assertTrue(any("/r failed: OperationalError" in t for t in self.capture.texts), self.capture.texts)

    def test_an_http_exception_is_not_touched(self):
        def route():
            raise HTTPException(status_code=409, detail="busy")

        response = self.get(_app_with(route), "/r")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "busy"})
        self.assertFalse(any(t.startswith("palace-daemon.errors") for t in self.capture.texts))


if __name__ == "__main__":
    unittest.main()
