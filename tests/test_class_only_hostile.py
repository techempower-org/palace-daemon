"""Review round 4: what an exception can do to the class-only answer and log line.

A class built at run time can be named after the secret it carries, a metaclass can hand back a str subclass
that lies about its own text, a group can mix a cancellation with a driver error, a DSN lookup can fail, a
message can be a str subclass whose ``replace`` does nothing, and code compiled at run time can name its file
or function anything. All secrets here are fake and built at run time.
"""
from __future__ import annotations

import asyncio
import builtins
import io
import logging
import os
import secrets
import sys
import threading
import time
import traceback
import types
import unittest
from contextlib import redirect_stderr

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import class_only_errors
import status_snapshot

BaseExceptionGroup = getattr(builtins, "BaseExceptionGroup", None)


def _password():
    return "Pw" + secrets.token_hex(8)


def _dsn(password):
    return f"postgresql://palace:{password}@db.invalid:5432/palace"


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.texts = []

    def emit(self, record):
        self.texts.append(self.format(record))


def _foreign(name, base=Exception, module="hostile_driver", **ns):
    """A class built at run time in a module that is not trusted, as a hostile driver could make one."""
    return type(name, (base,), {"__module__": module, **ns})


class _ModuleLevelError(Exception):
    """Defined at module level in this daemon's own source tree: its module holds it by name."""


class _LyingStr(str):
    def isidentifier(self):
        return True

    def __len__(self):
        return 1

    def __str__(self):
        return self.payload

    def __format__(self, spec):
        return self.payload

    def replace(self, *a, **k):
        return self


class TestClassNames(unittest.TestCase):
    def test_a_class_named_after_the_password_is_not_shown(self):
        pw = _password()
        cls = _foreign(f"Secret{pw}", base=RuntimeError)
        self.assertEqual(class_only_errors.class_name(cls()), "RuntimeError")

    def test_a_foreign_class_on_exception_alone_answers_exception(self):
        cls = _foreign("SecretPassword123")
        self.assertEqual(class_only_errors.class_name(cls()), "Exception")

    def test_a_metaclass_returning_a_lying_str_is_not_believed(self):
        pw = _password()
        name = _LyingStr("Fine")
        name.payload = _dsn(pw)

        class _Meta(type):
            def __getattribute__(cls, attr):
                if attr in ("__name__", "__qualname__", "__module__"):
                    return name
                return super().__getattribute__(attr)

        cls = _Meta("Fine", (RuntimeError,), {"__module__": "hostile_driver"})
        got = class_only_errors.class_name(cls())
        self.assertIs(type(got), str)
        self.assertEqual(got, "RuntimeError")
        self.assertNotIn(pw, got)

    def test_a_str_subclass_stored_as_the_name_is_refused(self):
        """A class in a trusted file (this one) whose ``__name__`` was set to a str subclass: type keeps the
        subclass as is, so only the exact-``str`` check stands between it and the line."""
        pw = _password()

        class Plain(ValueError):
            pass

        lying = _LyingStr("Plain")
        lying.payload = pw
        Plain.__name__ = lying  # type accepts a str subclass here and keeps it
        got = class_only_errors.class_name(Plain())
        self.assertIs(type(got), str)
        self.assertEqual(got, "ValueError")

    def test_exact_makes_a_plain_str_of_a_lying_subclass(self):
        pw = _password()
        lying = _LyingStr("near " + pw)
        lying.payload = "something else"
        got = class_only_errors._exact(lying)
        self.assertIs(type(got), str)
        self.assertEqual(got, "near " + pw)  # its data, not what its __str__ claims
        self.assertEqual(len(got), len("near " + pw))
        with self.assertRaises(TypeError):
            class_only_errors._exact(b"bytes")

    def test_trusted_names_still_show(self):
        import psycopg2

        self.assertEqual(class_only_errors.class_name(psycopg2.OperationalError("x")), "OperationalError")
        self.assertEqual(class_only_errors.class_name(KeyError("x")), "KeyError")

        self.assertEqual(class_only_errors.class_name(_ModuleLevelError()), "_ModuleLevelError")

        class _Local(KeyError):  # made inside a function: no module holds it by name (xreview r5)
            pass

        self.assertEqual(class_only_errors.class_name(_Local()), "KeyError")

    def test_a_class_claiming_a_trusted_module_is_not_believed(self):
        """xreview r5: ``__module__`` is writable; a class built at run time can claim ``builtins``,
        ``psycopg2`` or a daemon module. The module must hold that very class under its name."""
        for module in ("builtins", "psycopg2", "class_only_errors", __name__):
            pw = _password()
            cls = type(pw, (RuntimeError,), {"__module__": module})
            self.assertEqual(class_only_errors.class_name(cls(pw)), "RuntimeError", module)

    def test_a_forged_class_borrowing_a_real_name_shows_its_real_base(self):
        """A run-time class named ``KeyError`` claiming ``builtins``: builtins holds another KeyError."""
        cls = type("KeyError", (OSError,), {"__module__": "builtins"})
        self.assertEqual(class_only_errors.class_name(cls()), "OSError")

    def test_a_forged_qualname_is_walked_by_exact_names(self):
        """A qualified name pointing through a real class to a member that is not the class."""
        cls = type("x", (ValueError,), {"__module__": __name__, "__qualname__": "_ModuleLevelError.__init__"})
        self.assertEqual(class_only_errors.class_name(cls()), "ValueError")

    def test_a_metaclass_that_raises_base_exception_is_contained(self):
        pw = _password()

        class _Meta(type):
            @property
            def __mro__(cls):
                raise KeyboardInterrupt(pw)

        cls = _Meta("X", (Exception,), {})
        self.assertIn(class_only_errors.class_name(cls()), ("X", "Exception"))


