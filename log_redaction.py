"""Every log record the daemon makes has the Postgres DSN and each spelling of its password replaced.

A driver error's message can quote the DSN, password included, and about 40 places log such an error with
its message or traceback (``_log.warning("...: %s", e)``, ``_log.exception(...)``). Rather than rewrite each
one, a log record factory replaces the secrets as each record is made, so every logger and every handler
sees the redacted text: the daemon's loggers, which today reach ``logging.lastResort`` (stderr, journald),
uvicorn's handlers, and any logger or handler added later.

Why a record factory (``logging.setLogRecordFactory``) and not a filter or a new handler:

- A logger's filter sees only records logged on that logger, never those propagated from a child, so it
  would have to sit on every logger, including ones created later.
- ``logging.lastResort`` is not on the root logger's handler list, and adding a handler or calling
  ``basicConfig`` would start emitting INFO lines that are dropped today.
- The factory runs once per record that is going to be emitted, inside ``Logger.makeRecord``, before any
  filter or handler. Levels and handlers are left exactly as they are.

What it changes, and only when a secret is actually present:

- the message: the template and each string argument are redacted in place, keeping ``args`` (uvicorn's
  access formatter unpacks them); if a secret still shows (one formatted from an exception, say), the
  formatted text replaces ``msg`` and ``args`` becomes ``()``;
- the traceback: ``exc_text`` (when already set, and otherwise when the traceback shows a secret) is the
  redacted traceback, which every ``Formatter`` uses as is; ``exc_info`` is then replaced by a
  ``RedactedTraceback`` carrying that text, so a formatter that formats ``exc_info`` itself cannot
  rebuild the original;
- ``stack_info``.

Each record is matched against the needle list AND the patterns (a URI's userinfo password and a
``password=`` value), so a password logged on its own after a ``password=`` is caught even when it is not
the DSN's.

A record with no secret in it is returned untouched, ``args`` included: uvicorn's access formatter unpacks
``args``. The factory never raises, and it fails closed: if a record's message cannot be formatted (bad
arguments, a ``__str__`` that raises), ``msg`` becomes a line naming the error's class and ``args`` becomes
``()``, so logging's own error report (which prints the arguments to stderr) never runs; if redaction
itself fails, the message, traceback and stack are all withheld the same way; if the record cannot even be
built (the factory it wraps raises), a plain record with a class-only message stands in for it.

The needle list (the DSN and each spelling of its password) is built at most once per ``TTL_S`` (60 s), not
per record: uvicorn logs every request.

- ``install`` puts the factory in place first and builds the first list under the rebuild lock: a record
  made meanwhile (the provider's own warning, or another thread's) gets the patterns only, never the
  plain factory. A refresh never makes a record wait: a thread that finds another one rebuilding uses the
  current list.
- A record that the DSN lookup itself makes (it logs when the config cannot be read) uses the current list
  too: the rebuild lock is not re-entrant, so the factory cannot recurse.
- If a rebuild fails, or the provider has no DSN, the last good list is kept; a failure is logged by class
  name only.
- With no good list (the provider failed, or returned None: ``postgres.postgres_dsn`` returns None when it
  cannot read the config), only the patterns apply.

Limits:

- Replacement is exact, as in ``record_db_error``. The spellings are the DSN's own (raw, percent-decoded,
  unescaped) plus the ones a log line is likely to print: percent-encoded (upper- and lower-case hex, with
  and without ``/``), libpq-quoted and backslash-escaped, and Python's ``repr``. Any other transformation
  is not caught.
- The password is replaced at any length. A 1- to 3-character password also rewrites ordinary text that
  contains it; that is the safe side, and such a password is the thing to fix.
- A new DSN is picked up within ``TTL_S``.
- Not covered: fields passed with ``extra=`` (``Logger.makeRecord`` adds them after the factory has run).
  No daemon code passes ``extra=`` as a keyword, and a test fails if a call starts to; that test does not
  see ``extra`` inside ``**kwargs`` or fields added by a ``LoggerAdapter``. A ``LogRecord`` built directly and
  passed to ``handler.handle()`` (it never passes through
  the factory; nothing in the daemon or uvicorn does that); a record factory set after ``install`` that does
  not call the one it replaces; an argument whose ``__str__`` returns something different on each call
  (the record is checked on one rendering). Records made before ``install`` (``main`` installs it at
  import) are not covered either.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Callable, Optional

TTL_S = 60.0

_MARK = "_palace_log_redaction"
_rebuild = threading.Lock()  # not re-entrant: a record the provider makes uses the current list, never recurses
_now = time.monotonic  # tests patch this
# (needles, rebuild due at, no good list because the provider failed), replaced as one tuple so a reader
# never sees one part without the others
_cache: dict = {"entry": ((), float("-inf"), False)}

# The password runs to the LAST "@" of the whitespace-delimited token, quotes included (a raw "@" or "'" in a
# password must not leave any of it showing);
# a key/value value may hold backslash escapes (a backslash and a space is one space), and may be single- or
# double-quoted; an unterminated quoted value runs to the end of the text, a final lone backslash included.
# Over-redacting here is the safe side.
_URI_PASSWORD = re.compile(r"""(\b[a-z][a-z0-9+.-]*://[^:@/\s]*:)\S*@""", re.IGNORECASE)
_KV_PASSWORD = re.compile(
    r"""(\bpassword\s*=\s*)('(?:[^'\\]|\\.)*(?:'|\\?$)|"(?:[^"\\]|\\.)*(?:"|\\?$)|(?:[^\s'"\\]|\\.)+)""",
    re.IGNORECASE | re.DOTALL,
)
_REDACTED = "[REDACTED]"


class RedactedTraceback(Exception):
    """Stands in for a logged exception whose traceback showed a secret; its one argument is the redacted
    traceback text."""


def _spellings(password: str) -> set:
    """The ways a log line may print ``password`` besides as is: percent-encoded, libpq-quoted or escaped,
    and Python's repr."""
    import urllib.parse

    encoded = {urllib.parse.quote(password, safe=""), urllib.parse.quote(password)}
    # lower-case hex is the same password to a URI parser; only the escapes change case, never the letters
    encoded |= {re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), e) for e in encoded}
    escaped = password.replace("\\", "\\\\").replace("'", "\\'")
    return encoded | {escaped, "'" + escaped + "'", escaped.replace(" ", "\\ "), repr(password)[1:-1]}


