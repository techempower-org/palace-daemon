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

The model (after six review rounds of edge cases on reading names from the class itself):

- **A class name comes from a table, never from the class.** The table holds the exception classes that the
  standard library, the listed packages and this daemon's own modules hold at module level, each with the
  name it was held under when its module was first scanned; a later write to ``__name__``, a forged
  ``__module__`` or ``__qualname__``, a metaclass, or a class built at run time cannot change what is shown.
  A module's name and ``__file__`` are claims a module made at run time can make true (named ``ftplib``,
  pointing at the real ``ftplib.py``, before ftplib is first imported), and nothing asked about the module can tell
  it from the real one (xreview r1 on #454). So admission is a phase: ``close_admission`` (the lifespan, once startup
  is done) scans what is loaded and shuts the table; a module that appears later is never tabled, and its classes
  answer their nearest tabled base. Not closed: code that runs in the daemon's process before that point (at import,
  or in startup) is past this table's threat model; and a lazily imported module's own exceptions, or those of a
  module still importing at the close (the final scan skips it and does not retry), show their base's name (the
  drivers are imported by the close itself; the daemon's exception-defining modules are imported at the top of main).
  A class not in the table answers its nearest base that is, else ``Exception``. Entries are matched by
  identity (``id`` plus ``is``), so no hook of the class runs.
- **A frame shows its file's base name and line only**, for a real file under the daemon's or the
  interpreter's own directories; no function name (it could be anything code compiled at run time chose).
- **Every walk reads through the base classes' own descriptors** (a group's members, ``__cause__``,
  ``__context__``, ``__traceback__``, ``SystemExit.code``), so a subclass property never runs; the
  control-flow walk reads exact tuples only, within a hard node budget.
- **Nothing is logged or sent while the original exception is being handled**: the middleware leaves its
  ``except`` block first, so neither a failing send nor a failing log handler carries the driver error as
  ``__context__``; and ``install`` turns logging's own error report off (``logging.raiseExceptions``), so a
  handler that fails while any call site is inside an ``except`` block prints nothing.
"""

from __future__ import annotations

import asyncio
import builtins
import importlib.machinery
import itertools
import logging
import os
import re
import stat
import sys
import threading
import traceback
import types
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

# The modules whose exception classes go in the name table: these packages, the standard library, and the
# daemon's own source files (an identifier can still spell a secret, and a class built at run time can be named
# anything: xreview r4-r6).
_TRUSTED_PACKAGES = frozenset(
    {
        "anyio", "chromadb", "fastapi", "flashrank", "h11", "httpcore", "httpx", "mempalace", "networkx",
        "numpy", "onnxruntime", "psycopg", "psycopg2", "pydantic", "pydantic_core", "starlette", "uvicorn",
    }
)
_HERE = os.path.dirname(os.path.realpath(__file__))
# Read through the base classes' own descriptors: a metaclass or subclass cannot override them, and each returns
# what the interpreter holds.
_type_name = type.__dict__["__name__"].__get__
_type_mro = type.__dict__["__mro__"].__get__
_module_dict = types.ModuleType.__dict__["__dict__"].__get__
_exc_cause = BaseException.__dict__["__cause__"].__get__
_exc_context = BaseException.__dict__["__context__"].__get__
_exc_traceback = BaseException.__dict__["__traceback__"].__get__
_exit_code = SystemExit.__dict__["code"].__get__
# What a route may not stop: process exit and cancellation propagate, as a fresh instance (xreview r4). When a
# group holds several, the first kind here wins: an interrupt or an exit is never lost behind a cancellation (r5).
_CONTROL_FLOW = (KeyboardInterrupt, SystemExit, asyncio.CancelledError, GeneratorExit)
# The control-flow search reads the whole group tree, not the diagnostic bound; a tree larger than this (or one
# that cannot be read) is treated as a cancellation, the safe side for a server (xreview r5)
_CONTROL_SEARCH_MAX = 100_000
_BASE_GROUP = getattr(builtins, "BaseExceptionGroup", None)
# a group's members as the interpreter stores them (an exact tuple), never a subclass's ``exceptions`` property
_group_members = _BASE_GROUP.__dict__["exceptions"].__get__ if _BASE_GROUP is not None else None


def _is(cls, kind) -> bool:
    """``issubclass(cls, kind)`` for a real class ``cls`` (``type(obj)``) and a builtin ``kind``: the
    interpreter's own subtype check, so neither ``__instancecheck__`` nor a ``__class__`` property runs."""
    return kind is not None and issubclass(cls, kind)


