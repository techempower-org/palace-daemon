"""The live-rerank availability probe itself (daemon#273, #278).

The probe decides whether six live tests run or skip, so its own failure
modes are worth pinning: it must not report "cached" for a directory the
loader cannot actually load, and it must not report "not cached" for a
complete one.
"""
import os
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._rerank_support import _required_files, rerank_model_status  # noqa: E402

_MODEL = "ms-marco-TinyBERT-L-2-v2"


def _record(root: Path, model: str = _MODEL) -> None:
    """The manifest the daemon writes after its own download: the loader refuses a model without one."""
    import rerank

    rerank._write_manifest(root, model)


def _complete_model(root: Path, model: str = _MODEL) -> Path:
    d = root / model
    d.mkdir(parents=True)
    for name in _required_files(model):
        (d / name).write_text("{}")
    if os.path.isdir(root) and not os.path.islink(root):
        _record(root, model)
    return d


class TestRerankModelStatus(unittest.TestCase):
    def test_a_complete_model_in_a_cache_the_loader_refuses_is_unavailable(self):
        # The loader refuses a cache with group or other bits, or a symlink: the live tests must skip there,
        # not run and fail on a load that is refused.
        with tempfile.TemporaryDirectory() as tmp:
            opened = Path(tmp) / "open"
            opened.mkdir()
            _complete_model(opened)
            os.chmod(opened, 0o755)
            link = Path(tmp) / "link"
            private = Path(tmp) / "private"
            private.mkdir(mode=0o700)
            _complete_model(private)
            link.symlink_to(private)
            for cache in (opened, link):
                with self.subTest(cache=cache.name):
                    ok, why = rerank_model_status(cache_dir=str(cache), model=_MODEL)
                    self.assertFalse(ok)
                    self.assertIn("refuse", why)
            # the control: the same complete model in a 0700 cache is available
            self.assertTrue(rerank_model_status(cache_dir=str(private), model=_MODEL)[0])

    def test_a_check_that_raises_oserror_makes_the_model_unavailable(self):
        # Review round 1: only CacheDirError was caught, so an unreadable cache (or one gone since lexists) failed
        # the live tests' setup instead of skipping them.
        with tempfile.TemporaryDirectory() as tmp:
            _complete_model(Path(tmp))
            for error in (PermissionError(13, "Permission denied"), FileNotFoundError(2, "No such file")):
                with self.subTest(error=type(error).__name__), \
                        unittest.mock.patch("rerank.check_cache_dir", side_effect=error):
                    ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
                self.assertFalse(ok)
                self.assertIn(f"cannot check the rerank cache {tmp} ({type(error).__name__})", why)

    def test_the_probe_never_creates_the_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "not" / "there"
            with unittest.mock.patch.dict(os.environ, {"PALACE_RERANK_CACHE_DIR": str(missing)}):
                ok, _why = rerank_model_status(model=_MODEL)
            self.assertFalse(ok)
            self.assertFalse(missing.parent.exists())

    def test_a_complete_cache_is_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            _complete_model(Path(tmp))
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
        self.assertTrue(ok, why)

    def test_an_absent_model_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
        self.assertFalse(ok)
        self.assertIn("not cached", why)

    def test_a_partial_extract_is_unavailable(self):
        """The #278 case: an interrupted unzip left some of the files.

        "Any file present" counted that as cached, so the live test loaded a
        model that could not load and failed instead of skipping — the #273
        flake again, one step narrower.
        """
        with tempfile.TemporaryDirectory() as tmp:
            d = _complete_model(Path(tmp))
            os.remove(d / "tokenizer.json")
            # as a killed download leaves it: no manifest matches, so the loader refuses it
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
            self.assertFalse(ok, "a model missing a file the loader opens is not usable")
            self.assertIn("changed since this daemon downloaded it", why)
            _record(Path(tmp))  # recorded without the file: the probe's own completeness check still says which
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
        self.assertFalse(ok, "a model missing a file the loader opens is not usable")
        self.assertIn("incomplete", why)
        self.assertIn("tokenizer.json", why, "say WHICH file is missing")

    def test_a_model_the_daemon_did_not_download_is_unavailable(self):
        # Review round 2 (pd#412): the loader refuses a copied model, so the live tests must skip there
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / _MODEL
            d.mkdir()
            for name in _required_files(_MODEL):
                (d / name).write_text("{}")
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
        self.assertFalse(ok)
        self.assertIn("not a model this daemon downloaded", why)

    def test_an_empty_directory_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / _MODEL).mkdir()
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
        self.assertFalse(ok)

    def test_optional_vocab_txt_is_not_required(self):
        """`vocab.txt` is loaded behind `if vocab_file.exists()`.

        Requiring it would refuse a complete model — the opposite error, and
        the one that would quietly stop the live tests ever running.
        """
        self.assertNotIn("vocab.txt", _required_files(_MODEL))
        with tempfile.TemporaryDirectory() as tmp:
            _complete_model(Path(tmp))  # no vocab.txt written
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
        self.assertTrue(ok, why)

    def test_the_required_set_matches_what_flashrank_opens(self):
        """Derived from the loader, not hand-maintained."""
        names = set(_required_files(_MODEL))
        self.assertIn("tokenizer.json", names)
        self.assertIn("config.json", names)
        try:
            from flashrank.Config import model_file_map
        except Exception:
            self.skipTest("flashrank not installed")
        self.assertIn(model_file_map[_MODEL], names, "the weights file must be required")

    def test_listwise_requires_only_the_weights(self):
        """daemon#280 item 1: a listwise ranker never opens the tokenizer json set.

        `Ranker.__init__` branches on `listwise_rankers`: those models load a
        GGUF through llama_cpp and skip `_get_tokenizer` entirely, so asking
        for the four loader json files reported a complete cache as incomplete.
        """
        try:
            from flashrank.Config import listwise_rankers, model_file_map
        except Exception:
            self.skipTest("flashrank not installed")
        listwise = "rank_zephyr_7b_v1_full"
        if listwise not in listwise_rankers:
            self.skipTest("flashrank no longer lists this model as listwise")
        weights = model_file_map[listwise]
        self.assertEqual(_required_files(listwise), [weights])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = root / listwise
            d.mkdir()
            _record(root, listwise)  # recorded without the weights: the probe still says which file is missing
            ok, why = rerank_model_status(cache_dir=tmp, model=listwise)
            self.assertFalse(ok)
            self.assertIn(weights, why)
            (d / weights).write_text("gguf")
            _record(root, listwise)  # the daemon's own download: weights only, no tokenizer json
            ok, why = rerank_model_status(cache_dir=tmp, model=listwise)
        self.assertTrue(ok, why)

    def test_the_real_cache_agrees_with_a_copy_of_itself(self):
        """A true positive against the model actually on this machine."""
        ok, _why = rerank_model_status()
        if not ok:
            self.skipTest("no real model cached here to copy")
        from rerank import cache_dir_path

        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(
                cache_dir_path() / _MODEL, Path(tmp) / _MODEL
            )
            # A bare copy is refused (pd#412 r2: not a model this daemon downloaded): that is the loader's rule,
            # so the probe says unavailable. Recorded as a download is, the copy's own files must pass.
            ok, why = rerank_model_status(cache_dir=tmp, model=_MODEL)
            self.assertFalse(ok)
            self.assertIn("not a model this daemon downloaded", why)
            _record(Path(tmp))
            self.assertEqual(rerank_model_status(cache_dir=tmp, model=_MODEL)[0], True)