def _needles(dsn: str) -> tuple:
    """The DSN and every spelling of its password, any length, longest first."""
    from backfill_routes import _dsn_secrets

    found = _dsn_secrets(dsn)
    words = set(found)
    for password in found[1:]:
        words |= _spellings(password)
    words.discard("")
    return tuple(sorted(words, key=len, reverse=True))


def _invalidate() -> None:
    """Rebuild at the next record, keeping the current list until then (tests)."""
    needles, _due, failed = _cache["entry"]
    _cache["entry"] = (needles, float("-inf"), failed)


def _build(provider: Callable[[], Optional[str]]) -> tuple:
    """Rebuild the list from ``provider``; the caller holds ``_rebuild``. Keeps the last good list."""
    needles, _due, failed = _cache["entry"]
    try:
        dsn = provider()
        if dsn:
            needles, failed = _needles(dsn), False
        else:
            failed = not needles  # no DSN and no good list: the patterns alone apply
    except Exception as exc:  # noqa: BLE001 - keep the last good list; say only what kind of failure
        from class_only_errors import class_name

        failed = not needles
        logging.getLogger("palace-daemon.log_redaction").warning(
            "log redaction: DSN lookup failed (%s); keeping the last needle list", class_name(exc)
        )
    entry = (needles, _now() + TTL_S, failed)
    _cache["entry"] = entry
    return entry


def _current(provider: Callable[[], Optional[str]]) -> tuple:
    """(needles, failed): the cached list, rebuilt from ``provider`` at most once per ``TTL_S``."""
    entry = _cache["entry"]
    if _now() < entry[1] or not _rebuild.acquire(blocking=False):  # another thread rebuilding: use this one
        return entry[0], entry[2]
    try:
        entry = _cache["entry"]
        if _now() >= entry[1]:
            entry = _build(provider)
        return entry[0], entry[2]
    finally:
        _rebuild.release()


def _by_needles(needles: tuple) -> Callable[[str], str]:
    from backfill_routes import _redact

    return lambda text: _redact(text, list(needles))


def _by_pattern(text: str) -> str:
    return _KV_PASSWORD.sub(r"\1" + _REDACTED, _URI_PASSWORD.sub(r"\1" + _REDACTED + "@", text))


def _redactor(needles: tuple) -> Callable[[str], str]:
    """The needles (when there is a list), then the patterns: a password the list does not know is still
    caught after ``password=`` or in a URI."""
    if not needles:
        return _by_pattern
    by_needles = _by_needles(needles)
    return lambda text: _by_pattern(by_needles(text))


