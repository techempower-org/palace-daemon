"""Log records the daemon makes have the Postgres DSN and each spelling of its password replaced, and so do
the lines a standard handler writes (the output pass at ``logging.Handler.format``).

A driver error's message can quote the DSN, password included, and about 40 places log such an error with
its message or traceback (``_log.warning("...: %s", e)``, ``_log.exception(...)``). Rather than rewrite each
one, a log record factory replaces the secrets as each record is made, so every logger and every handler
sees the redacted text: the daemon's loggers, uvicorn's handlers, and any logger or handler added later.
Until the first rerank the daemon's loggers have no handler and their WARNING and above reach
``logging.lastResort`` (stderr, journald). FlashRank's ``Ranker`` calls ``logging.basicConfig(INFO)`` when it is
first built, which (the root having no handler) adds a root stderr handler and sets the root level to INFO: from
then on the daemon's INFO lines are written too, through that handler. The factory runs before any handler,
so both paths get the redacted record.

Why a record factory (``logging.setLogRecordFactory``) and not a filter or a new handler:

- A logger's filter sees only records logged on that logger, never those propagated from a child, so it
  would have to sit on every logger, including ones created later.
- ``logging.lastResort`` is not on the root logger's handler list, and before the first rerank there is no
  handler to put a filter on. This module adds no handler and changes no level.
- The factory runs once per record that is going to be emitted, inside ``Logger.makeRecord``, before any
  filter or handler. Levels and handlers are left exactly as they are.

What it changes, and only when a secret is actually present:

- the message: the template's literal text and each argument are redacted in place, keeping ``args``
  (uvicorn's access formatter unpacks them): a string argument is redacted, and any other argument (a
  number, an exception) whose rendering shows a secret becomes its redacted rendering under ``%s``. The one
  number kept as is, even when its digits spell the password, is uvicorn's access status. If a secret
  still shows only once the parts are joined, ``msg`` becomes the redacted text and ``args`` are kept, each
  secret-free (``_redact_message``);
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
- The output pass: every line formatted through ``logging.Handler.format`` is redacted once more as text.
  It covers what the record's message cannot: a line a formatter lays out itself from the arguments
  (uvicorn's access line), ``%(name)s``, ``%(pathname)s``, ``%(args)s``, and ``extra=`` fields a format
  string names (``Logger.makeRecord`` adds them after the factory has run). As text it also redacts a
  number that spells the password, the access status included (the record keeps the number).
- Not covered: a handler that writes record attributes without ``Handler.format`` (a custom ``emit``, or a
  ``format`` override that does not call it); a record factory set after ``install`` that does not call
  the one it replaces; ``logging.Handler.format`` replaced after ``install``; an argument whose ``__str__``
  returns something different on each call (the record is checked on one rendering). No daemon code passes
  ``extra=`` as a keyword, and a test fails if a call starts to. Records made before ``install`` (``main``
  installs it at import) skip the factory, but their lines still pass the output pass.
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
# double-quoted; an unterminated quoted value runs to the end of the text, a final lone backslash included,
# and a bare value takes a final lone backslash too (``password=\\`` alone is a value).
# Over-redacting here is the safe side.
_URI_PASSWORD = re.compile(r"""(\b[a-z][a-z0-9+.-]*://[^:@/\s]*:)\S*@""", re.IGNORECASE)
_KV_PASSWORD = re.compile(
    r"""(\bpassword\s*=\s*)('(?:[^'\\]|\\.)*(?:'|\\?$)|"(?:[^"\\]|\\.)*(?:"|\\?$)|(?:[^\s'"\\]|\\.|\\$)+)""",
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


# One printf conversion of a %-template, as ``str.__mod__`` reads it: an optional mapping key, flags, width,
# precision, length and type; "%%" takes no argument.
_SPEC = re.compile(r"%(?:\([^)]*\))?[#0\- +]*(?:\*|\d+)?(?:\.(?:\*|\d+))?[hlL]?[diouxXeEfFgGcrsa%]")


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _access_status(record: logging.LogRecord, i: int, value) -> bool:
    """uvicorn's access status: the fifth argument of a ``uvicorn.access`` record, an int 100-599. It is the
    program's own HTTP status, and uvicorn's access formatter needs it as a number (``int(status_code)``),
    so it is kept even when its digits spell the password. It is the only number kept so."""
    return record.name == "uvicorn.access" and i == 4 and type(value) is int and 100 <= value <= 599


def _redact_arg(record: logging.LogRecord, i: int, value, spec: str, redact: Callable[[str], str]):
    """(argument, its conversion, its text for the check). A string is redacted in place. Any other value
    is checked as this template renders it and as ``str``: on a match it becomes its redacted rendering, a
    string under ``%s``; otherwise it is kept as it is (a number stays a number)."""
    if _access_status(record, i, value):
        return value, spec, ""
    if isinstance(value, str):
        value = redact(value)
        return value, spec, spec % (value,)
    shown = spec % (value,)
    if redact(shown) != shown or redact(str(value)) != str(value):
        value = redact(shown)
        return value, "%s", value
    return value, spec, shown


def _safe_args(record: logging.LogRecord, args: tuple, redact: Callable[[str], str]) -> tuple:
    """Each argument on its own, secret-free, for a record whose message falls back to the flat text."""
    out = []
    for i, a in enumerate(args):
        try:
            out.append(_redact_arg(record, i, a, "%s", redact)[0])
        except Exception as exc:  # noqa: BLE001 - an argument that cannot be shown is named by class only
            out.append(_class_line("argument not shown", exc))
    return tuple(out)


def _redact_message(record: logging.LogRecord, redact: Callable[[str], str], flat: str) -> None:
    """Redact the message, keeping ``args`` whenever they are a tuple.

    uvicorn's access formatter unpacks ``record.args`` (client, method, path, version, status), so a record
    must keep its arguments. The template's literal text is redacted between its conversions (a short
    password such as ``s`` must not eat the ``s`` of ``%s``), and each argument is redacted as it renders
    (``_redact_arg``). If the joined result still shows a secret (one made only by joining two parts), or
    the arguments cannot be matched to the conversions, the message becomes the redacted flat text,
    escaped, followed by one ``%.0s`` per argument (each renders as nothing), and every argument is kept
    secret-free on its own: ``getMessage()`` gives the flat text, and a formatter that unpacks the arguments
    still finds them. A record whose ``args`` are not a tuple (a mapping) falls back to the flat text with
    no arguments."""
    msg, args = record.msg, record.args
    if not (isinstance(args, tuple) and args):
        record.msg, record.args = flat, ()
        return
    if not isinstance(msg, str):
        msg = str(msg)  # getMessage() has just rendered it this way, so the template is its str (xreview r5)
    try:
        specs = list(_SPEC.finditer(msg))
        takes = [m.group() for m in specs if m.group() != "%%"]
        if len(takes) != len(args) or any("*" in t or "(" in t for t in takes):
            raise ValueError("the arguments do not match the conversions")
        new_msg, check, new_args, at, k = [], [], [], 0, 0
        for m in specs:
            literal = redact(msg[at : m.start()])
            new_msg.append(literal)
            check.append(literal)
            at = m.end()
            if m.group() == "%%":
                new_msg.append("%%")
                check.append("%")
                continue
            value, spec, shown = _redact_arg(record, k, args[k], m.group(), redact)
            new_msg.append(spec)
            check.append(shown)
            new_args.append(value)
            k += 1
        literal = redact(msg[at:])
        new_msg.append(literal)
        check.append(literal)
        joined = "".join(check)
        record.msg, record.args = "".join(new_msg), tuple(new_args)
        record.getMessage()  # the redacted arguments still fit the template
        if redact(joined) == joined:
            return
    except Exception:  # noqa: BLE001 - fall back to the flat text, keeping the arguments' structure
        _flat_keeping_args(record, redact, flat, args)
        return
    _flat_keeping_args(record, redact, flat, args)


def _flat_keeping_args(record: logging.LogRecord, redact: Callable[[str], str], flat: str, args: tuple) -> None:
    """The redacted flat text as the message. A ``uvicorn.access`` record keeps each argument, secret-free on
    its own (its formatter unpacks them): one ``%.0s`` per argument renders it as nothing, so ``getMessage()``
    gives the flat text. Any other record drops its arguments: checked one by one, an argument loses the
    context a pattern needs (``password=``), and a formatter with ``%(args)s`` would print it (xreview r5)."""
    if record.name != "uvicorn.access":
        record.msg, record.args = flat, ()
        return
    record.msg = flat.replace("%", "%%") + "%.0s" * len(args)
    record.args = _safe_args(record, args, redact)


def _scrub(record: logging.LogRecord, redact: Callable[[str], str]) -> None:
    try:
        message = record.getMessage()
    except Exception as exc:  # noqa: BLE001 - fail closed: handleError would print the arguments
        record.msg, record.args = _class_line("message not formatted", exc), ()
    else:
        redacted = redact(message)
        if redacted != message:
            _redact_message(record, redact, redacted)
        elif isinstance(record.args, tuple) and any(redact(str(a)) != str(a) for a in record.args):
            # the message hides it (``"%.0s"``), but ``%(args)s`` would not (xreview r5)
            _flat_keeping_args(record, redact, message, record.args)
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


def _install_output_pass() -> None:
    """Redact every line a handler formats, once, at ``logging.Handler.format`` (xreview r5).

    The factory cleans the record; a formatter can still build text the record never held: uvicorn's access
    formatter lays out its own line from the arguments (a password ``HTTP/1.1`` appears only there), and a
    format string can name ``%(name)s``, ``%(pathname)s`` or a field added with ``extra=``. Every handler in
    the standard library, ``logging.lastResort`` included, formats through ``Handler.format``, so the final
    text is redacted with the current list and the patterns. It reads the cached list and never rebuilds it
    (the factory does that), and never raises: if the formatter itself raises (a field named by the format
    string whose ``str()`` raises, quoting the DSN), or redaction fails, the line is withheld by class, so
    logging's own error report (which prints the exception) is never reached (xreview r6)."""
    current = logging.Handler.format
    if getattr(current, _MARK, False):
        return

    def format(self, record):
        try:
            text = current(self, record)
        except Exception as exc:  # noqa: BLE001 - its text may quote the DSN; logging's report would print it
            return _class_line("line withheld, formatting failed", exc)
        try:
            return _redactor(_cache["entry"][0])(text)
        except Exception as exc:  # noqa: BLE001 - never raise from a handler; fail closed
            return _class_line("line withheld, redaction failed", exc)

    setattr(format, _MARK, True)
    format.wrapped = current
    logging.Handler.format = format


def install(provider: Callable[[], Optional[str]]) -> Callable:
    """Build the first list, then wrap the current record factory once. A second call wraps nothing: it
    replaces the DSN provider and rebuilds the list from it."""
    _install_output_pass()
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