class _ServerErr(Exception):
    """A server-shaped error, at module level so its module holds it by name (xreview r5)."""


class TestServerMessage(unittest.TestCase):
    def _exc(self, text):
        e = _ServerErr(text)
        e.diag = types.SimpleNamespace(sqlstate="42601")
        return e

    def test_a_server_message_is_redacted(self):
        pw = _password()
        got = class_only_errors.server_message(self._exc(f"syntax error near {pw}"), lambda: _dsn(pw))
        self.assertEqual(got, "syntax error near [REDACTED]")

    def test_a_failed_dsn_lookup_shows_the_class_only(self):
        pw = _password()

        def broken():
            raise RuntimeError("config unreadable")

        got = class_only_errors.server_message(self._exc(f"failed for {_dsn(pw)}"), broken)
        self.assertEqual(got, "_ServerErr")
        self.assertNotIn(pw, got)

    def test_no_dsn_shows_the_class_only(self):
        pw = _password()
        got = class_only_errors.server_message(self._exc(f"failed for {pw}"), lambda: None)
        self.assertEqual(got, "_ServerErr")

    def test_a_failed_secret_extraction_shows_the_class_only(self):
        import backfill_routes

        pw = _password()
        saved = backfill_routes._dsn_secrets
        backfill_routes._dsn_secrets = lambda _d: (_ for _ in ()).throw(ValueError("parse"))
        try:
            got = class_only_errors.server_message(self._exc(f"failed for {_dsn(pw)}"), lambda: _dsn(pw))
        finally:
            backfill_routes._dsn_secrets = saved
        self.assertEqual(got, "_ServerErr")

    def test_a_message_whose_replace_does_nothing_is_still_redacted(self):
        pw = _password()
        msg = _LyingStr(f"near {pw}")
        msg.payload = f"near {pw}"

        class _ServerErr(Exception):
            def __str__(self):
                return msg

        e = _ServerErr()
        e.diag = types.SimpleNamespace(sqlstate="42601")
        got = class_only_errors.server_message(e, lambda: _dsn(pw))
        self.assertIs(type(got), str)
        self.assertNotIn(pw, got)
        self.assertEqual(got, "near [REDACTED]")


