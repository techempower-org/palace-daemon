"""An exception that escapes a route is answered and logged by its class name only.

A psycopg/psycopg2 error's message can quote connection details: the host, the user, and for a DSN the
driver could not parse, the DSN with its password. Left alone, an exception that escapes a route reaches
uvicorn, which logs "Exception in ASGI application" with the full traceback, message included.

Why a middleware and not ``@app.exception_handler``:

- Starlette installs a handler keyed on ``Exception`` (or 500) in ``ServerErrorMiddleware``, which sends
  the handler's response and then raises the exception again "so servers can log it": uvicorn still logs
  the traceback.
- A handler keyed on the driver classes runs in ``ExceptionMiddleware`` and does stop the exception, but
  it matches the class of the outermost exception only. A wrapper raised ``from`` a driver error (or
  while handling one) escapes it, and uvicorn's traceback prints the whole chain, the driver's message
  included.

So this pure ASGI middleware sits outermost among the app's middleware, inside ``ServerErrorMiddleware``,
and catches every ``Exception`` that the app's own handlers (``HTTPException``, validation errors) left.
It answers 500 with the class name, logs the class, the route template, the class names of the chain and
where each exception was raised (file, line, function), and records a driver error in the DB-error ring
buffer with the DSN replaced. It never logs or returns an exception's message, arguments or traceback
text, and it does not raise the exception again. The cost: a bug that is not a DB error is logged
without its message too, which the frame locations are there to make up for.
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import traceback
from collections import deque
from collections.abc import Callable

_log = logging.getLogger("palace-daemon.errors")

# Bounds on what one failure logs.
_CHAIN_MAX = 8
# How far the search for a driver error to record walks (a group's members, causes, contexts)
_SEARCH_MAX = 256
_SQLSTATE = re.compile(r"[0-9A-Z]{5}")
_FRAMES_MAX = 12
# A walk looks at no more than this many candidates per exception it may return
_LOOK_FACTOR = 4
_END = object()
_NAME_MAX = 64

_BODY_TEMPLATE = '{"detail":"Internal Server Error","error_class":"%s"}'


def _driver_classes() -> tuple:
    found = []
    try:
        import psycopg2

        found.append(psycopg2.Error)
    except ImportError:  # pragma: no cover - psycopg2 is a deploy dependency
        pass
    try:
        import psycopg

        found.append(psycopg.Error)
    except ImportError:  # pragma: no cover - psycopg 3 is optional
        pass
    return tuple(found)


def class_name(exc: BaseException) -> str:
    """The exception's class name when it is a plain identifier of at most 64 characters, else ``Exception``.

    A class built at run time can be given any name, the message included. Total: a class whose name
    cannot even be read (a metaclass that raises) gives ``Exception`` too."""
    try:
        name = type(exc).__name__
    except Exception:  # noqa: BLE001 - whatever the class does, this answers
        return "Exception"
    if isinstance(name, str) and name.isidentifier() and len(name) <= _NAME_MAX:
        return name
    return "Exception"


def _chain(exc: BaseException, limit: int = _CHAIN_MAX) -> list:
    """The exception, then its cause or context, and the members of an exception group, breadth first,
    without cycles, at most ``limit`` (``_CHAIN_MAX`` for the log line; the search for a driver error to
    record walks up to ``_SEARCH_MAX``). A driver error raised inside a ``TaskGroup`` reaches the route
    as a member of an ``ExceptionGroup``, so the group's members are part of what is described and
    recorded.

    The walk is lazy: a group's members are read one at a time, as the walk reaches them, never copied,
    and at most ``_LOOK_FACTOR * limit`` candidates are looked at in all (repeats and non-exceptions
    included), so a group with a million members costs no more than one with ``limit``."""
    out: list = []
    seen: set = set()
    frontier: deque = deque([iter((exc,))])  # one iterator per exception reached: its cause or context, then its members
    looked = 0
    while frontier and len(out) < limit and looked < _LOOK_FACTOR * limit:
        cur = next(frontier[0], _END)
        if cur is _END:
            frontier.popleft()
            continue
        looked += 1
        if not isinstance(cur, BaseException) or id(cur) in seen:
            continue
        seen.add(id(cur))  # every exception in ``seen`` is held by ``out``, so its id is not reused
        out.append(cur)
        nxt = cur.__cause__ if cur.__cause__ is not None else cur.__context__
        members = getattr(cur, "exceptions", None)  # ExceptionGroup and BaseExceptionGroup
        children = (nxt,) if nxt is not None else ()
        if isinstance(members, (tuple, list)):
            frontier.append(itertools.chain(children, members))
        elif children:
            frontier.append(iter(children))
    return out


def _frames(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)[-_FRAMES_MAX:]
    return " > ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in frames)


def _route(scope) -> str:
    route = scope.get("route") if scope else None
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else "(no route)"


def record_driver_error(exc: BaseException, dsn: Callable[[], str | None]) -> None:
    """Record the first driver error in the chain, with the DSN and its password replaced.

    Not when that error was already recorded where it was caught (``db_errors.RECORDED_ATTR``): one
    failure, one count.
    """
    drivers = _driver_classes()
    if not drivers:
        return
    driver = next((e for e in _chain(exc, _SEARCH_MAX) if isinstance(e, drivers)), None)
    if driver is None:
        return
    try:
        from backfill_routes import _dsn_secrets
        from db_errors import RECORDED_ATTR, record_db_error

        if getattr(driver, RECORDED_ATTR, False):
            return  # the code that caught it first (postgres.connect_postgres, say) recorded it

        value = dsn()
        record_db_error(driver, secrets=_dsn_secrets(value) if value else ())
    except Exception as failure:  # noqa: BLE001 - recording is best-effort; the class is all it logs
        _log.warning("a DB error was not recorded: %s", class_name(failure))


def log_failure(exc: BaseException, method: str, route: str) -> None:
    """One error line: class, route, the chain's class names and where each was raised. No message."""
    try:
        chain = _chain(exc)
        names = " <- ".join(class_name(e) for e in chain)
        where = " | ".join(f"{class_name(e)} at {_frames(e) or '?'}" for e in chain)
        _log.error("%s %s failed: %s (chain: %s; raised at: %s)", method, route, class_name(exc), names, where)
    except Exception:  # noqa: BLE001 - never let the log line raise
        _log.error("%s %s failed (the error line could not be built)", method, route)


