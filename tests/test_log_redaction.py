"""Log records and DB-error ring records carry no DSN or password.

A driver error can quote the DSN, password included. About 40 places log such an error with its message
or traceback, and five ``record_db_error`` calls kept its text in the ring buffer unredacted. The daemon
installs a log record factory (``log_redaction``) that replaces the DSN and each spelling of its password
in every record, and the five ring records now pass ``secrets=``.

These tests go through real handlers: ``logging.lastResort`` (the daemon's path today: its loggers have no
handlers, so WARNING and above reach stderr), uvicorn's formatters, and a handler on a parent logger. All
DSNs and passwords here are fake.
"""
from __future__ import annotations

import contextlib
import io
import logging
import os
import re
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

import main  # noqa: E402
import fast_intercept  # noqa: E402
import kg_reader  # noqa: E402

try:  # absent on a tree from before it; the tests that need it then fail on behaviour, not at import
    import log_redaction
except ModuleNotFoundError as exc:  # pragma: no cover
    if exc.name != "log_redaction":  # only log_redaction itself may be missing; any other import error is real
        raise
    log_redaction = None

PASSWORD = "pw/s3cr3t-af33"
PW_MARK = "s3cr3t-af33"  # in every spelling of the password, the DSN included
DSN = "postgresql://palace:pw%2Fs3cr3t-af33@db.invalid:5432/palace"
DRIVER_TEXT = f'connection to server failed: invalid connection string "{DSN}"; password "{PASSWORD}"'
ENV = {"MEMPALACE_POSTGRES_DSN": DSN}


@contextlib.contextmanager
def _daemon_logging_as_deployed():
    """The daemon's logging today: no handler on the root or the palace-daemon loggers, so a WARNING goes
    to ``logging.lastResort`` (stderr). Yields the captured stderr."""
    root = logging.getLogger()
    names = ("palace-daemon", "palace-daemon.kg_reader")
    saved_root = root.handlers[:]
    saved = {n: (logging.getLogger(n).disabled, logging.getLogger(n).level) for n in names}
    root.handlers.clear()
    for n in names:
        logging.getLogger(n).disabled = False
        logging.getLogger(n).setLevel(logging.NOTSET)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(buf):
            yield buf
    finally:
        root.handlers[:] = saved_root
        for n, (disabled, level) in saved.items():
            logging.getLogger(n).disabled = disabled
            logging.getLogger(n).setLevel(level)


@contextlib.contextmanager
def _handler_on(name, formatter, level=logging.DEBUG):
    """A StreamHandler with ``formatter`` on logger ``name``, not propagating; yields its stream."""
    logger = logging.getLogger(name)
    saved = (logger.handlers[:], logger.level, logger.propagate, logger.disabled)
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(formatter)
    logger.handlers[:] = [handler]
    logger.setLevel(level)
    logger.propagate = False
    logger.disabled = False
    try:
        yield buf
    finally:
        logger.handlers[:], logger.level, logger.propagate, logger.disabled = saved


def _driver_error():
    import psycopg2

    return psycopg2.OperationalError(DRIVER_TEXT)


