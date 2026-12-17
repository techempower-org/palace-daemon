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

- the message: the formatted text replaces ``msg``, and ``args`` becomes ``()``;
- the traceback: ``exc_text`` is set to the redacted traceback, which every ``Formatter`` uses as is;
- ``stack_info``.

A record with no secret in it is returned untouched, ``args`` included: uvicorn's access formatter unpacks
``args``. The factory never raises: if a record's message cannot be formatted (bad arguments, a ``__str__``
that raises), the record is left as it was, for logging's own error handling. A record made while the
factory is already running in the same thread (the DSN lookup logs when the config cannot be read) passes
through untouched, so the factory cannot recurse.

Limits:

- Replacement is exact, as in ``record_db_error``: a spelling the text transforms further is not caught.
- A ``LogRecord`` built directly, not through a ``Logger``, does not pass through the factory. Nothing in
  the daemon or uvicorn does that.
- A record whose message cannot be formatted is left as it was, so logging's own error report (which
  prints the message and its arguments to stderr) is unchanged too.
- Needles shorter than ``MIN_NEEDLE`` (4) characters are not used: replacing a 1- to 3-character password
  everywhere would rewrite ordinary text. The whole DSN, which contains it, is still replaced.

Cost: the needle list (the DSN and each spelling of its password) is built at most once per ``TTL_S``
(60 s), not per record: uvicorn logs every request. If a rebuild fails, or the provider has no DSN, the
last good list is kept, so a provider failure never lets a record through unredacted that the last list
would have caught; a failure is logged once per rebuild, by class name only.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

TTL_S = 60.0
MIN_NEEDLE = 4

_MARK = "_palace_log_redaction"
_busy = threading.local()
_rebuild = threading.Lock()
_now = time.monotonic  # tests patch this
# (needles, rebuild due at), replaced as one tuple so a reader never sees one without the other
_cache: dict = {"entry": ((), float("-inf"))}


def _invalidate() -> None:
    """Rebuild at the next record, keeping the current needles until then (a new provider, or tests)."""
    _cache["entry"] = (_cache["entry"][0], float("-inf"))


def _needles(provider: Callable[[], Optional[str]]) -> tuple:
    """The strings to replace: the cached list, rebuilt from ``provider`` at most once per ``TTL_S``."""
    needles, due = _cache["entry"]
    if _now() < due or not _rebuild.acquire(blocking=False):  # another thread rebuilding: use the current list
        return needles
    try:
        needles, due = _cache["entry"]
        if _now() < due:
            return needles
        try:
            dsn = provider()
            if dsn:
                from backfill_routes import _dsn_secrets

                needles = tuple(s for s in _dsn_secrets(dsn) if len(s) >= MIN_NEEDLE)
        except Exception as exc:  # noqa: BLE001 - keep the last good list; say only what kind of failure
            from class_only_errors import class_name

            logging.getLogger("palace-daemon.log_redaction").warning(
                "log redaction: DSN lookup failed (%s); keeping the last needle list", class_name(exc)
            )
        _cache["entry"] = (needles, _now() + TTL_S)
        return needles
    finally:
        _rebuild.release()


def _scrub(record: logging.LogRecord, secrets: tuple) -> None:
    from backfill_routes import _redact

    message = record.getMessage()  # if this raises, the factory returns the record untouched
    redacted = _redact(message, list(secrets))
    if redacted != message:
        record.msg, record.args = redacted, ()
    if record.exc_info and not record.exc_text:
        text = logging.Formatter().formatException(record.exc_info)
        redacted = _redact(text, list(secrets))
        if redacted != text:
            record.exc_text = redacted
    if record.stack_info:
        redacted = _redact(record.stack_info, list(secrets))
        if redacted != record.stack_info:
            record.stack_info = redacted


def install(provider: Callable[[], Optional[str]]) -> Callable:
    """Wrap the current record factory once. A second call wraps nothing; it only replaces the DSN provider."""
    current = logging.getLogRecordFactory()
    if getattr(current, _MARK, False):
        if current.provider is not provider:
            current.provider = provider
            _invalidate()
        return current

    def factory(*args, **kwargs):
        record = current(*args, **kwargs)
        if getattr(_busy, "on", False):
            return record
        _busy.on = True
        try:
            needles = _needles(factory.provider)
            if needles:
                _scrub(record, needles)
        except Exception:  # noqa: BLE001 - logging must never fail because of this
            pass
        finally:
            _busy.on = False
        return record

    factory.provider = provider
    _invalidate()
    setattr(factory, _MARK, True)
    factory.wrapped = current
    logging.setLogRecordFactory(factory)
    return factory