def _members(exc) -> tuple:
    """A group's members, or () for anything else; never a subclass's property."""
    if _BASE_GROUP is None or not _is(type(exc), _BASE_GROUP):
        return ()
    members = _group_members(exc)
    return members if type(members) is tuple else ()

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


# The name table: id(cls) -> (cls, name). Admission is closed per module (xreview r1 on #428): a module is
# scanned once, when it is first seen fully imported, and never again, so a class bound into it later (a name
# planted at run time) is never admitted; an entry is never changed; the table holds each class, so an id is never
# reused while it is in the table.
_NAMES: dict = {}
_SCANNED: set = set()
_SCANNED_COUNT = -1
_PENDING = False  # a module was still importing at the last scan: look again on the next call
_NAMES_LOCK = threading.RLock()  # re-entrant: _scan_modules takes it itself, and the locked callers hold it
_CLOSED = False  # set by close_admission(): the table never takes another entry
_SCANNING = threading.local()  # .on while this thread scans: a re-entrant call never waits on the lock it holds
_ModuleSpec = importlib.machinery.ModuleSpec  # read only as this exact type


def _ns_items(namespace: dict) -> list:
    """A namespace's (name, value) pairs with exact-str names, read by iterating the dict: a lookup by key would
    hash the probe and could call a colliding key's ``__eq__`` (xreview r1 on #428)."""
    return [(k, v) for k, v in list(dict.items(namespace)) if type(k) is str]


def _ns_get(items: list, name: str):
    for k, v in items:
        if k == name:  # both exact str
            return v
    return None


def _table_module(modname: str, items: list) -> bool:
    """A module whose exception classes go in the table: a builtin module, or one with a real source file under
    the daemon's or the interpreter's own directories whose top-level name is in the standard library, the listed
    packages, or the daemon's own (a module object made at run time, or one claiming a path that is no file, is
    not: xreview r1 on #428)."""
    if modname in sys.builtin_module_names:
        return True
    source = _ns_get(items, "__file__")
    if type(source) is not str or not os.path.isabs(source):
        return False
    real = os.path.realpath(source)
    if not os.path.isfile(real):
        return False
    top = str.partition(modname, ".")[0]
    if real.startswith(_HERE + os.sep):
        return True
    for name, root in _PACKAGE_ROOTS:  # a package's own directory, for that package's name only (Flow 8f21cf64)
        if top == name and real.startswith(root):
            return True
    return (top in sys.stdlib_module_names or top in _TRUSTED_PACKAGES) and any(
        real.startswith(root) for root in _SOURCE_ROOTS
    )


def _still_importing(items: list) -> bool:
    """Whether the import system is still running the module's code. Only an exact ``ModuleSpec`` is read, and
    through its instance ``__dict__`` (xreview r2 on #428: a spec object from the namespace could carry a
    property that runs code, re-entering the scan); any other spec is not an import in progress."""
    spec = _ns_get(items, "__spec__")
    if type(spec) is not _ModuleSpec:
        return False
    state = object.__getattribute__(spec, "__dict__")
    return type(state) is dict and dict.get(state, "_initializing", False) is True


def _scan_loaded() -> None:
    """Add the exception classes of every loaded module not scanned before: each one its module holds at module
    level under its own name (an alias, held under another name, is skipped). A module still importing is left
    for a later scan; once scanned, a module is never scanned again. Only exact modules, read through
    ``ModuleType``'s own ``__dict__`` descriptor (a module subclass's hooks never run)."""
    global _SCANNED_COUNT, _PENDING
    modules = list(dict.items(sys.modules))
    pending = False
    for modname, mod in modules:
        if type(modname) is not str or modname in _SCANNED or type(mod) is not types.ModuleType:
            continue
        namespace = _module_dict(mod)
        if type(namespace) is not dict:
            continue
        items = _ns_items(namespace)
        if not _table_module(modname, items):  # first: an untrusted module's spec is never read
            _SCANNED.add(modname)
            continue
        if _still_importing(items):
            pending = True
            continue
        _SCANNED.add(modname)
        for key, value in items:
            if len(key) > _NAME_MAX or not str.isidentifier(key):
                continue
            if not _is(type(value), type) or not _is(value, BaseException) or id(value) in _NAMES:
                continue
            held = _type_name(value)
            if type(held) is str and held == key:  # exact str first: a str subclass's __eq__ never runs
                _NAMES[id(value)] = (value, key)
    _SCANNED_COUNT = len(modules)
    _PENDING = pending


