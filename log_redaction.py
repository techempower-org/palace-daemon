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
- the traceback: ``exc_text`` is set to the redacted traceback, which every ``Formatter`` uses as is;
- ``stack_info``.

A record with no secret in it is returned untouched, ``args`` included: uvicorn's access formatter unpacks
``args``. The factory never raises: if a record's message cannot be formatted (bad arguments, a ``__str__``
that raises), the record is left as it was, for logging's own error handling.

The needle list (the DSN and each spelling of its password) is built at most once per ``TTL_S`` (60 s), not
per record: uvicorn logs every request.

- ``install`` builds the first list before the factory is in place, so no record is ever made against an
  empty list because another thread was still building it. A refresh never makes a record wait: a thread
  that finds another one rebuilding uses the current list.
- A record that the DSN lookup itself makes (it logs when the config cannot be read) uses the current list
  too: the rebuild lock is not re-entrant, so the factory cannot recurse.
- If a rebuild fails, or the provider has no DSN, the last good list is kept; a failure is logged by class
  name only.
- If the provider failed and there is no good list yet, the factory cannot know the DSN, so it falls back
  to replacing what looks like a password: the userinfo password of a URI (``scheme://user:...@``) and a
  ``password=`` value. The daemon's provider (``postgres.postgres_dsn``) does not raise; it returns None
  when it cannot read the config, which means the daemon has no DSN to connect with either.

Limits:

- Replacement is exact, as in ``record_db_error``: a spelling the text transforms further is not caught.
- Needles shorter than ``MIN_NEEDLE`` (4) characters are not used: replacing a 1- to 3-character password
  everywhere would rewrite ordinary text. The whole DSN, which contains it, is still replaced.
- A new DSN is picked up within ``TTL_S``.
- A ``LogRecord`` built directly, not through a ``Logger``, does not pass through the factory. Nothing in
  the daemon or uvicorn does that. Records made before ``install`` (``main`` installs it at import) are not
  covered.
- A record whose message cannot be formatted is left as it was, so logging's own error report (which
  prints the message and its arguments to stderr) is unchanged too.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Callable, Optional

TTL_S = 60.0
MIN_NEEDLE = 4

_MARK = "_palace_log_redaction"
_rebuild = threading.Lock()  # not re-entrant: a record the provider makes uses the current list, never recurses
_now = time.monotonic  # tests patch this
# (needles, rebuild due at, no good list because the provider failed), replaced as one tuple so a reader
# never sees one part without the others
_cache: dict = {"entry": ((), float("-inf"), False)}

# The password runs to the LAST "@" of the whitespace-delimited token, quotes included (a raw "@" or "'" in a
# password must not leave any of it showing);
# a key/value value may hold backslash escapes (a backslash and a space is one space). Over-redacting here
# is the safe side.
_URI_PASSWORD = re.compile(r"""(\b[a-z][a-z0-9+.-]*://[^:@/\s'"]*:)\S*@""", re.IGNORECASE)
_KV_PASSWORD = re.compile(r"""(\bpassword\s*=\s*)('(?:[^'\\]|\\.)*'|(?:[^\s'"\\]|\\.)+)""", re.IGNORECASE)
_REDACTED = "[REDACTED]"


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
            from backfill_routes import _dsn_secrets

            needles, failed = tuple(s for s in _dsn_secrets(dsn) if len(s) >= MIN_NEEDLE), False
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


def _redact_message(record: logging.LogRecord, redact: Callable[[str], str], flat: str) -> None:
    """Redact the message, keeping ``msg`` and ``args`` apart when that is enough.

    uvicorn's access formatter unpacks ``record.args`` (client, method, path, version, status), so a
    secret in a request path must not turn the record into a flat string. The template and each string
    argument are redacted in place; if the result still shows a secret (one formatted from a non-string
    argument, an exception say), the record falls back to the redacted flat text with no arguments."""
    msg, args = record.msg, record.args
    if isinstance(args, tuple) and isinstance(msg, str):
        record.msg = redact(msg)
        record.args = tuple(redact(a) if isinstance(a, str) else a for a in args)
        try:
            kept = record.getMessage()
        except Exception:  # noqa: BLE001 - a redacted argument no longer fits the template
            kept = None
        if kept is not None and redact(kept) == kept:
            return
    record.msg, record.args = flat, ()


def _scrub(record: logging.LogRecord, redact: Callable[[str], str]) -> None:
    message = record.getMessage()  # if this raises, the factory returns the record untouched
    redacted = redact(message)
    if redacted != message:
        _redact_message(record, redact, redacted)
    if record.exc_info and not record.exc_text:
        text = logging.Formatter().formatException(record.exc_info)
        redacted = redact(text)
        if redacted != text:
            record.exc_text = redacted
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

    with _rebuild:  # before the factory is in place: no record is ever made against a list still being built
        _build(provider)

    def factory(*args, **kwargs):
        record = current(*args, **kwargs)
        try:
            needles, failed = _current(factory.provider)
            if needles:
                _scrub(record, _by_needles(needles))
            elif failed:
                _scrub(record, _by_pattern)
        except Exception:  # noqa: BLE001 - logging must never fail because of this
            pass
        return record

    factory.provider = provider
    setattr(factory, _MARK, True)
    factory.wrapped = current
    logging.setLogRecordFactory(factory)
    return factory
