"""key_exposure.py and refile_zero.py take only their unit's two forms: no argument (the check) and ``--stopped``
(ExecStopPost). ``--help``/``-h`` print usage and exit 0; any other argument is named, usage goes to stderr, and the
exit is 2. None of them starts the check.

Before this, both mains compared argv with ``["--stopped"]`` only, so ``--help``, ``-h`` or a typo ran the whole check
(palace_secrets.py had the same fall-through until its own arguments were checked).

Every test runs in-process with the checks' entry points patched to fail if reached: a red run of this file must never
start a real check.
"""

from __future__ import annotations

import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"check_{name}_args_refused", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ke = _load("key_exposure")
rz = _load("refile_zero")


class _Ran(BaseException):
    """A check entry point was reached. BaseException: key_exposure's main catches every Exception (so an old ok
    never stands) and would turn the trap into a fail line."""


UNKNOWN = (
    ["--hepl"],
    ["help"],
    ["-x"],
    ["--stoped"],
    ["--stopped", "extra"],  # --stopped takes nothing after it
    ["--stopped", "--help"],
    ["--help", "--stopped"],
    [""],
)


class _Args:
    """Shared cases; a subclass names the module, its file name and the entry points to trap."""

    mod = None
    prog = ""
    traps = ()

    def setUp(self):
        self.reached = []

        def trap(name):
            def f(*a, **k):
                self.reached.append(name)
                raise _Ran(name)

            return f

        patches = [mock.patch.object(self.mod, n, trap(n)) for n in self.traps]
        patches.append(mock.patch.dict(os.environ, {"INVOCATION_ID": "args-test"}))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(sys, "argv", [self.prog, *argv]):
            try:
                rc = self.mod.main()
            except _Ran:
                rc = "ran"
        return rc, out.getvalue(), err.getvalue()

    def test_help_prints_usage_on_stdout_and_exits_zero(self):
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                self.reached.clear()
                rc, out, err = self.call([flag])
                self.assertEqual(rc, 0, f"{flag}: rc {rc!r}, reached {self.reached}")
                self.assertEqual(self.reached, [])
                self.assertIn("usage:", out.lower())
                self.assertIn("--stopped", out)
                self.assertEqual(err, "", f"{flag}: help belongs on stdout")

    def test_an_unknown_argument_is_refused_with_two_and_never_runs(self):
        for argv in UNKNOWN:
            with self.subTest(argv=argv):
                self.reached.clear()
                rc, out, err = self.call(argv)
                self.assertEqual(rc, 2, f"{argv}: rc {rc!r}, reached {self.reached}")
                self.assertEqual(self.reached, [], f"{argv} reached {self.reached}")
                self.assertEqual(out, "", f"{argv}: an error prints nothing on stdout")
                self.assertIn("usage:", err.lower())

    def test_the_first_unknown_argument_is_named(self):
        for argv, word in (
            (["--hepl"], "'--hepl'"),
            (["--stopped", "extra"], "'extra'"),
            (["--bogus", "extra"], "'--bogus'"),  # the first one, not the last
        ):
            with self.subTest(argv=argv):
                rc, _out, err = self.call(argv)
                self.assertEqual(rc, 2)
                self.assertIn(word, err)


class KeyExposure(_Args, unittest.TestCase):
    mod = ke
    prog = "key_exposure.py"
    traps = ("stopped", "syncthing_folders", "offsite_sets", "judge", "emit")

    def test_no_argument_runs_the_check(self):
        rc, _out, _err = self.call([])
        self.assertEqual(rc, "ran")
        self.assertEqual(self.reached, ["syncthing_folders"])

    def test_stopped_alone_is_the_stop_post(self):
        rc, _out, _err = self.call(["--stopped"])
        self.assertEqual(rc, "ran")
        self.assertEqual(self.reached, ["stopped"])


class RefileZero(_Args, unittest.TestCase):
    mod = rz
    prog = "refile_zero.py"
    traps = ("run", "body", "emit", "write_receipt", "stopped_line")

    def test_no_argument_runs_the_check(self):
        rc, _out, _err = self.call([])
        self.assertEqual(rc, "ran")
        self.assertEqual(self.reached, ["run"])

    def test_stopped_alone_is_the_stop_post(self):
        rc, _out, _err = self.call(["--stopped"])
        self.assertEqual(rc, "ran")
        self.assertEqual(self.reached, ["stopped_line"])


if __name__ == "__main__":
    unittest.main()
