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
import unittest.mock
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


class _RenamedLater(ValueError):
    """Module level, so the name table holds it; tests then write its ``__name__`` (xreview r6)."""


class _LyingNameLater(ValueError):
    """Module level; a test sets its ``__name__`` to a str subclass after the table holds it."""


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
        """xreview r6.6: a module-held class (the table holds it) whose ``__name__`` is then set to a str
        subclass that lies: the answer is the table's exact str, never the class's own name."""
        pw = _password()
        self.assertEqual(class_only_errors.class_name(_LyingNameLater()), "_LyingNameLater")
        lying = _LyingStr("_LyingNameLater")
        lying.payload = pw
        saved = _LyingNameLater.__name__
        _LyingNameLater.__name__ = lying  # type accepts a str subclass here and keeps it
        self.addCleanup(setattr, _LyingNameLater, "__name__", saved)
        got = class_only_errors.class_name(_LyingNameLater())
        self.assertIs(type(got), str)
        self.assertEqual(got, "_LyingNameLater")
        self.assertNotIn(pw, got)

    def test_a_name_written_after_the_table_is_never_shown(self):
        """xreview r6.2: ``__name__`` is writable even on a module-held class; the table's name stands."""
        pw = _password()
        self.assertEqual(class_only_errors.class_name(_RenamedLater()), "_RenamedLater")
        saved = _RenamedLater.__name__
        _RenamedLater.__name__ = pw
        self.addCleanup(setattr, _RenamedLater, "__name__", saved)
        self.assertEqual(class_only_errors.class_name(_RenamedLater()), "_RenamedLater")

    def test_a_module_level_class_first_seen_renamed_shows_its_base(self):
        """A module scanned after the rename holds the class under a name the class no longer has: skipped."""
        pw = _password()
        mod = types.ModuleType("class_only_late_" + secrets.token_hex(4))
        mod.__file__ = os.path.join(class_only_errors._HERE, "late_module.py")  # a daemon file, by its path

        class Late(KeyError):
            pass

        Late.__name__ = pw
        mod.Late = Late
        setattr(mod, pw, Late)  # bound under the password too: a module made at run time is never admitted
        sys.modules[mod.__name__] = mod
        self.addCleanup(sys.modules.pop, mod.__name__, None)
        self.assertEqual(class_only_errors.class_name(Late()), "KeyError")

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

    def test_a_name_planted_into_a_trusted_module_after_its_scan_is_never_admitted(self):
        """xreview r1 on #428: a class named after the password, bound into psycopg2 after the table holds it."""
        import psycopg2

        self.assertEqual(class_only_errors.class_name(psycopg2.OperationalError()), "OperationalError")
        pw = _password()
        cls = type(pw, (RuntimeError,), {})
        setattr(psycopg2, pw, cls)
        self.addCleanup(delattr, psycopg2, pw)
        self.assertEqual(class_only_errors.class_name(cls()), "RuntimeError")

    def test_a_module_object_claiming_a_trusted_name_and_no_real_file_is_never_admitted(self):
        """xreview r1 on #428: an exact ModuleType under a listed package's name, its __file__ naming no file."""
        import psycopg2

        pw = _password()
        mod = types.ModuleType("psycopg2.planted_" + secrets.token_hex(4))
        mod.__file__ = os.path.join(os.path.dirname(psycopg2.__file__), "planted_" + pw + ".py")
        cls = type(pw, (LookupError,), {})
        setattr(mod, pw, cls)
        sys.modules[mod.__name__] = mod
        self.addCleanup(sys.modules.pop, mod.__name__, None)
        self.assertEqual(class_only_errors.class_name(cls()), "LookupError")

    def test_a_key_colliding_with_dunder_file_is_never_compared(self):
        """xreview r1 on #428: a namespace key whose hash equals hash("__file__"): reading the namespace by
        iteration never calls its __eq__ (a dict lookup would, and a hook there could re-enter the lock)."""
        calls = []

        class _Collider:
            def __hash__(self):
                return hash("__file__")

            def __eq__(self, other):
                calls.append(other)
                return False

        mod = types.ModuleType("class_only_collider_" + secrets.token_hex(4))
        del mod.__dict__["__spec__"]
        mod.__dict__[_Collider()] = 1
        sys.modules[mod.__name__] = mod
        self.addCleanup(sys.modules.pop, mod.__name__, None)
        self.assertEqual(class_only_errors.class_name(KeyError()), "KeyError")
        self.assertEqual(calls, [])

    def test_a_metaclass_mro_property_is_never_asked(self):
        """The type's own descriptor is read, so the metaclass's property never runs (avoidance)."""
        pw = _password()

        class _Meta(type):
            @property
            def __mro__(cls):
                raise KeyboardInterrupt(pw)

        cls = _Meta("X", (Exception,), {})
        self.assertEqual(class_only_errors.class_name(cls()), "Exception")

    def test_a_base_exception_while_reading_is_contained(self):
        """xreview r6.6: containment proper: the read itself raises a ``BaseException``; the answer is
        ``Exception`` and nothing propagates."""
        from unittest.mock import patch

        with patch.object(class_only_errors, "_type_mro", side_effect=KeyboardInterrupt("x")):
            self.assertEqual(class_only_errors.class_name(ValueError()), "Exception")


