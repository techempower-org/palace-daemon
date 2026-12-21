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

It catches ``BaseException``. A cancellation, ``KeyboardInterrupt``, ``SystemExit`` or ``GeneratorExit``
(alone, or in a ``BaseExceptionGroup``) still propagates, as a fresh instance with no message, cause,
context or members; anything else is answered 500 by class (xreview r4).

What a line can still show, and so is constrained rather than trusted: a class name is shown only for a
class defined in a listed package, the standard library or this daemon's own source (else its nearest
such base class); a frame's file and function names only for a frame in a source file of this daemon or
of the interpreter's own prefixes, and only when they are plain names (else ``?``). A password that is
itself a plain identifier and also names a class or function in one of those files would show; nothing
in the daemon or its packages does that.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import functools
import itertools
import logging
import os
import re
import sys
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
_FILE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_FUNC_NAME = re.compile(r"<[a-z]{1,16}>")  # <module>, <lambda>, <listcomp>, <genexpr>

# A class name is shown only when the class is defined in one of these packages, the standard library, or a
# source file of this daemon: an identifier can still spell a secret, and a class built at run time can be
# named anything (xreview r4). Otherwise the nearest base class that is, else ``Exception``.
_TRUSTED_PACKAGES = frozenset(
    {
        "anyio", "chromadb", "fastapi", "flashrank", "h11", "httpcore", "httpx", "mempalace", "networkx",
        "numpy", "onnxruntime", "psycopg", "psycopg2", "pydantic", "pydantic_core", "starlette", "uvicorn",
    }
)
_HERE = os.path.dirname(os.path.realpath(__file__))
# Read through ``type``'s own descriptors: a metaclass cannot override them, and each returns what the
# interpreter holds (a str subclass stored as a name is refused below by ``type(...) is str``).
_type_name = type.__dict__["__name__"].__get__
_type_module = type.__dict__["__module__"].__get__
_type_mro = type.__dict__["__mro__"].__get__
_type_qualname = type.__dict__["__qualname__"].__get__
_type_dict = type.__dict__["__dict__"].__get__
# What a route may not stop: process exit and cancellation propagate, as a fresh instance (xreview r4). When a
# group holds several, the first kind here wins: an interrupt or an exit is never lost behind a cancellation (r5).
_CONTROL_FLOW = (KeyboardInterrupt, SystemExit, asyncio.CancelledError, GeneratorExit)
# The control-flow search reads the whole group tree, not the diagnostic bound; a tree larger than this (or one
# that cannot be read) is treated as a cancellation, the safe side for a server (xreview r5)
_CONTROL_SEARCH_MAX = 100_000
_BASE_GROUP = getattr(builtins, "BaseExceptionGroup", ())  # () where it does not exist: isinstance is False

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


def _trusted_module(module) -> bool:
    if type(module) is not str:
        return False
    top = str.partition(module, ".")[0]
    if top in sys.stdlib_module_names or top in _TRUSTED_PACKAGES:
        return True
    source = getattr(sys.modules.get(module), "__file__", None)
    return type(source) is str and os.path.realpath(source).startswith(_HERE + os.sep)


def _held_by_its_module(cls, module) -> bool:
    """The class is the very object its module holds under its qualified name. ``__module__`` is writable
    metadata: a class built at run time can claim ``builtins`` or ``psycopg2`` (xreview r5). Only the module's
    own namespace, walked by exact names through plain dict lookups (no ``__getattr__``, no descriptor of the
    class), shows where the class lives; a class made inside a function (``<locals>``) is never found."""
    mod = sys.modules.get(module)
    qual = _type_qualname(cls)
    if mod is None or type(qual) is not str:
        return False
    holder = getattr(mod, "__dict__", None)
    if type(holder) is not dict:
        return False
    parts = str.split(qual, ".")
    obj = dict.get(holder, parts[0])
    for part in parts[1:]:
        if not isinstance(obj, type):
            return False
        obj = _type_dict(obj).get(part)
    return obj is cls


def class_name(exc: BaseException) -> str:
    """The name of the exception's class, or of its nearest base class, defined in a trusted place (a listed
    package, the standard library, or this daemon's own source), when that name is a plain identifier of at
    most 64 characters; else ``Exception``.

    Syntax alone cannot show a name holds no secret: a class built at run time can be named after the
    password it carries (``SecretPassword123``), and a metaclass can hand back a str subclass that lies about
    its own text. So the name and module are read through ``type``'s descriptors, must be exact ``str``, and
    the module must be trusted (xreview r4), and the module must hold that very class under its qualified
    name: a module string alone is no proof (xreview r5). Total: whatever the class or its metaclass does,
    this answers and never raises."""
    try:
        for cls in _type_mro(type(exc)):
            name = _type_name(cls)
            if type(name) is not str or len(name) > _NAME_MAX or not str.isidentifier(name):
                continue
            module = _type_module(cls)
            if _trusted_module(module) and _held_by_its_module(cls, module):
                return name
    except BaseException:  # noqa: BLE001 - whatever the class does, this answers
        return "Exception"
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