def _class_line(what: str, exc: BaseException) -> str:
    from class_only_errors import class_name

    return f"[log {what}: {class_name(exc)}]"


def _stand_in(args: tuple, kwargs: dict, exc: BaseException) -> logging.LogRecord:
    """The record could not be built (a lone mapping argument whose truth test raises, say): a plain record
    with the same logger name, level and place, a class-only message, and nothing else."""
    line = _class_line("record not built", exc)
    try:
        name, level, pathname, lineno = args[:4]
        return logging.LogRecord(name, level, pathname, lineno, line, (), None, kwargs.get("func"))
    except Exception:  # noqa: BLE001 - even the name or level was unusable
        return logging.LogRecord("palace-daemon.log_redaction", logging.ERROR, "", 0, line, (), None)


def _withhold(record: logging.LogRecord, exc: BaseException) -> None:
    """Redaction failed: keep nothing that could hold a secret."""
    record.msg, record.args = _class_line("record withheld, redaction failed", exc), ()
    record.exc_info = record.exc_text = record.stack_info = None


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _redact_message(record: logging.LogRecord, redact: Callable[[str], str], flat: str) -> None:
    """Redact the message, keeping ``msg`` and ``args`` apart when that is enough.

    uvicorn's access formatter unpacks ``record.args`` (client, method, path, version, status), so a
    secret in a request path must not turn the record into a flat string. The template and each string
    argument are redacted in place. A number argument is the program's own value, never text taken from
    the DSN, so it is kept even when it spells a short password (status 200, password ``200``): the check
    renders numbers as 0. If the result still shows a secret (one formatted from an exception, say), the
    record falls back to the redacted flat text with no arguments."""
    msg, args = record.msg, record.args
    if isinstance(args, tuple) and isinstance(msg, str):
        record.msg = redact(msg)
        record.args = tuple(redact(a) if isinstance(a, str) else a for a in args)
        try:
            record.getMessage()  # the redacted arguments still fit the template
            check = record.msg % tuple(0 if _is_number(a) else a for a in record.args) if record.args else record.msg
        except Exception:  # noqa: BLE001 - a redacted argument no longer fits the template
            check = None
        if check is not None and redact(check) == check:
            return
    record.msg, record.args = flat, ()


def _scrub(record: logging.LogRecord, redact: Callable[[str], str]) -> None:
    try:
        message = record.getMessage()
    except Exception as exc:  # noqa: BLE001 - fail closed: handleError would print the arguments
        record.msg, record.args = _class_line("message not formatted", exc), ()
    else:
        redacted = redact(message)
        if redacted != message:
            _redact_message(record, redact, redacted)
    if record.exc_text:
        record.exc_text = redact(record.exc_text)
    if record.exc_info:
        text = logging.Formatter().formatException(record.exc_info)
        redacted = redact(text)
        if redacted != text:
            record.exc_text = record.exc_text or redacted
            record.exc_info = (RedactedTraceback, RedactedTraceback(record.exc_text), None)
    if record.stack_info:
        redacted = redact(record.stack_info)
        if redacted != record.stack_info:
            record.stack_info = redacted


def install(provider: Callable[[], Optional[str]]) -> Callable:
    """Build the first list, then wrap the current record factory once. A second call wraps nothing: it
    replaces the DSN provider and rebuilds the list from it."""
    current = logging.getLogRecordFactory()
    if getattr(current, _MARK, False):
        if current.provider is not provider:
            current.provider = provider
            with _rebuild:
                _build(provider)
        return current

    def factory(*args, **kwargs):
        try:
            record = current(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - its text may quote an argument; fail closed
            return _stand_in(args, kwargs, exc)
        try:
            needles, _failed = _current(factory.provider)
            _scrub(record, _redactor(needles))
        except Exception as exc:  # noqa: BLE001 - logging must never fail because of this; fail closed
            try:
                _withhold(record, exc)
            except Exception:  # noqa: BLE001
                record.msg, record.args = "[log record withheld]", ()
                record.exc_info = record.exc_text = record.stack_info = None
        return record

    factory.provider = provider
    setattr(factory, _MARK, True)
    factory.wrapped = current
    # The factory goes in first, under the rebuild lock: a record made while the first list is built (the
    # provider's own warning, or another thread's) cannot take the lock, so it gets the patterns, never the
    # plain factory.
    with _rebuild:
        logging.setLogRecordFactory(factory)
        _build(provider)
    return factory