class TestLogLinesThroughRealHandlers(unittest.TestCase):
    def setUp(self):
        if log_redaction is not None:  # the needle list is cached for a minute: load this test's DSN now
            log_redaction._invalidate()

    def test_a_route_local_warning_reaches_last_resort_redacted(self):
        """kg_reader's ``_log.warning("...: %s", e)`` on a failed connect, through lastResort."""
        with patch.dict(os.environ, ENV), patch("psycopg2.connect", side_effect=_driver_error()), \
                _daemon_logging_as_deployed() as err:
            self.assertEqual(kg_reader.read_wings_rooms_postgres(), ({}, []))
        out = err.getvalue()
        self.assertIn("read_wings_rooms_postgres: query failed", out)  # the line is still written
        self.assertIn("[REDACTED]", out)
        self.assertNotIn(PW_MARK, out)

    def test_a_logged_traceback_reaches_last_resort_redacted(self):
        """``_log.exception(...)`` (the drain and startup sites): the traceback quotes the error's text."""
        with patch.dict(os.environ, ENV), _daemon_logging_as_deployed() as err:
            try:
                raise _driver_error()
            except Exception:
                main._log.exception("drain: entry replay raised")
        out = err.getvalue()
        self.assertIn("drain: entry replay raised", out)
        self.assertIn("Traceback", out)
        self.assertIn("OperationalError", out)
        self.assertIn("[REDACTED]", out)
        self.assertNotIn(PW_MARK, out)

    def test_uvicorns_error_handler_writes_it_redacted(self):
        import uvicorn.logging

        fmt = uvicorn.logging.DefaultFormatter("%(levelprefix)s %(message)s", use_colors=False)
        with patch.dict(os.environ, ENV), _handler_on("uvicorn.error", fmt) as out:
            try:
                raise _driver_error()
            except Exception as exc:
                logging.getLogger("uvicorn.error").error("Exception in ASGI application: %s", exc, exc_info=True)
        text = out.getvalue()
        self.assertIn("Exception in ASGI application", text)
        self.assertIn("Traceback", text)
        self.assertNotIn(PW_MARK, text)

    def test_a_record_propagated_from_a_child_reaches_the_parents_handler_redacted(self):
        with patch.dict(os.environ, ENV), \
                _handler_on("palace-daemon", logging.Formatter("%(name)s %(message)s")) as out:
            logging.getLogger("palace-daemon.af3312e5-child").warning("lookup failed: %s", _driver_error())
        text = out.getvalue()
        self.assertIn("palace-daemon.af3312e5-child lookup failed: ", text)
        self.assertNotIn(PW_MARK, text)

    def test_an_access_record_passes_through_unchanged(self):
        """uvicorn's access formatter unpacks ``record.args``: a record with no secret keeps them."""
        import uvicorn.logging

        fmt = uvicorn.logging.AccessFormatter(
            '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False
        )
        seen = []

        class Keep(logging.Filter):
            def filter(self, record):
                seen.append((record.msg, record.args))
                return True

        args = ("127.0.0.1:4567", "GET", "/health", "1.1", 200)
        with patch.dict(os.environ, ENV), _handler_on("uvicorn.access", fmt, logging.INFO) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            logging.getLogger("uvicorn.access").handlers[0].addFilter(Keep())
            logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', *args)
        self.assertEqual(seen, [('%s - "%s %s HTTP/%s" %d', args)])
        self.assertIn('127.0.0.1:4567 - "GET /health HTTP/1.1" 200', out.getvalue())
        self.assertEqual(err.getvalue(), "")  # no logging error

    def test_an_access_record_with_a_secret_in_its_path_keeps_its_args(self):
        """A secret in a request path is redacted inside ``args``: the access line is still written."""
        import uvicorn.logging

        fmt = uvicorn.logging.AccessFormatter(
            '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False
        )
        args = ("127.0.0.1:4567", "GET", "/probe?x=pw%2Fs3cr3t-af33", "1.1", 200)
        with patch.dict(os.environ, ENV), _handler_on("uvicorn.access", fmt, logging.INFO) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', *args)
        self.assertIn('127.0.0.1:4567 - "GET /probe?x=[REDACTED] HTTP/1.1" 200', out.getvalue())
        self.assertNotIn(PW_MARK, out.getvalue())
        self.assertEqual(err.getvalue(), "")  # no logging error

    def test_an_access_record_keeps_its_shape_when_its_status_spells_the_password(self):
        """Password ``200`` and status 200: the number is the program's own, so the five arguments stay and
        the access formatter can unpack them; the password in the path is still redacted."""
        import uvicorn.logging

        fmt = uvicorn.logging.AccessFormatter(
            '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False
        )
        seen = []
        env = {"MEMPALACE_POSTGRES_DSN": "postgresql://palace:200@db.invalid:5432/palace"}
        with patch.dict(os.environ, env), _handler_on("uvicorn.access", fmt, logging.INFO) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            log_redaction._invalidate()
            logging.getLogger("uvicorn.access").handlers[0].addFilter(lambda r: seen.append(r.args) or True)
            logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d',
                                                     "127.0.0.1:4567", "GET", "/health", "1.1", 200)
            logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d',
                                                     "127.0.0.1:4567", "GET", "/items/200", "1.1", 200)
        log_redaction._invalidate()
        self.assertEqual(err.getvalue(), "")  # no logging error
        self.assertEqual([len(a) for a in seen], [5, 5])
        # the record keeps status 200 as a number; the written line is redacted as text (xreview r5)
        self.assertIn('127.0.0.1:4567 - "GET /health HTTP/1.1" [REDACTED]', out.getvalue())
        self.assertIn('127.0.0.1:4567 - "GET /items/[REDACTED] HTTP/1.1" [REDACTED]', out.getvalue())

    def test_a_record_without_a_secret_keeps_its_message_and_args(self):
        with patch.dict(os.environ, ENV), \
                _handler_on("palace-daemon.af3312e5-plain", logging.Formatter("%(message)s")) as out:
            seen = []
            logger = logging.getLogger("palace-daemon.af3312e5-plain")
            logger.handlers[0].addFilter(lambda r: seen.append((r.msg, r.args)) or True)
            logger.warning("plain %s", "value")
        self.assertEqual(seen, [("plain %s", ("value",))])
        self.assertEqual(out.getvalue(), "plain value\n")

    def test_info_from_the_daemon_is_dropped_until_a_root_handler_exists(self):
        """Before the first rerank (no root handler), the factory adds no handler or level: an INFO line from
        the daemon's loggers is not written."""
        self.assertEqual(logging.getLogger("palace-daemon").handlers, [])
        with patch.dict(os.environ, ENV), _daemon_logging_as_deployed() as err:
            main._log.info("af3312e5 info probe %s", DSN)
            main._log.warning("af3312e5 warning probe")
        self.assertNotIn("info probe", err.getvalue())
        self.assertIn("af3312e5 warning probe", err.getvalue())


    def test_after_flashranks_basic_config_info_lines_are_written_redacted(self):
        """FlashRank's ``Ranker`` calls ``logging.basicConfig(INFO)`` when first built: a root stderr handler at
        INFO. The daemon's INFO lines are then written, through it, redacted."""
        root = logging.getLogger()
        saved_level = root.level
        self.addCleanup(root.setLevel, saved_level)
        with patch.dict(os.environ, ENV), _daemon_logging_as_deployed() as err:
            logging.basicConfig(level=logging.INFO)  # as flashrank/Ranker.py does on the first rerank
            self.assertEqual(len(root.handlers), 1)
            main._log.info("af3312e5 info probe %s", DSN)
            main._log.warning("af3312e5 warning probe: %s", _driver_error())
        out = err.getvalue()
        self.assertIn("INFO:palace-daemon:af3312e5 info probe [REDACTED]", out)
        self.assertIn("WARNING:palace-daemon:af3312e5 warning probe: connection to server failed", out)
        self.assertNotIn(PW_MARK, out)

    def _access_line(self, password, path="/health", status=200):
        """One access record through uvicorn's AccessFormatter on a real handler, with ``password`` as the
        DSN's: (the access line, stderr, the record's args as the handler saw them)."""
        import uvicorn.logging

        fmt = uvicorn.logging.AccessFormatter(
            '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False
        )
        seen = []
        env = {"MEMPALACE_POSTGRES_DSN": f"postgresql://palace:{password}@db.invalid:5432/palace"}
        with patch.dict(os.environ, env), _handler_on("uvicorn.access", fmt, logging.INFO) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            log_redaction._invalidate()
            logging.getLogger("uvicorn.access").handlers[0].addFilter(lambda r: seen.append(r.args) or True)
            logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d',
                                                     "127.0.0.1:4567", "GET", path, "1.1", status)
        log_redaction._invalidate()
        return out.getvalue(), err.getvalue(), seen

    def test_an_access_record_keeps_its_shape_when_the_password_is_0(self):
        """Password ``0``: the client address loses its zeros, the status stays 200, the line is written."""
        line, err, seen = self._access_line("0")
        self.assertEqual(err, "")  # no logging error
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]), 5)
        self.assertEqual(seen[0][4], 200)
        self.assertEqual(line.count("\n"), 1)
        self.assertIn(' 127.[REDACTED].[REDACTED].1:4567 - "GET /health HTTP/1.1" 2[REDACTED][REDACTED] OK\n', line)

    def test_an_access_record_keeps_its_shape_when_the_password_is_s(self):
        """Password ``s``: the template's ``%s`` conversions are not touched; the path loses its ``s``."""
        line, err, seen = self._access_line("s", path="/status")
        self.assertEqual(err, "")
        self.assertEqual([len(a) for a in seen], [5])
        self.assertEqual(seen[0][4], 200)
        self.assertEqual(line.count("\n"), 1)
        self.assertIn(' 127.0.0.1:4567 - "GET /[REDACTED]tatu[REDACTED] HTTP/1.1" 200 OK\n', line)

    def test_an_access_record_keeps_its_args_when_a_secret_shows_only_joined(self):
        """Password ``HTTP/1.1``: it shows only when the template's `` HTTP/`` and the version argument are
        joined, so the message falls back to the flat text and the five arguments are kept: the access line
        is still written. The access formatter lays the line out itself from the arguments, so the password
        reappears there; the output pass at ``Handler.format`` redacts it (xreview r5)."""
        line, err, seen = self._access_line("HTTP%2F1.1")
        self.assertEqual(err, "")
        self.assertEqual([len(a) for a in seen], [5])
        self.assertEqual(seen[0][4], 200)
        self.assertEqual(line.count("\n"), 1)
        self.assertNotIn("HTTP/1.1", line)
        self.assertIn(' 127.0.0.1:4567 - "GET /health [REDACTED]" 200 OK\n', line)