def _scan_modules() -> None:
    """``_scan_loaded`` under the table's lock, refused once the table is closed: the one entry to a scan, so a
    scan that is under way when ``close_admission`` runs holds the lock the close waits for, and nothing enters
    the table after the close has returned (xreview r3 on #454)."""
    with _NAMES_LOCK:
        if not _CLOSED:
            _scan_loaded()


def _stale() -> bool:
    return _PENDING or len(sys.modules) != _SCANNED_COUNT


def _locked_scan(only_if_stale: bool = False) -> None:
    """Scan under the lock, marking this thread as scanning: a call that reaches ``class_name`` again from
    inside the scan (xreview r2 on #428) answers from the table as it stands instead of waiting on the lock this
    thread holds."""
    with _NAMES_LOCK:
        if _CLOSED or (only_if_stale and not _stale()):
            return
        _SCANNING.on = True
        try:
            _scan_modules()
        finally:
            _SCANNING.on = False


def close_admission() -> None:
    """Import the drivers, scan what is loaded one last time and close the table for good, in one critical section
    (idempotent). Called by the daemon's lifespan once startup is done (pd#428 WARN, Flow 0a796ee3). The drivers
    are imported here because nothing in startup is promised to have loaded them (``_driver_classes`` and
    ``/cypher`` import them lazily), and a driver imported after the close would answer its base's name
    (xreview r2 on #454)."""
    global _CLOSED
    _driver_classes()
    with _NAMES_LOCK:
        if _CLOSED:
            return
        _SCANNING.on = True
        try:
            _scan_modules()
        finally:
            _SCANNING.on = False
        _CLOSED = True


def _refresh_names() -> None:
    if not _CLOSED and not getattr(_SCANNING, "on", False) and _stale():
        _locked_scan(only_if_stale=True)


def _lookup(mro: tuple):
    for cls in mro:
        entry = _NAMES.get(id(cls))
        if entry is not None and entry[0] is cls:
            return entry[1]
    return None


def class_name(exc: BaseException) -> str:
    """The name the table holds for the exception's class, or for its nearest base class in the table; else
    ``Exception``. Never a name read from the class itself (xreview r6: ``__name__`` is writable even on a
    module-held class). Only a newly loaded module is scanned at request time (never one scanned before), so a
    miss costs no scan. Total: whatever the class or its metaclass does, this answers and never raises."""
    try:
        _refresh_names()
        mro = _type_mro(type(exc))
        if type(mro) is not tuple or not mro:
            return "Exception"
        found = _lookup(mro)
    except BaseException:  # noqa: BLE001 - whatever the class does, this answers
        return "Exception"
    return found if found is not None else "Exception"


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
        if not _is(type(cur), BaseException) or id(cur) in seen:
            continue
        seen.add(id(cur))  # every exception in ``seen`` is held by ``out``, so its id is not reused
        out.append(cur)
        cause = _exc_cause(cur)
        nxt = cause if cause is not None else _exc_context(cur)
        members = _members(cur)  # ExceptionGroup and BaseExceptionGroup, as stored
        children = (nxt,) if nxt is not None else ()
        if members:
            frontier.append(itertools.chain(children, members))
        elif children:
            frontier.append(iter(children))
    return out


_SOURCE_ROOTS = tuple(
    sorted({os.path.realpath(r) + os.sep for r in (_HERE, sys.prefix, sys.base_prefix, sys.exec_prefix) if r})
)