_SOURCE_ROOTS = tuple(
    sorted({os.path.realpath(r) + os.sep for r in (_HERE, sys.prefix, sys.base_prefix, sys.exec_prefix) if r})
)


def _trusted_file(filename) -> bool:
    """A source file of this daemon, or of the interpreter and its environment (the standard library, the
    installed packages), by its real path: code compiled at run time names its file whatever it likes."""
    if type(filename) is not str or not os.path.isabs(filename):
        return False
    real = os.path.realpath(filename)
    return any(real.startswith(root) for root in _SOURCE_ROOTS)


_SOURCE_MAX = 4 * 1024 * 1024


@functools.lru_cache(maxsize=512)
def _defined_names(real: str) -> frozenset:
    """Every function and class name defined in the source file at ``real``, read and parsed once; empty when
    the file cannot be read or parsed (then no function name from it is shown)."""
    try:
        if os.path.getsize(real) > _SOURCE_MAX:
            return frozenset()
        with open(real, "rb") as fh:
            tree = ast.parse(fh.read())
    except Exception:  # noqa: BLE001 - unreadable or not Python: nothing from it is believed
        return frozenset()
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    return frozenset(n.name for n in ast.walk(tree) if isinstance(n, kinds))


def _frame_text(filename, lineno, name) -> str:
    line = lineno if type(lineno) is int else 0
    if not _trusted_file(filename):
        return f"?:{line} ?"
    real = os.path.realpath(filename)
    if not os.path.isfile(real):
        # a path under a trusted root that names no file: code compiled at run time can claim it (r5)
        return f"?:{line} ?"
    base = os.path.basename(real)
    base = base if _FILE_NAME.fullmatch(base) else "?"
    ok = type(name) is str and (
        _FUNC_NAME.fullmatch(name) is not None
        or (len(name) <= _NAME_MAX and str.isidentifier(name) and name in _defined_names(real))
    )
    return f"{base}:{line} {name if ok else '?'}"


def _frames(exc: BaseException) -> str:
    """Where ``exc`` was raised: file base name, line and function, for the last frames. Shown only for a
    frame whose file is a real source file of this daemon or of the interpreter's own prefixes (standard
    library, installed packages); any other frame is ``?:<line> ?``: code compiled at run time can name its
    file or function anything, a password included (xreview r4). The file must exist, and a function name is
    shown only when that real file defines a function or class of that name (or it is a ``<module>``-style
    name): code compiled at run time under a daemon file's name, or under a name that is no file, shows
    ``?`` (xreview r5). A file name that is not a plain base name is ``?`` too. No source line is shown; the
    file is parsed once, for its definitions only."""
    walk = traceback.walk_tb(exc.__traceback__)
    frames = list(traceback.StackSummary.extract(walk, lookup_lines=False))[-_FRAMES_MAX:]
    return " > ".join(_frame_text(f.filename, f.lineno, f.name) for f in frames)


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
    except BaseException as failure:  # noqa: BLE001 - recording is best-effort; the class is all it logs
        _log.warning("a DB error was not recorded: %s", class_name(failure))


def log_failure(exc: BaseException, method: str, route: str) -> None:
    """One error line: class, route, the chain's class names and where each was raised. No message."""
    try:
        chain = _chain(exc)
        names = " <- ".join(class_name(e) for e in chain)
        where = " | ".join(f"{class_name(e)} at {_frames(e) or '?'}" for e in chain)
        _log.error("%s %s failed: %s (chain: %s; raised at: %s)", method, route, class_name(exc), names, where)
    except BaseException:  # noqa: BLE001 - never let the log line raise, whatever a getter raises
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
    except BaseException:  # noqa: BLE001 - an unreadable diag is not a server error
        return None
    return code if isinstance(code, str) and _SQLSTATE.fullmatch(code) else None


def _exact(text) -> str:
    """``text`` as an exact ``str``: a subclass's own ``replace``, ``__str__`` or ``__len__`` never runs."""
    if not isinstance(text, str):
        raise TypeError("not a str")
    return text if type(text) is str else str.__str__(text)


def server_message(exc: BaseException, dsn: Callable[[], str | None]) -> str:
    """The message of a server-side error, redacted (the caller fixes the query from it); for anything else,
    including a server-class error built in Python, the class name only.

    Fails closed (xreview r4): when the DSN or its secrets cannot be read, or there are none to look for, or
    the message cannot be read as text, the answer is the class name, never the message unredacted."""
    if server_sqlstate(exc) is None:
        return class_name(exc)
    try:
        text = redacted(_exact(str(exc)), dsn)
    except BaseException:  # noqa: BLE001 - no redaction, no message
        return class_name(exc)
    return text if text is not None else class_name(exc)