class TestTheWrittenLine(unittest.TestCase):
    """xreview r5: what a formatter writes, beyond the record's message."""

    def setUp(self):
        log_redaction._invalidate()

    def tearDown(self):
        log_redaction._invalidate()

    def test_a_secret_hidden_by_the_message_is_not_shown_by_args(self):
        """``%.0s`` renders the DSN as nothing, so the message is clean; ``%(args)s`` would print it."""
        fmt = logging.Formatter("%(message)s|%(args)s")
        with patch.dict(os.environ, ENV), _handler_on("palace-daemon.r5-args", fmt) as out:
            logging.getLogger("palace-daemon.r5-args").warning("probe%.0s", DSN)
        self.assertIn("probe|", out.getvalue())
        self.assertNotIn(PW_MARK, out.getvalue())

    def test_with_patterns_only_an_argument_is_not_shown_out_of_its_context(self):
        """No good list (no DSN): ``password=%s`` is caught in the message by its pattern, but the argument
        alone has no ``password=`` before it, so it must not reach ``%(args)s``."""
        fmt = logging.Formatter("%(message)s|%(args)s")
        unknown = "zq" + secrets.token_hex(6)
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN"}
        with patch.dict(os.environ, env, clear=True), \
                _handler_on("palace-daemon.r5-pattern", fmt) as out:
            factory = logging.getLogRecordFactory()
            saved = factory.provider
            factory.provider = lambda: None
            log_redaction._cache["entry"] = ((), float("-inf"), True)
            try:
                logging.getLogger("palace-daemon.r5-pattern").warning("login password=%s", unknown)
            finally:
                factory.provider = saved
        self.assertIn("login password=[REDACTED]", out.getvalue())
        self.assertNotIn(unknown, out.getvalue())

    def test_a_logger_name_holding_the_password_is_redacted_in_the_line(self):
        fmt = logging.Formatter("%(name)s: %(message)s")
        name = f"palace-daemon.r5-{PASSWORD}"
        with patch.dict(os.environ, ENV), _handler_on(name, fmt) as out:
            logging.getLogger(name).warning("hello")
        self.assertNotIn(PW_MARK, out.getvalue())
        self.assertIn("hello", out.getvalue())

    def test_last_resort_writes_through_the_output_pass(self):
        """``logging.lastResort`` is a Handler too: an ``extra=`` field (added after the factory) that a
        format string does not name never shows, and the message line is redacted."""
        with patch.dict(os.environ, ENV), _daemon_logging_as_deployed() as err:
            main._log.warning("r5 last resort %s", DSN)
        self.assertIn("r5 last resort [REDACTED]", err.getvalue())
        self.assertNotIn(PW_MARK, err.getvalue())

    def test_the_output_pass_is_installed_once_and_never_raises(self):
        self.assertTrue(getattr(logging.Handler.format, log_redaction._MARK, False))
        before = logging.Handler.format
        log_redaction.install(logging.getLogRecordFactory().provider)
        self.assertIs(logging.Handler.format, before)
        with patch.object(log_redaction, "_redactor", side_effect=RuntimeError("boom " + PASSWORD)), \
                _handler_on("palace-daemon.r5-boom", logging.Formatter("%(message)s")) as out:
            logging.getLogger("palace-daemon.r5-boom").warning("x")
        self.assertIn("[log line withheld, redaction failed: RuntimeError]", out.getvalue())
        self.assertNotIn(PW_MARK, out.getvalue())

    def test_a_formatter_that_raises_withholds_the_line_and_logging_prints_no_report(self):
        """xreview r6: a field the format string names whose ``str()`` raises, quoting the DSN. The factory
        cannot see that field; the formatter raises; logging's error report would print the exception. The
        output pass catches the formatter itself: one class-only line, nothing on stderr."""

        class Credential:
            def __str__(self):
                raise ValueError("could not render " + DSN)

        fmt = logging.Formatter("%(message)s %(credential)s")
        err = io.StringIO()
        with patch.dict(os.environ, ENV), _handler_on("palace-daemon.r6-fmt", fmt) as out, \
                contextlib.redirect_stderr(err):
            logging.getLogger("palace-daemon.r6-fmt").warning("hello", extra={"credential": Credential()})
        self.assertEqual(out.getvalue(), "[log line withheld, formatting failed: ValueError]\n")
        self.assertEqual(err.getvalue(), "", "logging's error report ran")
        self.assertNotIn(PW_MARK, out.getvalue() + err.getvalue())

    def test_a_named_extra_field_is_redacted_in_the_written_line(self):
        """xreview r6: an ``extra=`` field the format string names, holding the DSN: the factory does not
        clean extra fields, so only the output pass can; the line is written, redacted."""
        fmt = logging.Formatter("%(message)s via %(credential)s")
        with patch.dict(os.environ, ENV), _handler_on("palace-daemon.r6-extra", fmt) as out:
            logging.getLogger("palace-daemon.r6-extra").warning("connect", extra={"credential": DSN})
        self.assertIn("connect via ", out.getvalue())
        self.assertIn("[REDACTED]", out.getvalue())
        self.assertNotIn(PW_MARK, out.getvalue())

    def test_a_non_str_access_template_keeps_its_arguments(self):
        """A template object whose ``str()`` is uvicorn's access template, with a secret in the path: the
        five arguments stay, the line is written, and no logging error is printed."""
        import uvicorn.logging

        class Template:
            def __str__(self):
                return '%s - "%s %s HTTP/%s" %d'

        fmt = uvicorn.logging.AccessFormatter(
            '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False
        )
        seen = []
        with patch.dict(os.environ, ENV), _handler_on("uvicorn.access", fmt, logging.INFO) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            log_redaction._invalidate()
            logging.getLogger("uvicorn.access").handlers[0].addFilter(lambda r: seen.append(r.args) or True)
            logging.getLogger("uvicorn.access").info(Template(), "127.0.0.1:4567", "GET", f"/x/{PASSWORD}", "1.1", 200)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual([len(a) for a in seen], [5])
        self.assertEqual(out.getvalue().count("\n"), 1)
        self.assertIn('127.0.0.1:4567 - "GET /x/[REDACTED] HTTP/1.1" 200', out.getvalue())