# One more root per listed package: the package's own directory (Flow 8f21cf64, pd#454 Oracle r1 L1). familiar
# installs mempalace editable from ~/Projects/memorypalace, outside the prefixes, so its exception classes answered
# their base's name. Resolved ONCE, here, when main imports this module at the top, before the lifespan's
# close_admission: a module made at run time cannot move it, and find_spec is never asked again, so a mempalace
# planted on sys.path or in sys.modules later is not trusted. A directory that any other user can write is never a
# root (a real .py could be planted there before startup imports it); only the directory itself is checked, not its
# parents, subdirectories or files (pd#468 Oracle r1). It admits only modules whose top-level name is the
# package's own; frame locations (_trusted_file) still use _SOURCE_ROOTS only.
_ROOTED_PACKAGES = ("mempalace",)


def _package_root(name: str) -> str | None:
    """The realpath of ``name``'s package directory plus a separator, found without running the package; None
    when it is not a single-directory package or any other user can write the directory."""
    try:
        import importlib.util

        spec = importlib.util.find_spec(name)
    except Exception:  # noqa: BLE001 - no root, not an error
        return None
    locations = getattr(spec, "submodule_search_locations", None) if spec is not None else None
    if locations is None:
        return None
    locations = list(locations)
    if len(locations) != 1 or type(locations[0]) is not str or not os.path.isabs(locations[0]):
        return None
    real = os.path.realpath(locations[0])
    try:
        mode = os.stat(real).st_mode
    except OSError:
        return None
    if not stat.S_ISDIR(mode) or mode & stat.S_IWOTH:
        return None
    return real + os.sep


_PACKAGE_ROOTS = tuple((name, root) for name in _ROOTED_PACKAGES for root in (_package_root(name),) if root)


def _trusted_file(filename) -> bool:
    """A source file of this daemon, or of the interpreter and its environment (the standard library, the
    installed packages), by its real path: code compiled at run time names its file whatever it likes."""
    if type(filename) is not str or not os.path.isabs(filename):
        return False
    real = os.path.realpath(filename)
    return any(real.startswith(root) for root in _SOURCE_ROOTS)


def _frame_text(filename, lineno) -> str:
    line = lineno if type(lineno) is int else 0
    if not _trusted_file(filename):
        return f"?:{line}"
    real = os.path.realpath(filename)
    if not os.path.isfile(real):
        # a path under a trusted root that names no file: code compiled at run time can claim it (r5)
        return f"?:{line}"
    base = os.path.basename(real)
    return f"{base if _FILE_NAME.fullmatch(base) else '?'}:{line}"


def _frames(exc: BaseException) -> str:
    """Where ``exc`` was raised: file base name and line, for the last ``_FRAMES_MAX`` frames (kept as the
    walk goes, never the whole traceback at once). A frame shows its file only when that is a real file under
    the daemon's or the interpreter's own directories, else ``?``; no function name is shown at all (r4-r6:
    code compiled at run time names its file and function as it likes, and only the file can be checked)."""
    last = deque(traceback.walk_tb(_exc_traceback(exc)), maxlen=_FRAMES_MAX)
    out = []
    for frame, lineno in last:
        filename = frame.f_code.co_filename
        out.append(_frame_text(filename if type(filename) is str else None, lineno))
    return " > ".join(out)


def _say(level: int, msg: str, *args) -> None:
    """A log line that cannot break the caller: a handler that raises out of ``emit`` (not through
    ``handleError``) is contained here (xreview r1 on #428), so a failing log never stops a 500 or a fallback."""
    try:
        _log.log(level, msg, *args)
    except BaseException:  # noqa: BLE001 - logging is best-effort; the answer still goes out (xreview r2 on #428:
        pass  # a handler raising KeyboardInterrupt or SystemExit is contained too; a log line is no control flow)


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
    driver = next((e for e in _chain(exc, _SEARCH_MAX) if _is(type(e), drivers)), None)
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
        unrecorded = class_name(failure)
    else:
        return
    _say(logging.WARNING, "a DB error was not recorded: %s", unrecorded)


