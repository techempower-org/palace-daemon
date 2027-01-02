"""palace_secrets.py's arguments (Flow 31d7d1dc): ``--help``/``-h`` print usage and exit 0, and any argument the
check does not know prints usage to stderr and exits 2. Neither runs the nightly check.

Before this, main() branched only on ``--refile`` and ``--stopped``, so ``--help``, ``-h`` or a typo ran the FULL
nightly check: the miner probe, the shard scan and, with PALACE_SECRETS_REDACT=1, the redact pass (ha ran
``--help`` by hand on 2026-12-27 at 07:44).

Every test runs in-process, with the check's entry points patched to fail if reached: a red run of this file
must never start a real check against whatever database the host's environment names.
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
    spec = importlib.util.spec_from_file_location(f"check_{name}_args", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


psec = _load("palace_secrets")


class _Ran(Exception):
    """A check entry point was reached."""


class ArgsBase(unittest.TestCase):
    def setUp(self):
        self.reached = []

        def trap(name):
            def f(*a, **k):
                self.reached.append(name)
                raise _Ran(name)

            return f

        patches = [
            mock.patch.object(psec, "run", trap("run")),
            mock.patch.object(psec, "body", trap("body")),
            mock.patch.object(psec, "write_receipt", trap("write_receipt")),
            mock.patch.object(psec, "emit", trap("emit")),
            mock.patch.object(psec, "refile_main", trap("refile_main")),
            mock.patch.dict(os.environ, {"INVOCATION_ID": "args-test"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = psec.main(argv)
            except _Ran:
                rc = "ran"
        return rc, out.getvalue(), err.getvalue()


class TestHelpPrintsUsageAndExitsZero(ArgsBase):
    def _assert_help(self, flag):
        rc, out, err = self.call([flag])
        self.assertEqual(rc, 0, f"{flag}: rc {rc!r}, reached {self.reached}")
        self.assertEqual(self.reached, [], f"{flag} reached {self.reached}")
        self.assertIn("usage:", out.lower())
        for form in ("--refile", "--stopped", "--help"):
            self.assertIn(form, out, f"{flag}: usage does not name {form}")
        self.assertEqual(err, "", f"{flag}: help belongs on stdout")

    def test_long_help(self):
        self._assert_help("--help")

    def test_short_help(self):
        self._assert_help("-h")


class TestAnUnknownArgumentPrintsUsageAndExitsTwo(ArgsBase):
    UNKNOWN = (
        ["--hepl"],
        ["help"],
        ["-x"],
        ["--refile-since"],  # not --refile: the prefix is not the flag
        ["--stoped"],
        ["--redact"],
        ["--stopped", "extra"],  # --stopped takes nothing after it
        ["--stopped", "--help"],
        ["--help", "--stopped"],
        [""],
    )

    def test_each_unknown_argument_is_refused_without_running(self):
        for argv in self.UNKNOWN:
            with self.subTest(argv=argv):
                self.reached.clear()
                rc, out, err = self.call(argv)
                self.assertEqual(rc, 2, f"{argv}: rc {rc!r}, reached {self.reached}")
                self.assertEqual(self.reached, [], f"{argv} reached {self.reached}")
                self.assertEqual(out, "", f"{argv}: an error prints nothing on stdout (a CHECK line goes there)")
                self.assertIn("usage:", err.lower())
                self.assertIn("--refile", err)

    def test_the_refused_argument_is_named(self):
        rc, _out, err = self.call(["--hepl"])
        self.assertEqual(rc, 2)
        self.assertIn("--hepl", err)

    def test_the_first_unknown_argument_is_named_not_the_first_argument(self):
        # A known flag followed by an unknown word: the message names the word, not the flag.
        rc, _out, err = self.call(["--stopped", "extra"])
        self.assertEqual(rc, 2)
        self.assertIn("'extra'", err)


class TestTheKnownFormsAreUnchanged(ArgsBase):
    def test_no_argument_runs_the_nightly_check(self):
        rc, _out, _err = self.call([])
        self.assertEqual(rc, "ran")
        self.assertEqual(self.reached, ["run"])

    def test_refile_goes_to_its_own_parser_with_its_arguments(self):
        seen = []
        with mock.patch.object(psec, "refile_main", lambda argv: seen.append(argv) or 0):
            rc, _out, _err = self.call(["--refile", "--since", "2026-12-25T20:44", "--help"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [["--since", "2026-12-25T20:44", "--help"]])
        self.assertEqual(self.reached, [])

    def test_stopped_alone_is_the_stop_post_and_never_runs_the_check(self):
        with mock.patch.object(psec, "stopped_line", lambda *a: ""):
            rc, out, _err = self.call(["--stopped"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.reached, [])
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