class TestTheFactory(unittest.TestCase):
    """The factory on its own, installed over a plain one and put back afterwards."""

    def setUp(self):
        self.assertIsNotNone(log_redaction, "log_redaction is missing")
        self.saved = logging.getLogRecordFactory()
        self.addCleanup(logging.setLogRecordFactory, self.saved)
        logging.setLogRecordFactory(logging.LogRecord)
        log_redaction._cache["entry"] = ((), float("-inf"), False)
        self.clock = [1000.0]
        patcher = patch.object(log_redaction, "_now", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make(self, msg, args=(), exc_info=None, sinfo=None):
        return logging.getLogRecordFactory()("af3312e5", logging.WARNING, __file__, 1, msg, args, exc_info,
                                             None, sinfo)

    def test_a_message_that_cannot_be_formatted_is_withheld_by_class(self):
        log_redaction.install(lambda: DSN)

        class BadStr:
            def __str__(self):
                raise ValueError(PASSWORD)

        record = self._make("%d", (PASSWORD,))  # the password is the argument that does not fit
        self.assertEqual(record.args, ())
        self.assertIn("TypeError", record.msg)
        self.assertNotIn(PW_MARK, record.getMessage())
        record = self._make(BadStr())
        self.assertIn("ValueError", record.getMessage())
        self.assertNotIn(PW_MARK, record.getMessage())

    def test_logging_never_prints_the_arguments_of_an_unformattable_message(self):
        log_redaction.install(lambda: DSN)
        with _handler_on("af3312e5.bad", logging.Formatter("%(message)s")) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            logging.getLogger("af3312e5.bad").warning("%d", PASSWORD)  # must not raise
        self.assertNotIn(PW_MARK, err.getvalue())  # handleError would print "Arguments: (...)"
        self.assertNotIn("--- Logging error ---", err.getvalue())
        self.assertIn("TypeError", out.getvalue())
        self.assertNotIn(PW_MARK, out.getvalue())

    def test_a_failure_inside_the_factory_fails_closed(self):
        log_redaction.install(lambda: DSN)
        with patch.object(log_redaction, "_scrub", side_effect=RuntimeError("scrub broke")):
            record = self._make("connect %s", (DSN,), exc_info=(ValueError, ValueError(DSN), None),
                                sinfo=f"Stack: {DSN}")
        self.assertEqual(record.args, ())
        self.assertIn("RuntimeError", record.msg)
        self.assertNotIn(PW_MARK, record.getMessage())
        self.assertIsNone(record.exc_info)
        self.assertIsNone(record.exc_text)
        self.assertIsNone(record.stack_info)

    def test_string_args_are_redacted_in_place_and_others_by_their_rendering(self):
        log_redaction.install(lambda: DSN)
        record = self._make("connect %s as %s", (DSN, "palace"))
        self.assertEqual((record.msg, record.args), ("connect %s as %s", ("[REDACTED]", "palace")))
        record = self._make("connect failed: %s", (_driver_error(),))  # the secret is in an exception's text
        self.assertEqual(record.msg, "connect failed: %s")
        self.assertEqual(len(record.args), 1)
        self.assertIsInstance(record.args[0], str)
        self.assertNotIn(PW_MARK, record.args[0])
        self.assertIn("connect failed: connection to server failed", record.getMessage())

    def test_stack_info_is_redacted(self):
        log_redaction.install(lambda: DSN)
        record = self._make("m", sinfo=f'Stack (most recent call last):\n  connect("{DSN}")')
        self.assertNotIn(PW_MARK, record.stack_info)
        self.assertIn("[REDACTED]", record.stack_info)

    def test_a_provider_that_logs_does_not_recurse(self):
        calls = []

        def provider():
            calls.append(1)
            logging.getLogger("af3312e5.provider").warning("config lookup failed")
            return DSN

        with _handler_on("af3312e5.provider", logging.Formatter("%(message)s")) as inner, \
                _handler_on("af3312e5.outer", logging.Formatter("%(message)s")) as outer:
            log_redaction.install(provider)
            self.clock[0] += 61  # the next record refreshes the list, and the provider logs while it does
            logging.getLogger("af3312e5.outer").warning("connect failed: %s", DRIVER_TEXT)
        self.assertEqual(len(calls), 2)
        self.assertEqual(inner.getvalue(), "config lookup failed\n" * 2)
        self.assertNotIn(PW_MARK, outer.getvalue())

    def test_a_secret_the_provider_logs_while_the_first_list_is_built_is_redacted(self):
        """The provider runs inside ``install``; its warning must not reach a handler in the clear."""
        pw = "pw-" + secrets.token_hex(6)

        def provider():
            logging.getLogger("af3312e5.boot").warning("config read failed: password=%s host=h", pw)
            return DSN

        with _handler_on("af3312e5.boot", logging.Formatter("%(message)s")) as out:
            log_redaction.install(provider)
        self.assertIn("config read failed: password=[REDACTED] host=h", out.getvalue())
        self.assertNotIn(pw, out.getvalue())

    def test_a_record_made_while_another_thread_builds_the_list_is_redacted(self):
        """Thread A's record starts a rebuild whose provider blocks; thread B logs meanwhile."""
        armed, entered, release = [False], threading.Event(), threading.Event()

        def provider():
            if armed[0]:
                entered.set()
                release.wait(10)
            return DSN

        log_redaction.install(provider)
        armed[0] = True
        self.clock[0] += 61  # A's record finds the list due
        seen = {}
        a = threading.Thread(target=lambda: seen.update(a=self._make("thread A: %s", (DSN,)).getMessage()))
        a.start()
        try:
            deadline = time.monotonic() + 5
            while not entered.is_set() and a.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(entered.is_set(), "thread A never started the rebuild")
            b = self._make("thread B: %s", (DSN,)).getMessage()
        finally:
            release.set()
            a.join(10)
        self.assertNotIn(PW_MARK, b)
        self.assertIn("thread B: [REDACTED]", b)
        self.assertNotIn(PW_MARK, seen["a"])

    def test_with_no_good_list_a_failed_provider_falls_back_to_patterns(self):
        def broken():
            raise RuntimeError(f"config broke: {DSN}")

        answers = [broken, lambda: DSN]
        with _handler_on("palace-daemon.log_redaction", logging.Formatter("%(message)s")) as warned:
            log_redaction.install(lambda: answers.pop(0)())
        uri = self._make("connect failed: %s", (DSN,)).getMessage()
        kv = self._make("connect failed: host=db.invalid password=pw-s3cr3t-af33 dbname=palace").getMessage()
        access = ("127.0.0.1:4567", "GET", "/health", "1.1", 200)
        plain = self._make('%s - "%s %s HTTP/%s" %d', access)
        self.assertEqual(uri, "connect failed: postgresql://palace:[REDACTED]@db.invalid:5432/palace")
        self.assertEqual(kv, "connect failed: host=db.invalid password=[REDACTED] dbname=palace")
        self.assertEqual(plain.args, access)
        at = self._make("dsn %s", ("postgresql://palace:s3cr3t-af33@tail-af33@db.invalid:5432/palace",)).getMessage()
        self.assertEqual(at, "dsn postgresql://palace:[REDACTED]@db.invalid:5432/palace")  # a raw "@" in it
        for pw in ("s3cr3t'af33", "s3cr3t'af33@tail-af33", 's3cr3t"af33'):  # quotes in it, with or without "@"
            quoted = self._make("dsn %s", (f"postgresql://palace:{pw}@db.invalid:5432/palace",)).getMessage()
            self.assertEqual(quoted, "dsn postgresql://palace:[REDACTED]@db.invalid:5432/palace", pw)
        for user in ("pal'ace", 'pal"ace'):  # quotes in the username
            quoted = self._make("dsn %s", (f"postgresql://{user}:s3cr3t-af33@db.invalid:5432/palace",)).getMessage()
            self.assertEqual(quoted, f"dsn postgresql://{user}:[REDACTED]@db.invalid:5432/palace", user)
        base = "postgresql://palace:s3cr3t-af33@db.invalid:5432/palace"
        query = self._make("dsn %s", (base + "?sslmode=require",)).getMessage()
        self.assertEqual(query, "dsn postgresql://palace:[REDACTED]@db.invalid:5432/palace?sslmode=require")
        # A query with its own "@": the match runs to that last "@", so the host and path are redacted too.
        # Accepted over-redaction for a fallback; the password never shows.
        query_at = self._make("dsn %s", (base + "?application_name=a@b",)).getMessage()
        self.assertEqual(query_at, "dsn postgresql://palace:[REDACTED]@b")
        escaped = self._make("host=db.invalid password=s3cr3t-af33\\ tail-af33 dbname=palace").getMessage()
        self.assertEqual(escaped, "host=db.invalid password=[REDACTED] dbname=palace")  # an escaped space
        self.assertIn("DSN lookup failed (RuntimeError)", warned.getvalue())
        self.assertNotIn(PW_MARK, warned.getvalue())
        self.clock[0] += 61  # a good build replaces the patterns with the exact list
        self.assertNotIn(PW_MARK, self._make("bare %s", (PASSWORD,)).getMessage())
        self.assertEqual(answers, [])

    def test_installing_twice_wraps_once(self):
        first = log_redaction.install(lambda: None)
        second = log_redaction.install(lambda: DSN)
        self.assertIs(first, second)
        self.assertIs(logging.getLogRecordFactory(), first)
        self.assertIs(first.wrapped, logging.LogRecord)
        self.assertNotIn(PW_MARK, self._make("x %s", (DSN,)).getMessage())  # the second provider is used

    def test_a_thousand_records_in_one_ttl_call_the_provider_once(self):
        calls = []
        log_redaction.install(lambda: calls.append(1) or DSN)
        for i in range(1000):
            self.clock[0] += 0.05  # 50 s in all, inside one 60 s TTL
            self.assertNotIn(PW_MARK, self._make("req %d %s", (i, DSN)).getMessage())
        self.assertEqual(len(calls), 1)

    def test_the_list_is_rebuilt_after_the_ttl(self):
        dsns = [DSN, DSN.replace("af33", "af34")]
        calls = []

        def provider():
            calls.append(1)
            return dsns[len(calls) - 1]

        log_redaction.install(provider)
        self.assertNotIn(PW_MARK, self._make("x %s", (DSN,)).getMessage())
        self.clock[0] += 30
        self._make("inside the TTL")
        self.assertEqual(len(calls), 1)
        self.clock[0] += 31
        record = self._make("x %s", (dsns[1],))
        self.assertEqual(len(calls), 2)
        self.assertNotIn("s3cr3t-af34", record.getMessage())

    def test_a_failed_rebuild_keeps_the_last_good_list(self):
        def broken():
            raise RuntimeError(f"config broke: {DSN}")

        answers = [lambda: DSN, broken, lambda: None]
        log_redaction.install(lambda: answers.pop(0)())
        with _handler_on("palace-daemon.log_redaction", logging.Formatter("%(message)s")) as warned:
            self.clock[0] += 61
            failed = self._make("after a failed rebuild: %s", (PASSWORD,))  # the bare password: only the list has it
            self.clock[0] += 61
            empty = self._make("after a rebuild with no DSN: %s", (PASSWORD,))
        self.assertNotIn(PW_MARK, failed.getMessage())
        self.assertNotIn(PW_MARK, empty.getMessage())
        self.assertEqual(answers, [])
        self.assertIn("DSN lookup failed (RuntimeError)", warned.getvalue())
        self.assertNotIn(PW_MARK, warned.getvalue())
        self.assertNotIn("config broke", warned.getvalue())

    def test_a_short_password_is_redacted_at_any_length(self):
        for n in (1, 2, 3):
            short = "".join(secrets.choice("QXZJ") for _ in range(n))  # letters in neither the text nor the mark
            dsn = f"postgresql://u:{short}@db.invalid/db"
            log_redaction.install(lambda dsn=dsn: dsn)
            self.assertEqual(self._make("password=%s", (short,)).getMessage(), "password=[REDACTED]", n)
            self.assertEqual(self._make("bare %s", (short,)).getMessage(), "bare [REDACTED]", n)
            self.assertEqual(self._make("dsn %s", (dsn,)).getMessage(), "dsn [REDACTED]", n)

    def test_the_patterns_run_alongside_the_needles(self):
        log_redaction.install(lambda: DSN)
        other = "pw-" + secrets.token_hex(6)  # a password that is not the DSN's
        self.assertEqual(self._make("password=%s", (other,)).getMessage(), "password=[REDACTED]")
        self.assertEqual(self._make("dsn %s", (f"postgresql://u:{other}@db.invalid/db",)).getMessage(),
                         "dsn postgresql://u:[REDACTED]@db.invalid/db")

    def test_the_percent_encoded_and_quoted_spellings_are_redacted(self):
        import urllib.parse

        mark = secrets.token_hex(6)
        pw = f"{mark} Pass a'b\\c/d@e:f%"  # upper-case letters: the lower-case-hex spelling must keep them
        quoted = "'" + pw.replace("\\", "\\\\").replace("'", "\\'") + "'"
        log_redaction.install(lambda: f"host=db.invalid password={quoted} dbname=palace")
        enc = urllib.parse.quote(pw, safe="")
        spellings = {
            "percent-encoded": enc,
            "percent-encoded, / kept": urllib.parse.quote(pw),
            "percent-encoded, lower-case hex": re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), enc),
            "quoted": quoted,
            "quoted, inner": quoted[1:-1],
            "escaped, unquoted": pw.replace("\\", "\\\\").replace("'", "\\'").replace(" ", "\\ "),
            "repr": repr(pw)[1:-1],
        }
        for name, spelling in spellings.items():
            self.assertNotIn(mark, self._make("bare %s", (spelling,)).getMessage(), name)
        other = enc.lower()  # letters lower-cased too: a different password, so it stays (the list is exact)
        self.assertEqual(self._make("bare %s", (other,)).getMessage(), "bare " + other)
        uri = f"postgresql://u:{urllib.parse.quote(pw, safe='')}@db.invalid/db"
        self.assertNotIn(mark, self._make("as a URI: %s", (uri,)).getMessage())

    def test_the_patterns_take_double_quoted_and_unterminated_values(self):
        log_redaction.install(lambda: None)
        pw = "pw-" + secrets.token_hex(6)
        for text in (f'password="{pw}" dbname=palace', f"password='{pw}", f'password="{pw}',
                     f'password="{pw} with \\" more" dbname=palace',
                     f'password="{pw}\\', f"password='{pw}\\", f"password={pw}\\"):  # a dangling escape
            out = self._make("dsn %s", (text,)).getMessage()
            self.assertNotIn(pw, out, text.replace(pw, "<pw>"))
            self.assertIn("password=[REDACTED]", out)

    def test_a_bare_value_takes_a_final_backslash(self):
        log_redaction.install(lambda: None)
        pw = "pw-" + secrets.token_hex(6)
        for text in (f"password={pw}\\", "password=\\", f"password={pw}\\ more"):  # "\ " is an escaped space
            self.assertEqual(self._make("dsn %s", (text,)).getMessage(), "dsn password=[REDACTED]",
                             text.replace(pw, "<pw>"))
        self.assertEqual(self._make("dsn %s", (f"password={pw}\\ dbname=palace x",)).getMessage(),
                         "dsn password=[REDACTED] x")

    def test_a_number_that_renders_the_password_is_redacted(self):
        """No number is exempt for being a number: one whose rendering shows the password becomes the
        redacted text under %s."""
        numeric = "".join(secrets.choice("123456789") for _ in range(20))
        log_redaction.install(lambda: f"postgresql://palace:{numeric}@db.invalid/palace")
        record = self._make("database credential: %d", (int(numeric),))
        self.assertEqual(record.getMessage(), "database credential: [REDACTED]")
        self.assertEqual((record.msg, record.args), ("database credential: %s", ("[REDACTED]",)))
        log_redaction.install(lambda: "postgresql://palace:31.41@db.invalid/palace")
        self.assertEqual(self._make("took %.2f s", (31.41,)).getMessage(), "took [REDACTED] s")
        record = self._make("took %.2f s", (31.4159,))  # prints 31.42, but the argument itself holds 31.41
        self.assertEqual((record.getMessage(), record.args), ("took 31.42 s", ()))  # %(args)s cannot show it
        log_redaction.install(lambda: "postgresql://palace:ff@db.invalid/palace")
        self.assertEqual(self._make("flags %x", (255,)).getMessage(), "flags [REDACTED]")
        log_redaction.install(lambda: "postgresql://palace:200@db.invalid/palace")
        # status 200 outside uvicorn's access logger is not exempt
        self.assertEqual(self._make("status %d", (200,)).getMessage(), "status [REDACTED]")
        record = self._make("status %d", (404,))
        self.assertEqual((record.msg, record.args), ("status %d", (404,)))  # no secret: untouched

    def test_a_one_letter_password_leaves_the_conversions_alone(self):
        log_redaction.install(lambda: "postgresql://palace:s@db.invalid/palace")
        record = self._make('%s - "%s %s" %d', ("as", "GET", "/x", 200))
        self.assertEqual(record.msg, '%s - "%s %s" %d')  # no "%[REDACTED]"
        self.assertEqual(record.args, ("a[REDACTED]", "GET", "/x", 200))
        self.assertEqual(record.getMessage(), 'a[REDACTED] - "GET /x" 200')

    def test_a_secret_made_only_by_joining_keeps_the_args_and_flattens_the_text(self):
        log_redaction.install(lambda: "postgresql://palace:ab@db.invalid/palace")
        record = self._make("%s%s 100%%", ("a", "b"))
        self.assertEqual(record.getMessage(), "[REDACTED] 100%")
        self.assertEqual(record.args, ())  # not an access record: its arguments are dropped (xreview r5)

    def test_a_record_that_cannot_be_built_is_replaced_by_a_class_only_one(self):
        import collections.abc

        class Raises(collections.abc.Mapping):  # LogRecord tests a lone mapping argument's truth
            def __getitem__(self, key):
                raise KeyError(key)

            def __iter__(self):
                return iter(())

            def __len__(self):
                return 0

            def __bool__(self):
                raise ValueError(PASSWORD)

        log_redaction.install(lambda: DSN)
        record = self._make("x %(a)s", (Raises(),), exc_info=(ValueError, ValueError(DSN), None), sinfo=DSN)
        self.assertIsInstance(record, logging.LogRecord)
        self.assertEqual(record.args, ())
        self.assertIn("ValueError", record.getMessage())
        self.assertNotIn(PW_MARK, record.getMessage())
        self.assertIsNone(record.exc_info)
        self.assertIsNone(record.exc_text)
        self.assertIsNone(record.stack_info)
        self.assertEqual((record.name, record.levelno), ("af3312e5", logging.WARNING))

    def test_no_logging_call_outside_the_tests_passes_extra(self):
        """``extra=`` fields are set by ``makeRecord`` after the factory runs, so they are never scrubbed.
        This finds a call that passes ``extra=`` as a keyword; it does not see ``extra`` inside ``**kwargs``
        or fields a ``LoggerAdapter`` adds."""
        import ast

        methods = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}

        def calls_with_extra(source):
            return [n.lineno for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and n.func.attr in methods
                    and any(k.arg == "extra" for k in n.keywords)]

        self.assertEqual(calls_with_extra('log.warning("x %s", 1, extra={"a": 1})\nlog.info("y")'), [1])  # control
        found, scanned = [], 0
        for top, dirs, files in os.walk(_ROOT):
            dirs[:] = [d for d in dirs if not d.startswith((".", "_")) and d not in ("tests", "venv", "node_modules")]
            for f in files:
                if f.endswith(".py"):
                    path = os.path.join(top, f)
                    with open(path, encoding="utf-8") as fh:
                        source = fh.read()
                    scanned += 1
                    found += [f"{os.path.relpath(path, _ROOT)}:{n}" for n in calls_with_extra(source)]
        self.assertGreater(scanned, 20)  # the walk saw the daemon's modules
        self.assertEqual(found, [])

    def test_no_dsn_falls_back_to_patterns(self):
        log_redaction.install(lambda: None)
        self.assertEqual(self._make("x %s", (DSN,)).getMessage(),
                         "x postgresql://palace:[REDACTED]@db.invalid:5432/palace")
        self.assertEqual(self._make("host=db.invalid password=%s", (PASSWORD,)).getMessage(),
                         "host=db.invalid password=[REDACTED]")

    def test_an_exc_text_already_set_is_redacted(self):
        def base(*args, **kwargs):
            record = logging.LogRecord(*args, **kwargs)
            record.exc_text = f"Traceback (most recent call last):\nOperationalError: {DRIVER_TEXT}"
            return record

        logging.setLogRecordFactory(base)
        log_redaction.install(lambda: DSN)
        record = self._make("m")
        self.assertNotIn(PW_MARK, record.exc_text)
        self.assertIn("OperationalError", record.exc_text)

    def test_exc_info_cannot_regenerate_the_traceback(self):
        log_redaction.install(lambda: DSN)
        err = _driver_error()
        try:
            raise err
        except type(err):
            record = self._make("connect failed", exc_info=sys.exc_info())
        self.assertTrue(record.exc_info)
        self.assertNotIn(PW_MARK, record.exc_text)
        self.assertIn("OperationalError", record.exc_text)
        self.assertNotIn(PW_MARK, logging.Formatter().formatException(record.exc_info))

        class Regenerates(logging.Formatter):  # a formatter that ignores exc_text and formats exc_info itself
            def format(self, record):
                return record.getMessage() + "\n" + self.formatException(record.exc_info)

        with _handler_on("af3312e5.regen", Regenerates()) as out:
            try:
                raise err
            except type(err):
                logging.getLogger("af3312e5.regen").exception("connect failed")
        self.assertIn("connect failed", out.getvalue())
        self.assertNotIn(PW_MARK, out.getvalue())


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *a, **k):
        raise _driver_error()


