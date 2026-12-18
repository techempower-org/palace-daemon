"""The FlashRank model lives in a daemon-owned directory, not FlashRank's default /tmp.

``flashrank.Ranker`` defaults ``cache_dir`` to ``/tmp``, a directory every user on the host can write to: a model
there can be swapped by anyone. ``rerank.py`` now passes ``PALACE_RERANK_CACHE_DIR`` (default
``~/.cache/palace-daemon/flashrank``), created 0700, and refuses one that already exists with group or other bits,
another owner, or as a symlink. A refusal is a load failure like any other: rerank is off, logged, not retried.

A stand-in ``flashrank`` module records what ``Ranker`` was given: no network and no model.
"""
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import rerank  # (daemon-root module, after the sys.path insert)


class _FakeFlashrank:
    def __init__(self):
        self.calls = []
        fake = self

        class Ranker:
            def __init__(self, **kwargs):
                fake.calls.append(kwargs)

        self.module = types.ModuleType("flashrank")
        self.module.Ranker = Ranker


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


class TestTheRerankCacheDir(unittest.TestCase):
    def setUp(self):
        self.flashrank = _FakeFlashrank()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        os.chmod(self.base, 0o700)
        self._patches = [patch.dict(sys.modules, {"flashrank": self.flashrank.module})]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        rerank._ranker = None
        rerank._ranker_load_error = None
        self.addCleanup(self._reset)

    @staticmethod
    def _reset():
        rerank._ranker = None
        rerank._ranker_load_error = None

    def _load(self, env):
        with patch.dict(os.environ, env):
            if "PALACE_RERANK_CACHE_DIR" not in env:
                os.environ.pop("PALACE_RERANK_CACHE_DIR", None)
            return rerank._get_ranker()

    def test_the_ranker_is_given_the_configured_dir_created_0700(self):
        want = self.base / "models" / "flashrank"
        old = os.umask(0o022)  # a usual umask: a plain mkdir would give 0755
        try:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        finally:
            os.umask(old)
        self.assertIsNotNone(got, rerank._ranker_load_error)
        self.assertEqual(len(self.flashrank.calls), 1)
        self.assertEqual(self.flashrank.calls[0].get("cache_dir"), str(want))
        self.assertTrue(want.is_dir())
        self.assertEqual(_mode(want), 0o700)

    def test_the_default_is_under_the_daemons_own_cache_both_levels_0700(self):
        home = self.base / "home"
        home.mkdir(mode=0o700)
        old = os.umask(0o022)
        try:
            with patch("pathlib.Path.home", return_value=home):
                got = self._load({})
        finally:
            os.umask(old)
        want = home / ".cache" / "palace-daemon" / "flashrank"
        self.assertIsNotNone(got, rerank._ranker_load_error)
        self.assertEqual(self.flashrank.calls[0].get("cache_dir"), str(want))
        self.assertEqual(_mode(want), 0o700)
        self.assertEqual(_mode(want.parent), 0o700)
        self.assertNotEqual(self.flashrank.calls[0].get("cache_dir"), "/tmp")

    def test_an_existing_0700_dir_with_a_copied_model_is_used_as_it_is(self):
        want = self.base / "flashrank"
        want.mkdir(mode=0o700)
        (want / "ms-marco-TinyBERT-L-2-v2").mkdir()
        got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        self.assertIsNotNone(got, rerank._ranker_load_error)
        self.assertEqual(self.flashrank.calls[0].get("cache_dir"), str(want))
        self.assertTrue((want / "ms-marco-TinyBERT-L-2-v2").is_dir())

    def test_an_existing_dir_with_group_or_other_bits_is_refused_and_left_alone(self):
        for mode in (0o777, 0o755, 0o750, 0o701):
            with self.subTest(mode=f"{mode:04o}"):
                self._reset()
                self.flashrank.calls.clear()
                want = self.base / f"open-{mode:o}"
                want.mkdir()
                os.chmod(want, mode)
                with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
                    got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
                self.assertIsNone(got)
                self.assertEqual(self.flashrank.calls, [], "the ranker was loaded from a dir others can reach")
                self.assertEqual(_mode(want), mode, "the dir's mode was changed behind the operator's back")
                self.assertIn(f"{mode:04o}", "\n".join(logs.output))
                # a cached failure: the next call does not try again
                self.assertIsNone(self._load({"PALACE_RERANK_CACHE_DIR": str(want)}))
                self.assertEqual(self.flashrank.calls, [])

    def test_a_dir_owned_by_another_user_is_refused(self):
        want = self.base / "flashrank"
        want.mkdir(mode=0o700)
        with patch("os.geteuid", return_value=os.geteuid() + 1), \
                self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [])
        self.assertIn("owned by uid", "\n".join(logs.output))

    def test_a_symlink_is_refused_even_to_a_0700_dir(self):
        real = self.base / "real"
        real.mkdir(mode=0o700)
        link = self.base / "link"
        link.symlink_to(real)
        with self.assertLogs("palace-daemon.rerank", level="WARNING"):
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(link)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [])

    def test_the_live_test_probe_looks_where_the_ranker_loads_from(self):
        sys.path.insert(0, os.path.join(_ROOT, "tests"))
        try:
            import _rerank_support
        finally:
            sys.path.remove(os.path.join(_ROOT, "tests"))
        want = self.base / "probe"
        with patch.dict(os.environ, {"PALACE_RERANK_CACHE_DIR": str(want)}):
            ok, why = _rerank_support.rerank_model_status(model="ms-marco-TinyBERT-L-2-v2")
        self.assertFalse(ok)
        self.assertIn(str(want), why)


if __name__ == "__main__":
    unittest.main()