class TestFrames(unittest.TestCase):
    def test_a_file_or_function_named_after_the_dsn_is_not_shown(self):
        pw = _password()
        code = compile(f"def f{pw}():\n    raise RuntimeError('x')\n", f"/tmp/{_dsn(pw)}.py", "exec")
        ns = {}
        exec(code, ns)  # noqa: S102 - code compiled at run time is the case under test
        try:
            ns[f"f{pw}"]()
        except RuntimeError as e:
            text = class_only_errors._frames(e)
        self.assertNotIn(pw, text)
        self.assertIn("test_class_only_hostile.py", text)

    def test_code_compiled_under_a_daemon_file_name_shows_no_function_name(self):
        """xreview r5: a function compiled at run time with the filename of a real daemon source file. The
        file exists, but defines no function of that name: the name is not shown."""
        pw = _password()
        filename = os.path.join(class_only_errors._HERE, "class_only_errors.py")
        code = compile(f"def f{pw}():\n    raise RuntimeError('x')\n", filename, "exec")
        ns = {}
        exec(code, ns)  # noqa: S102 - code compiled at run time is the case under test
        try:
            ns[f"f{pw}"]()
        except RuntimeError as e:
            text = class_only_errors._frames(e)
        self.assertNotIn(pw, text)
        self.assertIn("class_only_errors.py:", text)

    def test_a_file_name_under_the_daemon_that_is_no_file_is_not_shown(self):
        pw = _password()
        code = compile("def g():\n    raise RuntimeError('x')\n", os.path.join(class_only_errors._HERE, f"{pw}.py"), "exec")
        ns = {}
        exec(code, ns)  # noqa: S102 - code compiled at run time is the case under test
        try:
            ns["g"]()
        except RuntimeError as e:
            text = class_only_errors._frames(e)
        self.assertNotIn(pw, text)

    def test_plain_frames_still_show(self):
        def inner():
            raise RuntimeError("x")

        try:
            inner()
        except RuntimeError as e:
            text = class_only_errors._frames(e)
        self.assertIn("test_class_only_hostile.py:", text)
        self.assertIn(" inner", text)


