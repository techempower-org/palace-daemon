"""/health names the commit each part of the running code was started from.

/health named the redactor's source hash but no commit, so a deploy could not be read back from the service: the
only way to know what a daemon runs was to read the trees on disk, which can move after the start. Now /health has
"code": {"palace_daemon": <sha>, "mempalace": <sha>}, each the HEAD of the git checkout that holds that code, read
once at import like redact_sha. A part that is not in a checkout, or that git cannot read, is None; reading never
raises and never holds the start for long. Only shas: no path, branch or environment value, since /health is open.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main

_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd, *args):
    env = dict(_GIT_ENV, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def _repo(root: Path, tracked: str = "pkg/mod.py") -> str:
    """A git repo at root with one committed file; returns its HEAD sha."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    f = root / tracked
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x = 1\n")
    _git(root, "add", tracked)
    _git(root, "commit", "-q", "-m", "one")
    return _git(root, "rev-parse", "HEAD")


class CheckoutHead(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pd-code-sha-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))

    def test_a_tracked_file_names_its_checkouts_head(self):
        sha = _repo(self.tmp / "r")
        self.assertEqual(main._checkout_head(self.tmp / "r" / "pkg" / "mod.py"), sha)

    def test_a_new_commit_is_what_a_new_read_names(self):
        _repo(self.tmp / "r")
        (self.tmp / "r" / "pkg" / "mod.py").write_text("x = 2\n")
        _git(self.tmp / "r", "commit", "-q", "-am", "two")
        self.assertEqual(main._checkout_head(self.tmp / "r" / "pkg" / "mod.py"),
                         _git(self.tmp / "r", "rev-parse", "HEAD"))

    def test_a_file_outside_any_checkout_is_none(self):
        f = self.tmp / "plain" / "mod.py"
        f.parent.mkdir(parents=True)
        f.write_text("x = 1\n")
        self.assertIsNone(main._checkout_head(f))

    def test_an_untracked_file_inside_another_checkout_is_none(self):
        # a package installed into a venv that sits inside some other checkout is not that checkout's code
        _repo(self.tmp / "outer")
        f = self.tmp / "outer" / ".venv" / "site-packages" / "mempalace" / "__init__.py"
        f.parent.mkdir(parents=True)
        f.write_text("x = 1\n")
        self.assertIsNone(main._checkout_head(f))

    def test_a_checkout_with_no_commit_is_none(self):
        (self.tmp / "empty").mkdir()
        _git(self.tmp / "empty", "init", "-q")
        f = self.tmp / "empty" / "mod.py"
        f.write_text("x = 1\n")
        self.assertIsNone(main._checkout_head(f))

    def test_git_missing_timing_out_or_failing_is_none(self):
        f = self.tmp / "r" / "pkg" / "mod.py"
        _repo(self.tmp / "r")
        for err in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 2), OSError("no fork"),
                    RuntimeError("anything")):
            with patch.object(main.subprocess, "run", side_effect=err):
                self.assertIsNone(main._checkout_head(f), repr(err))

    def test_output_that_is_not_a_sha_is_none(self):
        f = self.tmp / "r" / "pkg" / "mod.py"
        _repo(self.tmp / "r")
        for out in ("", "HEAD", "/home/someone/repo", "abc123", "g" * 40, "a" * 40 + " main", "x" + "a" * 40):
            fake = MagicMock(returncode=0, stdout=out + "\n")
            with patch.object(main.subprocess, "run", return_value=fake):
                self.assertIsNone(main._checkout_head(f), out)

    def test_each_git_call_has_a_short_timeout(self):
        f = self.tmp / "r" / "pkg" / "mod.py"
        _repo(self.tmp / "r")
        seen = []
        real = subprocess.run

        def spy(*a, **k):
            seen.append(k.get("timeout"))
            return real(*a, **k)

        with patch.object(main.subprocess, "run", side_effect=spy):
            main._checkout_head(f)
        self.assertTrue(seen)
        self.assertTrue(all(t is not None and 0 < t <= 5 for t in seen), seen)

    def test_a_git_dir_in_the_environment_does_not_redirect_the_read(self):
        sha = _repo(self.tmp / "r")
        other = self.tmp / "other"
        _repo(other, "y.py")
        (other / "y.py").write_text("y = 2\n")
        _git(other, "commit", "-q", "-am", "two")
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            self.assertEqual(main._checkout_head(self.tmp / "r" / "pkg" / "mod.py"), sha)


class LoadedCodeShas(unittest.TestCase):
    def test_each_part_is_read_from_its_own_code(self):
        tmp = Path(tempfile.mkdtemp(prefix="pd-code-sha-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmp)], check=False))
        sha = _repo(tmp / "mp", "mempalace/__init__.py")
        fake = MagicMock(__file__=str(tmp / "mp" / "mempalace" / "__init__.py"))
        with patch.dict(sys.modules, {"mempalace": fake}):
            shas = main._loaded_code_shas()
        self.assertEqual(shas["mempalace"], sha)
        self.assertEqual(shas["palace_daemon"], main._checkout_head(main.__file__))
        self.assertNotEqual(shas["palace_daemon"], sha)

    def test_mempalace_not_importable_is_none(self):
        with patch.dict(sys.modules, {"mempalace": None}):
            self.assertIsNone(main._loaded_code_shas()["mempalace"])


class HealthCode(unittest.IsolatedAsyncioTestCase):
    async def _health(self):
        with patch.object(main._mp, "handle_request", return_value={"jsonrpc": "2.0", "id": 1, "result": {}}), \
             patch.object(main._mp, "_get_collection", return_value=MagicMock()), \
             patch.object(main, "_crash_loop_state", return_value={"crash_loop": False}), \
             patch.object(main, "_db_errors_summary", return_value={}), \
             patch.object(main, "_memcg_snapshot", return_value=None), \
             patch.object(main, "_unreadable_holds", return_value=[]):
            resp = await main.health()
        return resp if isinstance(resp, dict) else json.loads(resp.body)

    async def test_health_names_both_parts(self):
        body = await self._health()
        self.assertIn("code", body)
        self.assertEqual(set(body["code"]), {"palace_daemon", "mempalace"})
        for part, sha in body["code"].items():
            self.assertTrue(sha is None or _SHA.fullmatch(sha), (part, sha))

    async def test_the_values_are_the_ones_read_at_import(self):
        with patch.object(main, "_CODE_SHAS", {"palace_daemon": "a" * 40, "mempalace": None}):
            body = await self._health()
        self.assertEqual(body["code"], {"palace_daemon": "a" * 40, "mempalace": None})

    async def test_health_does_not_run_git(self):
        with patch.object(main.subprocess, "run", side_effect=AssertionError("git ran during /health")) as run:
            await self._health()
            await self._health()
        run.assert_not_called()

    async def test_the_code_field_holds_no_path(self):
        body = await self._health()
        text = json.dumps(body["code"])
        self.assertNotIn("/", text)
        self.assertNotIn(os.sep, text)
        self.assertNotIn(_ROOT, json.dumps(body))

    def test_the_daemon_sha_is_this_checkouts_head(self):
        try:
            head = _git(_ROOT, "rev-parse", "HEAD")
            _git(_ROOT, "ls-files", "--error-unmatch", "--", "main.py")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("the daemon's code is not in a git checkout here")
        self.assertEqual(main._CODE_SHAS["palace_daemon"], head)


if __name__ == "__main__":
    unittest.main()
