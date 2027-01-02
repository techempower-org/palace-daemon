"""canonical_migration.py's options must be spelled in full.

With argparse's default ``allow_abbrev=True`` a prefix of ``--apply`` (``--app``, ``--appl``) parsed as ``--apply`` and
a dry run became a graph write; the same held for the options that widen a write (``--i-have-a-backup``,
``--drop-code-tokens``, ``--remap-existing``). A prefix must exit 2 before anything is read or written; the full
spellings and the dry-run default parse as before.

In-process, nothing real: the vocabulary read, the mapper, the plan and the apply step are all patched.
"""

from __future__ import annotations

import importlib.util
import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "canonical_migration.py")
_spec = importlib.util.spec_from_file_location("canonical_migration_args", _SCRIPT)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


class _Stub:
    def __init__(self, *a, **k):
        pass


class Args(unittest.TestCase):
    def setUp(self):
        self.reached = []
        self.applied = []

        def record(name, value=None):
            def f(*a, **k):
                self.reached.append(name)
                return value

            return f

        patches = [
            mock.patch.object(mig, "_load_vocab", record("_load_vocab", [])),
            mock.patch.object(mig, "CanonicalMapper", _Stub),
            mock.patch.object(mig, "build_plan", record("build_plan", {})),
            mock.patch.object(mig, "print_plan", record("print_plan")),
            mock.patch.object(mig, "_apply", lambda plan, args: self.applied.append(args)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = mig.main(argv)
            except SystemExit as exc:
                rc = exc.code
        return rc, err.getvalue()

    def test_a_prefix_of_a_write_option_is_refused_before_anything_is_read(self):
        for opt in ("--a", "--ap", "--app", "--appl", "--i", "--i-have", "--drop", "--drop-code", "--remap",
                    "--remap-exist"):
            with self.subTest(opt=opt):
                self.reached.clear()
                self.applied.clear()
                rc, err = self.call([opt])
                self.assertEqual(rc, 2, f"{opt}: rc {rc!r}, reached {self.reached}")
                self.assertIn(opt, err)
                self.assertEqual((self.reached, self.applied), ([], []), f"{opt} got past the parser")

    def test_a_prefix_beside_the_full_apply_is_refused_too(self):
        rc, err = self.call(["--apply", "--i-have"])
        self.assertEqual(rc, 2)
        self.assertIn("--i-have", err)
        self.assertEqual(self.applied, [])

    def test_the_full_apply_still_reaches_the_apply_step(self):
        rc, _err = self.call(["--apply", "--i-have-a-backup", "--drop-code-tokens", "--remap-existing"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.applied), 1)
        args = self.applied[0]
        self.assertTrue(args.apply and args.i_have_a_backup and args.drop_code_tokens and args.remap_existing)

    def test_no_option_is_the_dry_run(self):
        rc, _err = self.call([])
        self.assertEqual(rc, 0)
        self.assertEqual(self.reached, ["_load_vocab", "build_plan", "print_plan"])
        self.assertEqual(self.applied, [])


if __name__ == "__main__":
    unittest.main()