@unittest.skipIf(BaseExceptionGroup is None, "no BaseExceptionGroup on this Python")
class TestTheMiddleware(unittest.TestCase):
    def setUp(self):
        self.capture = _Capture()
        logging.getLogger().addHandler(self.capture)
        self.addCleanup(logging.getLogger().removeHandler, self.capture)

    def _call(self, app):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        mw = class_only_errors.ClassOnlyErrors(app, dsn=lambda: _dsn(self.pw))
        scope = {"type": "http", "method": "GET", "path": "/r"}
        err = io.StringIO()
        with redirect_stderr(err):
            try:
                asyncio.run(mw(scope, receive, send))
                raised = None
            except BaseException as e:  # noqa: BLE001
                raised = e
        return sent, raised, err.getvalue()

    def _assert_clean(self, raised, err, sent=()):
        for text in [err, *self.capture.texts, *(repr(m) for m in sent)]:
            self.assertNotIn(self.pw, text)
        if raised is not None:
            self.assertEqual(raised.args, ())
            self.assertIsNone(raised.__cause__)
            self.assertIsNone(raised.__context__, "the original exception rides along as the context")
            self.assertTrue(raised.__suppress_context__)
            text = "".join(traceback.format_exception(type(raised), raised, raised.__traceback__))
            self.assertNotIn(self.pw, text)

    def test_a_base_exception_group_with_a_cancellation_and_a_driver_error(self):
        import psycopg2

        self.pw = _password()
        pw = self.pw

        async def app(scope, receive, send):
            raise BaseExceptionGroup("batch", [KeyboardInterrupt(), psycopg2.OperationalError(_dsn(pw))])

        sent, raised, err = self._call(app)
        self.assertIsInstance(raised, KeyboardInterrupt)
        self._assert_clean(raised, err, sent)

    def test_a_cancellation_still_propagates_fresh(self):
        self.pw = _password()
        pw = self.pw

        async def app(scope, receive, send):
            raise asyncio.CancelledError(_dsn(pw))

        sent, raised, err = self._call(app)
        self.assertIsInstance(raised, asyncio.CancelledError)
        self._assert_clean(raised, err, sent)

    def _call_failing_send(self, app, fail_with):
        """As ``_call``, but the server's ``send`` raises ``fail_with`` (a client gone, say)."""

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            raise fail_with

        mw = class_only_errors.ClassOnlyErrors(app, dsn=lambda: _dsn(self.pw))
        scope = {"type": "http", "method": "GET", "path": "/r"}
        err = io.StringIO()
        with redirect_stderr(err):
            try:
                asyncio.run(mw(scope, receive, send))
                raised = None
            except BaseException as e:  # noqa: BLE001
                raised = e
        return raised, err.getvalue()

    def test_a_send_that_fails_carries_no_driver_error(self):
        """xreview r5: the 500 answer's send raises; nothing escapes holding the driver error (its DSN) as
        context, and the failure is said by class."""
        import psycopg2

        self.pw = _password()
        pw = self.pw

        async def app(scope, receive, send):
            raise psycopg2.OperationalError(_dsn(pw))

        raised, err = self._call_failing_send(app, RuntimeError("client gone"))
        self.assertIsNone(raised)
        self._assert_clean(raised, err)
        self.assertTrue(any("the 500 answer could not be sent (RuntimeError)" in t for t in self.capture.texts))

    def test_a_cancellation_while_sending_propagates_with_no_context(self):
        import psycopg2

        self.pw = _password()
        pw = self.pw

        async def app(scope, receive, send):
            raise psycopg2.OperationalError(_dsn(pw))

        raised, err = self._call_failing_send(app, asyncio.CancelledError())
        self.assertIsInstance(raised, asyncio.CancelledError)
        self._assert_clean(raised, err)

    def test_a_late_cancellation_in_a_large_group_propagates(self):
        """xreview r5: the control-flow search reads the whole tree, past the diagnostic bound."""
        self.pw = _password()
        pw = self.pw
        bound = class_only_errors._SEARCH_MAX

        async def app(scope, receive, send):
            raise BaseExceptionGroup("batch", [*(ValueError(pw) for _ in range(bound + 10)), asyncio.CancelledError()])

        sent, raised, err = self._call(app)
        self.assertIsInstance(raised, asyncio.CancelledError)
        self._assert_clean(raised, err, sent)

    def test_an_interrupt_wins_over_an_earlier_cancellation(self):
        self.pw = _password()

        async def app(scope, receive, send):
            raise BaseExceptionGroup("batch", [asyncio.CancelledError(), KeyboardInterrupt()])

        sent, raised, err = self._call(app)
        self.assertIsInstance(raised, KeyboardInterrupt)
        self._assert_clean(raised, err, sent)

    def test_a_late_exit_in_a_large_group_propagates(self):
        self.pw = _password()
        bound = class_only_errors._SEARCH_MAX

        async def app(scope, receive, send):
            raise BaseExceptionGroup("batch", [*(ValueError("x") for _ in range(bound + 10)), SystemExit(3)])

        _sent, raised, _err = self._call(app)
        self.assertIsInstance(raised, SystemExit)
        self.assertEqual(raised.code, 3)

    def test_a_plain_system_exit_keeps_its_clean_code(self):
        self.pw = _password()

        async def app(scope, receive, send):
            raise SystemExit()

        _sent, raised, _err = self._call(app)
        self.assertIsInstance(raised, SystemExit)
        self.assertIsNone(raised.code)

    def test_system_exit_keeps_an_int_code_only(self):
        self.pw = _password()
        pw = self.pw

        async def app(scope, receive, send):
            raise SystemExit(_dsn(pw))

        _sent, raised, _err = self._call(app)
        self.assertIsInstance(raised, SystemExit)
        self.assertEqual(raised.code, 1)

    def test_a_base_exception_group_without_control_flow_is_answered_500(self):
        import psycopg2

        self.pw = _password()
        pw = self.pw

        class _Odd(BaseException):
            pass

        async def app(scope, receive, send):
            raise BaseExceptionGroup("batch", [_Odd(pw), psycopg2.OperationalError(_dsn(pw))])

        sent, raised, err = self._call(app)
        self.assertIsNone(raised)
        self.assertEqual(sent[0]["status"], 500)
        self._assert_clean(raised, err, sent)

    def test_a_getter_raising_base_exception_while_describing_is_contained(self):
        self.pw = _password()
        pw = self.pw

        class _Meta(type):
            @property
            def __mro__(cls):
                raise KeyboardInterrupt(pw)

        Bad = _Meta("Bad", (Exception,), {})

        async def app(scope, receive, send):
            raise Bad(pw)

        sent, raised, err = self._call(app)
        self.assertIsNone(raised)
        self.assertEqual(sent[0]["status"], 500)
        self._assert_clean(raised, err, sent)


class TestTheSnapshotThread(unittest.TestCase):
    def test_a_base_exception_in_the_refresh_never_reaches_the_thread_hook(self):
        pw = _password()

        class _Odd(BaseException):
            pass

        calls = {"n": 0}

        def compute():
            calls["n"] += 1
            if calls["n"] > 1:
                raise _Odd(_dsn(pw))
            return {"n": 1}

        hooked = []
        saved = threading.excepthook
        threading.excepthook = lambda args: hooked.append(args)
        self.addCleanup(setattr, threading, "excepthook", saved)
        cache = status_snapshot.SnapshotCache(compute, ttl_s=0.0)
        cache.get()
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cache.get()[0], {"n": 1})
            deadline = time.monotonic() + 5
            while cache._refreshing and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(hooked, [])
        self.assertNotIn(pw, err.getvalue())
        self.assertNotIn(pw, cache._last_error or "")


if __name__ == "__main__":
    unittest.main()