def redacted(text: str, dsn: Callable[[], str | None]) -> str | None:
    """``text`` with the DSN and each spelling of its password replaced by ``[REDACTED]``, longest first; None
    when the secrets cannot be read or there are none (the caller then shows nothing of ``text``).

    For a message worth keeping that does not come from the connection string (a server-side error such as
    a Cypher syntax error): defense in depth, exact replacement only, like ``record_db_error``. Every string
    is made an exact ``str`` first, and replaced with ``str.replace`` itself."""
    from backfill_routes import _dsn_secrets

    value = dsn()
    if not value:
        return None
    found = [_exact(s) for s in _dsn_secrets(_exact(value))]
    found = [s for s in found if s]
    if not found:
        return None
    text = _exact(text)
    for secret in sorted(found, key=len, reverse=True):
        text = str.replace(text, secret, "[REDACTED]")
    return text


def dsn_secrets(dsn: Callable[[], str | None]) -> list:
    """The DSN and each spelling of its password, for ``record_db_error(..., secrets=)``; [] if unreadable."""
    try:
        from backfill_routes import _dsn_secrets

        value = dsn()
        return _dsn_secrets(value) if value else []
    except BaseException:  # noqa: BLE001 - best-effort, as record_db_error's redaction is
        return []


def control_flow(exc: BaseException) -> BaseException | None:
    """A fresh exception to propagate when ``exc`` is, or a group holding at any depth, a ``KeyboardInterrupt``,
    ``SystemExit``, cancellation or ``GeneratorExit``: a new instance of that builtin class, with no message.
    The whole group tree is read (xreview r5: the diagnostic bound once hid a late cancellation); several
    kinds present: the first in ``_CONTROL_FLOW`` wins, so an interrupt or exit is never lost behind a
    cancellation. ``SystemExit`` keeps a code of None (a clean exit) or an int; any other code (text can quote
    anything) becomes 1, the status the interpreter exits with for it. A tree over ``_CONTROL_SEARCH_MAX``
    nodes, or one that cannot be read, is a cancellation, the safe side for a server. None for anything
    else, which the caller answers by class. Causes and contexts are not followed: a route that failed while
    handling a cancellation has still failed."""
    try:
        found: dict = {}
        frontier: deque = deque([exc])
        looked = 0
        while frontier:
            looked += 1
            if looked > _CONTROL_SEARCH_MAX:
                return asyncio.CancelledError()
            cur = frontier.popleft()
            for kind in _CONTROL_FLOW:
                if kind not in found and isinstance(cur, kind):
                    found[kind] = cur
            members = getattr(cur, "exceptions", None) if isinstance(cur, _BASE_GROUP) else None
            if isinstance(members, (tuple, list)):
                frontier.extend(members)
        for kind in _CONTROL_FLOW:
            if kind in found:
                if kind is SystemExit:
                    code = getattr(found[kind], "code", None)
                    return SystemExit() if code is None else SystemExit(code if type(code) is int else 1)
                return kind()
    except BaseException:  # noqa: BLE001 - an unreadable group: cancel, the safe side for a server
        return asyncio.CancelledError()
    return None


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
            return
        except BaseException as exc:  # noqa: BLE001 - the point: nothing escapes to the server's traceback
            name = "Exception"
            try:
                name = class_name(exc)
                log_failure(exc, scope.get("method", ""), _route(scope))
                record_driver_error(exc, self.dsn)
            except BaseException:  # noqa: BLE001 - describing the failure must not raise out of here either
                _log.error("an exception escaped a route and could not be described")
            fresh = control_flow(exc)
        # Out of the handler (xreview r5): the original exception is no longer being handled, so nothing raised
        # or sent from here carries it as ``__context__`` (a send that fails, or the fresh control-flow
        # exception, would otherwise take the driver error, DSN and all, into the server's traceback).
        if fresh is not None:
            # Cancellation and exit still propagate, as a fresh instance with no message, cause, context or
            # group members: the server's traceback can show nothing of the original (xreview r4).
            raise fresh from None
        if started:
            # Too late for a status: the response is cut short and the server closes it.
            return
        body = (_BODY_TEMPLATE % name).encode()
        again = None
        try:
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
        except BaseException as send_exc:  # noqa: BLE001 - the answer could not be sent: said by class
            again = control_flow(send_exc)
            if again is None:
                _log.error("the 500 answer could not be sent (%s)", class_name(send_exc))
        if again is not None:
            raise again from None


def install(app, dsn: Callable[[], str | None]) -> None:
    """Add the middleware as the app's outermost: call it after every other ``add_middleware``."""
    app.add_middleware(ClassOnlyErrors, dsn=dsn)