class _FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor()

    def close(self):
        pass


class TestRingRecordsAreRedacted(unittest.TestCase):
    """The five ``record_db_error`` calls that had no ``secrets=``."""

    def setUp(self):
        main._DB_ERROR_LOG.clear()

    def _preview(self):
        self.assertEqual(len(main._DB_ERROR_LOG), 1)
        return main._DB_ERROR_LOG[0][2]

    def _assert_redacted(self):
        preview = self._preview()
        self.assertIn("[REDACTED]", preview)
        self.assertNotIn(PW_MARK, preview)

    def _connect_fails(self, call):
        import psycopg2

        with patch.dict(os.environ, ENV), patch("psycopg2.connect", side_effect=_driver_error()), \
                _daemon_logging_as_deployed():
            with self.assertRaises(psycopg2.OperationalError):
                call()
        self._assert_redacted()

    def test_fast_status_payload_connect(self):
        self._connect_fails(fast_intercept.fast_status_payload)

    def test_fast_taxonomy_connect(self):
        self._connect_fails(fast_intercept.fast_mcp_get_taxonomy_payload)

    def test_fast_list_connect(self):
        self._connect_fails(fast_intercept.fast_list_payload)

    def test_fast_list_query(self):
        import psycopg2

        with patch.dict(os.environ, ENV), patch("psycopg2.connect", return_value=_FakeConn()), \
                _daemon_logging_as_deployed():
            with self.assertRaises(psycopg2.OperationalError):
                fast_intercept.fast_list_payload()
        self._assert_redacted()

    def test_kg_reader_wings_rooms_connect(self):
        with patch.dict(os.environ, ENV), patch("psycopg2.connect", side_effect=_driver_error()), \
                _daemon_logging_as_deployed():
            kg_reader.read_wings_rooms_postgres()
        self._assert_redacted()


if __name__ == "__main__":
    unittest.main()