def log_failure(exc: BaseException, method: str, route: str) -> None:
    """One error line: class, route, the chain's class names and where each was raised. No message."""
    try:
        chain = _chain(exc)
        names = " <- ".join(class_name(e) for e in chain)
        where = " | ".join(f"{class_name(e)} at {_frames(e) or '?'}" for e in chain)
        line = ("%s %s failed: %s (chain: %s; raised at: %s)", method, route, class_name(exc), names, where)
    except BaseException:  # noqa: BLE001 - never let the log line raise, whatever a getter raises
        line = ("%s %s failed (the error line could not be built)", method, route)
    _say(logging.ERROR, *line)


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
    server's result) tells. A SQLSTATE-shaped gate, not proof of origin (a Python object can carry a forged
    ``diag``); the message it lets through is still redacted. Never raises: the whole check is guarded and the
    code must be an exact str (xreview r1 on #428)."""
    try:
        diag = getattr(exc, "diag", None)
        code = getattr(diag, "sqlstate", None) if diag is not None else getattr(exc, "pgcode", None)
        if type(code) is not str or _SQLSTATE.fullmatch(code) is None:
            return None
        return str.__str__(code)
    except BaseException:  # noqa: BLE001 - an unreadable diag is not a server error
        return None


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
    nodes, counting what is still waiting (a group whose tuple would take the pending work past it counts at
    once, so the walk never holds more than the budget), or one that cannot be read, is a
    cancellation, the safe side for a server. Members are read as the interpreter stores them (an exact tuple,
    through ``BaseExceptionGroup``'s own descriptor): no subclass property or iterator runs. None for anything
    else, which the caller answers by class. Causes and contexts are not followed: a route that failed while
    handling a cancellation has still failed."""
    try:
        found: dict = {}
        stack: list = [exc]
        budget = _CONTROL_SEARCH_MAX
        while stack:
            budget -= 1
            if budget < 0:
                return asyncio.CancelledError()
            cur = stack.pop()
            t = type(cur)
            for kind in _CONTROL_FLOW:
                if kind not in found and _is(t, kind):
                    found[kind] = cur
            if _BASE_GROUP is not None and _is(t, _BASE_GROUP):
                members = _group_members(cur)  # the stored tuple: no subclass property, no user iterator
                # the budget counts what is already waiting too (xreview r1 on #428): pending work never exceeds it
                if type(members) is not tuple or len(stack) + len(members) > budget:
                    return asyncio.CancelledError()  # unreadable, or over the budget: the safe side
                stack.extend(members)
        for kind in _CONTROL_FLOW:
            if kind in found:
                if kind is SystemExit:
                    code = _exit_code(found[kind])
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

        failure = None
        try:
            await self.app(scope, receive, _send)
            return
        except BaseException as exc:  # noqa: BLE001 - the point: nothing escapes to the server's traceback
            failure = exc
        # Out of the handler (xreview r5-r6): the original exception is no longer being handled, so nothing
        # logged, raised or sent from here carries it as ``__context__``: a log handler whose write fails, a send
        # that fails, or the fresh control-flow exception would otherwise take the driver error, DSN and all,
        # into a printed traceback.
        name = "Exception"
        try:
            name = class_name(failure)
            log_failure(failure, scope.get("method", ""), _route(scope))
            record_driver_error(failure, self.dsn)
        except BaseException:  # noqa: BLE001 - describing the failure must not raise out of here either
            described = False
        else:
            described = True
        if not described:
            _say(logging.ERROR, "an exception escaped a route and could not be described")
        fresh = control_flow(failure)
        failure = None
        if fresh is not None:
            # Cancellation and exit still propagate, as a fresh instance with no message, cause, context or
            # group members: the server's traceback can show nothing of the original (xreview r4).
            raise fresh from None
        if started:
            # Too late for a status: the response is cut short and the server closes it.
            return
        body = (_BODY_TEMPLATE % name).encode()
        again = None
        unsent = None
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
            unsent = class_name(send_exc) if again is None else None
        # logged out of the send's handler too, for the same reason
        if unsent is not None:
            _say(logging.ERROR, "the 500 answer could not be sent (%s)", unsent)
        if again is not None:
            raise again from None


def install(app, dsn: Callable[[], str | None]) -> None:
    """Add the middleware as the app's outermost: call it after every other ``add_middleware``.

    It also turns logging's own error report off (``logging.raiseExceptions = False``, xreview r6): when a log
    handler fails, that report prints a traceback whose context is the exception being handled, and about
    forty call sites log inside an ``except`` block whose exception can quote the DSN. A failing handler is
    then silent. And it fills the name table once, at startup, so the first 500 does not pay for the scan."""
    logging.raiseExceptions = False
    _locked_scan()
    app.add_middleware(ClassOnlyErrors, dsn=dsn)