def client_detail(exc: BaseException, method: str, route: str) -> str:
    """For a route that turns a failure into its own 500: log it as above and return the class name.

    Use it as the ``detail`` in place of ``str(exc)``, which can quote the DSN. It records nothing: such a
    route already records what it records, and recording again here would count a failure twice."""
    log_failure(exc, method, route)
    return class_name(exc)


def server_sqlstate(exc: BaseException) -> str | None:
    """The SQLSTATE a server reported for ``exc``, or None when it did not come from a server.

    Matching a SQLSTATE class (``psycopg2.errors.SyntaxError``) does not show where an instance came from:
    one built in Python carries no SQLSTATE. psycopg2 fills ``pgcode`` and ``diag.sqlstate`` only from a
    server result; psycopg 3 sets ``sqlstate`` on the class itself, so only ``diag.sqlstate`` (from the
    server's result) tells. Never raises."""
    try:
        diag = getattr(exc, "diag", None)
        code = getattr(diag, "sqlstate", None) if diag is not None else getattr(exc, "pgcode", None)
    except Exception:  # noqa: BLE001 - an unreadable diag is not a server error
        return None
    return code if isinstance(code, str) and _SQLSTATE.fullmatch(code) else None


def server_message(exc: BaseException, dsn: Callable[[], str | None]) -> str:
    """The message of a server-side error, redacted (the caller fixes the query from it); for anything else,
    including a server-class error built in Python, the class name only."""
    if server_sqlstate(exc) is None:
        return class_name(exc)
    return redacted(str(exc), dsn)


def redacted(text: str, dsn: Callable[[], str | None]) -> str:
    """``text`` with the DSN and each spelling of its password replaced by ``[REDACTED]``, longest first.

    For a message worth keeping that does not come from the connection string (a server-side error such as
    a Cypher syntax error): defense in depth, exact replacement only, like ``record_db_error``."""
    for secret in sorted((s for s in dsn_secrets(dsn) if s), key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return text


def dsn_secrets(dsn: Callable[[], str | None]) -> list:
    """The DSN and each spelling of its password, for ``record_db_error(..., secrets=)``; [] if unreadable."""
    try:
        from backfill_routes import _dsn_secrets

        value = dsn()
        return _dsn_secrets(value) if value else []
    except Exception:  # noqa: BLE001 - best-effort, as record_db_error's redaction is
        return []


class ClassOnlyErrors:
    """Pure ASGI middleware: catch what escapes the app, answer 500 by class, log by class only."""

    def __init__(self, app, dsn: Callable[[], str | None]):
        self.app = app
        self.dsn = dsn

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def _send(message):
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception as exc:  # noqa: BLE001 - the point: nothing escapes to the server's traceback
            name = "Exception"
            try:
                name = class_name(exc)
                log_failure(exc, scope.get("method", ""), _route(scope))
                record_driver_error(exc, self.dsn)
            except Exception:  # noqa: BLE001 - describing the failure must not raise out of here either
                _log.error("an exception escaped a route and could not be described")
            if started:
                # Too late for a status: the response is cut short and the server closes it.
                return
            body = (_BODY_TEMPLATE % name).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})


def install(app, dsn: Callable[[], str | None]) -> None:
    """Add the middleware as the app's outermost: call it after every other ``add_middleware``."""
    app.add_middleware(ClassOnlyErrors, dsn=dsn)