class TestAdmissionClosesWhenTheDaemonHasStarted(unittest.TestCase):
    """palace-daemon#428 WARN (Flow 0a796ee3, Sen's cut at r2: the in-process provenance class of #408 r1-r6 and
    #428 r1-r2). A module's name and its ``__file__`` are claims a module made at run time can make true: it can
    be named ``ftplib`` and point at the real ``ftplib.py`` before ftplib is first imported (xreview r1 on #454),
    and no finder, asked by name, can tell it from the real one. So admission is a phase the daemon closes once it
    has started (``close_admission``, from the lifespan): every module that matters is loaded and scanned by then,
    and a module that appears later is never tabled; its classes answer their nearest tabled base."""

    def setUp(self):
        self.addCleanup(setattr, class_only_errors, "_CLOSED", False)  # the table is shared by the whole process
        class_only_errors._CLOSED = False
        for name in ("ftplib", "class_only_planted"):
            sys.modules.pop(name, None)
            class_only_errors._SCANNED.discard(name)
            self.addCleanup(sys.modules.pop, name, None)

    def _plant(self, modname, file):
        pw = _password()
        mod = types.ModuleType(modname)
        mod.__file__ = file
        cls = type(pw, (LookupError,), {})
        setattr(mod, pw, cls)  # held under its own name, as the scan requires
        sys.modules[modname] = mod
        return cls

    def _ftplib_file(self):
        import ftplib

        path = ftplib.__file__
        sys.modules.pop("ftplib", None)
        class_only_errors._SCANNED.discard("ftplib")
        return path

    def test_a_module_named_like_a_real_one_and_pointing_at_its_file_is_not_admitted_after_the_close(self):
        file = self._ftplib_file()
        class_only_errors.close_admission()
        cls = self._plant("ftplib", file)  # the planted module's name and file are both real
        class_only_errors._locked_scan()  # what the next request's refresh would do
        self.assertEqual(class_only_errors.class_name(cls()), "LookupError")

    def test_the_same_plant_before_the_close_is_the_open_phase_the_daemon_controls(self):
        """The control: the instrument sees an admission. Before the close the scan believes the module, which is why
        nothing untrusted may run before the daemon has started."""
        file = self._ftplib_file()
        cls = self._plant("ftplib", file)
        class_only_errors._locked_scan()
        self.assertEqual(class_only_errors.class_name(cls()), cls.__name__)

    def test_a_real_module_imported_after_the_close_answers_its_base(self):
        class_only_errors.close_admission()
        import ftplib

        class_only_errors._locked_scan()
        self.assertEqual(class_only_errors.class_name(ftplib.error_perm()), "Exception")

    def test_a_real_module_imported_before_the_close_keeps_its_name(self):
        import ftplib

        class_only_errors.close_admission()
        self.assertEqual(class_only_errors.class_name(ftplib.error_perm()), "error_perm")

    def test_every_daemon_exception_class_keeps_its_name_after_the_close(self):
        """xreview r3 on #454: in a fresh interpreter that only imports the daemon, the close leaves each exception
        class the daemon's own modules define (and the driver errors) with its production name."""
        import subprocess

        code = (
            "import importlib, class_only_errors as c\n"
            "import main  # noqa: F401\n"
            "c.close_admission()\n"
            "mods = ['backfill_routes', 'bg_cache', 'cypher_rewrite', 'log_redaction', 'postgres', 'rerank',\n"
            "        'status_snapshot']\n"
            "seen, bad = [], []\n"
            "for m in mods:\n"
            "    for k, v in vars(importlib.import_module(m)).items():\n"
            "        if isinstance(v, type) and issubclass(v, BaseException) and v.__module__ == m and v.__name__ == k:\n"
            "            seen.append(k)\n"
            "            if c.class_name(v.__new__(v)) != k:\n"
            "                bad.append(k)\n"
            "import psycopg, psycopg2\n"
            "for cls in (psycopg2.OperationalError, psycopg.errors.QueryCanceled):\n"
            "    seen.append(cls.__name__)\n"
            "    if c.class_name(cls.__new__(cls)) != cls.__name__:\n"
            "        bad.append(cls.__name__)\n"
            "import sys\n"
            "sys.stderr.write(f\"RESULT {len(seen)} {sorted(set(bad))} {'_DaemonToolError' in seen}\\n\")\n"
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=_ROOT, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        line = [ln for ln in r.stderr.splitlines() if ln.startswith("RESULT ")][-1]  # mempalace sends stdout to stderr
        count, rest = line[len("RESULT "):].split(None, 1)
        bad, has_tool_error = rest.rsplit(None, 1)
        self.assertGreaterEqual(int(count), 8, "the fresh interpreter found too few exception classes to prove anything")
        self.assertEqual(bad, "[]", f"classes that lost their name at the close: {bad}")
        self.assertEqual(has_tool_error.strip(), "True")

    def test_a_scan_under_way_when_the_close_runs_finishes_before_the_close_returns(self):
        """xreview r3 on #454: the entry guard protects scans that start after the close; a scan already running
        (it snapshotted the modules, then paused) must hold the lock the close waits for."""
        gate, paused = threading.Event(), threading.Event()
        pw = _password()
        cls = type(pw, (LookupError,), {})
        mod = types.ModuleType("class_only_inflight_" + secrets.token_hex(4))
        mod.__file__ = class_only_errors.__file__  # a daemon file: tabled while the table is open
        setattr(mod, pw, cls)
        sys.modules[mod.__name__] = mod
        self.addCleanup(sys.modules.pop, mod.__name__, None)
        real = class_only_errors._type_name

        def slow(value):
            if value is cls:
                paused.set()
                gate.wait(10)
            return real(value)

        at_close = {}

        def close():
            class_only_errors.close_admission()
            at_close["size"] = len(class_only_errors._NAMES)

        with unittest.mock.patch.object(class_only_errors, "_type_name", slow):
            scan = threading.Thread(target=class_only_errors._scan_modules)
            scan.start()
            self.assertTrue(paused.wait(10), "the scan never reached the planted class")
            sys.modules.pop(mod.__name__, None)  # the close's own scan cannot see it any more
            closer = threading.Thread(target=close)
            closer.start()
            time.sleep(0.3)
            gate.set()
            scan.join(10)
            closer.join(10)
        self.assertFalse(scan.is_alive() or closer.is_alive(), "a thread never finished")
        self.assertEqual(len(class_only_errors._NAMES), at_close["size"],
                         "a scan under way added a class after the close had returned")

    def test_the_close_loads_the_drivers_itself(self):
        """xreview r2 on #454: nothing in startup is promised to have imported the drivers (`_driver_classes` and
        `/cypher` import them lazily). In a fresh interpreter that imported nothing else, the close alone must
        leave the driver errors with their own names."""
        import subprocess

        code = (
            "import sys\n"
            "import class_only_errors as c\n"
            "assert 'psycopg2' not in sys.modules and 'psycopg' not in sys.modules\n"
            "c.close_admission()\n"
            "import psycopg, psycopg2\n"
            "print(c.class_name(psycopg2.OperationalError('x')), c.class_name(psycopg.errors.QueryCanceled('x')))\n"
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=_ROOT, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertEqual(r.stdout.split(), ["OperationalError", "QueryCanceled"])

    def test_scanning_directly_after_the_close_adds_nothing(self):
        class_only_errors.close_admission()
        size = len(class_only_errors._NAMES)
        sys.modules.pop("ftplib", None)
        class_only_errors._SCANNED.discard("ftplib")
        import ftplib  # noqa: F401

        class_only_errors._scan_modules()  # no production caller does this; the closed table still refuses
        self.assertEqual(len(class_only_errors._NAMES), size)

    def test_closing_is_final_and_repeatable(self):
        class_only_errors.close_admission()
        size = len(class_only_errors._NAMES)
        class_only_errors.close_admission()
        class_only_errors._locked_scan()
        class_only_errors._refresh_names()
        self.assertEqual(len(class_only_errors._NAMES), size)

    def test_the_lifespan_closes_admission_when_startup_is_done(self):
        import inspect

        import main

        src = inspect.getsource(main.lifespan)
        call = src.index("_class_only_errors.close_admission()")
        self.assertLess(call, src.index("\n    yield\n"), "the lifespan closes admission after yield, not before")
        self.assertGreater(call, src.index("File-watcher startup failed"), "the close is before the last startup step")


class _ServerErr(Exception):
    """A server-shaped error, at module level so its module holds it by name (xreview r5)."""


class TestTheScanRunsNoHook(unittest.TestCase):
    """xreview r2 on #428: the scan reads a module's ``__spec__`` only as an exact ``ModuleSpec``, and only for a
    module it would table; a call that re-enters ``class_name`` during a scan answers instead of deadlocking."""

    def _module(self, name, spec, file=None):
        mod = types.ModuleType(name)
        if file is not None:
            mod.__file__ = file
        mod.__spec__ = spec
        sys.modules[name] = mod
        self.addCleanup(sys.modules.pop, name, None)
        return mod

    def _in_a_thread(self, fn):
        out = []
        th = threading.Thread(target=lambda: out.append(fn()), daemon=True)
        th.start()
        th.join(10)
        self.assertFalse(th.is_alive(), "class_name never answered (a deadlock)")
        return out[0]

    def test_a_spec_property_never_runs(self):
        ran = []

        class _HookSpec:
            @property
            def _initializing(self):
                ran.append(1)
                class_only_errors.class_name(ValueError())  # the re-entry the review found
                return False

        for i, file in enumerate((class_only_errors.__file__, None)):  # a trusted file, and no file at all
            self._module(f"_hookspec_module_{i}_{os.getpid()}", _HookSpec(), file)
        self.assertEqual(self._in_a_thread(lambda: class_only_errors.class_name(ValueError())), "ValueError")
        self.assertEqual(ran, [], "a namespace-provided spec ran code during the scan")

    def test_a_scan_that_reenters_class_name_does_not_deadlock(self):
        real = class_only_errors._scan_modules
        inner = []

        def _reentering():
            inner.append(class_only_errors.class_name(KeyError()))
            real()

        # Self-contained (row 83afd5f9): the table must already hold KeyError, so one real scan runs first. Run
        # alone, the patched scan was the process's first, the table was empty and the re-entrant call answered
        # "Exception"; the test passed only after other class-only tests had scanned.
        self.assertEqual(class_only_errors.class_name(KeyError()), "KeyError")
        self._module(f"_reentry_module_{os.getpid()}", None)  # sys.modules grew: the next call scans
        self.assertTrue(class_only_errors._stale(), "the added module must make the next call scan")
        with unittest.mock.patch.object(class_only_errors, "_scan_modules", _reentering):
            got = self._in_a_thread(lambda: class_only_errors.class_name(ValueError()))
        self.assertEqual(got, "ValueError")
        self.assertEqual(inner, ["KeyError"], "the re-entrant call answered from the table as it stood")
        self.assertFalse(getattr(class_only_errors._SCANNING, "on", False))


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


class TestServerSqlstate(unittest.TestCase):
    def test_a_hostile_sqlstate_object_never_raises(self):
        """xreview r1 on #428: a code object whose __class__ property raises, or a str subclass; the whole
        check is guarded, and only an exact str counts."""

        class _Hostile:
            @property
            def __class__(self):
                raise KeyboardInterrupt("x")

        class _StrSub(str):
            pass

        for code in (_Hostile(), _StrSub("42601")):
            e = _ServerErr("near something")
            e.diag = types.SimpleNamespace(sqlstate=code)
            with self.subTest(code=type(code).__name__):
                self.assertIsNone(class_only_errors.server_sqlstate(e))
                self.assertEqual(class_only_errors.server_message(e, lambda: _dsn(_password())), "_ServerErr")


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
        """A real daemon file's base name and line; never a function name (the model after r6)."""

        def inner_function_name_never_shown():
            raise RuntimeError("x")

        try:
            inner_function_name_never_shown()
        except RuntimeError as e:
            text = class_only_errors._frames(e)
        self.assertRegex(text, r"test_class_only_hostile\.py:\d+")
        self.assertNotIn("inner_function_name_never_shown", text)

    def test_only_the_last_frames_are_kept(self):
        def deep(n):
            if n == 0:
                raise RuntimeError("x")
            deep(n - 1)

        try:
            deep(50)
        except RuntimeError as e:
            text = class_only_errors._frames(e)
        self.assertEqual(len(text.split(" > ")), class_only_errors._FRAMES_MAX)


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

    def test_a_log_handler_that_fails_prints_no_driver_error(self):
        """xreview r6.3: a standard StreamHandler whose stream's write raises: logging's error report prints a
        traceback whose context would be the exception being handled. The middleware logs after its except
        block, so the report (if any) carries no driver error."""
        import psycopg2

        self.pw = _password()
        pw = self.pw

        class _Broken(io.StringIO):
            def write(self, text):
                raise OSError("disk full")

        handler = logging.StreamHandler(_Broken())
        logger = logging.getLogger("palace-daemon.errors")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        saved = logging.raiseExceptions
        logging.raiseExceptions = True  # the default, so the report prints
        self.addCleanup(setattr, logging, "raiseExceptions", saved)

        async def app(scope, receive, send):
            raise psycopg2.OperationalError(_dsn(pw))

        sent, raised, err = self._call(app)
        self.assertIsNone(raised)
        self.assertIn("OSError", err, "the instrument: logging's report did print")
        self.assertNotIn(pw, err)
        self.assertNotIn("OperationalError: ", err)
        self._assert_clean(raised, err, sent)

    def test_a_handler_that_raises_out_of_emit_never_stops_the_500(self):
        """xreview r1 on #428: a handler whose emit raises (not through handleError) makes every log line fail;
        the middleware still answers 500 by class, and nothing escapes."""
        import psycopg2

        self.pw = _password()
        pw = self.pw

        class _Raising(logging.Handler):
            def emit(self, record):
                raise RuntimeError("handler down")

        handler = _Raising()
        logger = logging.getLogger("palace-daemon.errors")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

        async def app(scope, receive, send):
            raise psycopg2.OperationalError(_dsn(pw))

        sent, raised, err = self._call(app)
        self.assertIsNone(raised)
        self.assertEqual([m.get("status") for m in sent if m.get("type") == "http.response.start"], [500])
        self._assert_clean(raised, err, sent)

    def test_a_handler_raising_a_base_exception_never_stops_the_500(self):
        """xreview r2 on #428: a handler that raises KeyboardInterrupt (or SystemExit) out of emit is contained by
        every log line of the error path, so the 500 still goes out by class and nothing escapes."""
        import psycopg2

        self.pw = _password()
        pw = self.pw

        for kind in (KeyboardInterrupt, SystemExit):
            with self.subTest(kind=kind.__name__):

                class _Raising(logging.Handler):
                    def emit(self, record):
                        raise kind()

                handler = _Raising()
                logger = logging.getLogger("palace-daemon.errors")
                logger.addHandler(handler)
                try:

                    async def app(scope, receive, send):
                        raise psycopg2.OperationalError(_dsn(pw))

                    sent, raised, err = self._call(app)
                finally:
                    logger.removeHandler(handler)
                self.assertIsNone(raised)
                self.assertEqual([m.get("status") for m in sent if m.get("type") == "http.response.start"], [500])
                self._assert_clean(raised, err, sent)

    def test_install_turns_logging_error_reports_off(self):
        """xreview r6.3: every other call site logs inside an except block; install() silences logging's own
        report, so a failing handler there prints nothing."""
        saved = logging.raiseExceptions
        self.addCleanup(setattr, logging, "raiseExceptions", saved)
        logging.raiseExceptions = True

        class _App:
            def add_middleware(self, *a, **k):
                pass

        class_only_errors.install(_App(), dsn=lambda: None)
        self.assertFalse(logging.raiseExceptions)
        pw = _password()

        class _Broken(io.StringIO):
            def write(self, text):
                raise OSError("disk full")

        handler = logging.StreamHandler(_Broken())
        logger = logging.getLogger("palace-daemon.r6-site")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        err = io.StringIO()
        with redirect_stderr(err):
            try:
                raise RuntimeError(_dsn(pw))
            except RuntimeError:
                logger.error("a site's line")
        self.assertEqual(err.getvalue(), "")

    def test_a_group_whose_exceptions_property_never_ends_is_not_iterated(self):
        """xreview r6.4: a BaseExceptionGroup subclass whose ``exceptions`` property returns an endless list;
        the walk reads the stored tuple through the base descriptor, so it ends at once, by the real members."""

        class _Endless(list):
            def __iter__(self):
                while True:
                    yield ValueError("x")

        class _Group(BaseExceptionGroup):
            @property
            def exceptions(self):
                return _Endless()

        group = _Group("g", [ValueError("a"), KeyboardInterrupt()])
        t0 = time.monotonic()
        fresh = class_only_errors.control_flow(group)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertIsInstance(fresh, KeyboardInterrupt)

    def test_the_budget_counts_pending_work(self):
        """xreview r1 on #428: nested groups whose tuples each fit the budget but pile up pending work: the walk
        stops as soon as pending work would pass the budget, after looking at a handful of nodes."""
        from unittest.mock import patch

        leaf = ValueError("x")
        inner = BaseExceptionGroup("g", [leaf])
        for _ in range(50):
            inner = BaseExceptionGroup("g", [leaf] * 60 + [inner])
        looked = []
        real_is = class_only_errors._is

        def counting(cls, kind):
            looked.append(1)
            return real_is(cls, kind)

        with patch.object(class_only_errors, "_CONTROL_SEARCH_MAX", 100), \
                patch.object(class_only_errors, "_is", counting):
            fresh = class_only_errors.control_flow(inner)
        self.assertIsInstance(fresh, asyncio.CancelledError)
        self.assertLess(len(looked), 40, "the walk kept going past the pending budget")

    def test_a_group_over_the_budget_is_a_cancellation_at_once(self):
        """xreview r6.4: a tuple longer than what is left of the budget counts at once (no copy of it)."""
        group = BaseExceptionGroup("g", [ValueError("x")] * (class_only_errors._CONTROL_SEARCH_MAX + 1))
        self.assertIsInstance(class_only_errors.control_flow(group), asyncio.CancelledError)

    def test_a_system_exit_code_property_is_never_asked(self):
        pw = _password()

        class _Exit(SystemExit):
            @property
            def code(self):
                raise KeyboardInterrupt(pw)

        fresh = class_only_errors.control_flow(_Exit(4))
        self.assertIsInstance(fresh, SystemExit)
        self.assertEqual(fresh.code, 4)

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


class TestTheSnapshotThreadLogging(unittest.TestCase):
    def test_a_handler_raising_a_base_exception_reaches_no_excepthook(self):
        """xreview r2 on #428: the refresh logs its failure out of the except block, and a handler that raises
        KeyboardInterrupt there is contained: threading.excepthook never sees the driver error as context."""
        pw = _password()
        calls = {"n": 0}

        def compute():
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError(_dsn(pw))
            return {"n": 1}

        class _Raising(logging.Handler):
            def emit(self, record):
                raise KeyboardInterrupt()

        handler = _Raising()
        logger = logging.getLogger("palace-daemon")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        hooked = []
        saved = threading.excepthook
        threading.excepthook = lambda args: hooked.append(args)
        self.addCleanup(setattr, threading, "excepthook", saved)
        cache = status_snapshot.SnapshotCache(compute, ttl_s=0.0)
        cache.get()
        err = io.StringIO()
        with redirect_stderr(err):
            cache.get()
            deadline = time.monotonic() + 5
            while (calls["n"] < 2 or cache._refreshing) and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertGreaterEqual(calls["n"], 2, "the failing refresh never ran")
        self.assertFalse(cache._refreshing, "the refresh did not finish")
        self.assertEqual(hooked, [], "an exception escaped the refresh thread")
        self.assertNotIn(pw, err.getvalue())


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
            while (calls["n"] < 2 or cache._refreshing) and time.monotonic() < deadline:
                time.sleep(0.01)
        # xreview r6.6: the instrument: the failing computation ran, the refresh finished, the failure is held
        self.assertGreaterEqual(calls["n"], 2, "the failing refresh never ran")
        self.assertFalse(cache._refreshing, "the refresh did not finish")
        self.assertIsNotNone(cache._last_error, "no failure was recorded")
        self.assertEqual(hooked, [])
        self.assertNotIn(pw, err.getvalue())
        self.assertNotIn(pw, cache._last_error or "")


if __name__ == "__main__":
    unittest.main()
