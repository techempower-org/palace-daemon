"""The live-rerank availability probe itself (daemon#273, #278).

The probe decides whether six live tests run or skip, so its own failure
modes are worth pinning: it must not report "cached" for a directory the
loader cannot actually load, and it must not report "not cached" for a
complete one.
"""
import os
import shutil
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path
from unittest import mock

import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._rerank_support import _required_files, rerank_model_status  # noqa: E402

_MODEL = "ms-marco-TinyBERT-L-2-v2"
_LISTWISE = "rank_zephyr_7b_v1_full"


def _stub_flashrank():
    """A stand-in ``flashrank`` carrying only what the probe reads (#280).

    The probe imports ``flashrank``, ``flashrank.Config`` (``model_file_map``,
    ``listwise_rankers``) and ``flashrank.Ranker`` (``default_cache_dir``).
    Values are copied from the pinned flashrank==0.2.10, so the synthetic
    tests run identically on a host without it — the hermetic contract the
    rest of the rerank tests keep. Drift from the real package is caught by
    ``TestAgainstRealFlashrank``, which uses the real thing or skips.
    """
    pkg = types.ModuleType("flashrank")
    pkg.__path__ = []
    config = types.ModuleType("flashrank.Config")
    config.default_cache_dir = "/tmp"
    config.listwise_rankers = {_LISTWISE}
    config.model_file_map = {
        _MODEL: "flashrank-TinyBERT-L-2-v2.onnx",
        _LISTWISE: "rank_zephyr_7b_v1_full.Q4_K_M.gguf",
    }
    ranker = types.ModuleType("flashrank.Ranker")
    ranker.default_cache_dir = config.default_cache_dir
    pkg.Config = config
    return {"flashrank": pkg, "flashrank.Config": config, "flashrank.Ranker": ranker}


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
    def setUp(self):
        patcher = mock.patch.dict(sys.modules, _stub_flashrank())
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def test_a_listwise_ranker_needs_no_tokenizer_files(self):
        """#280: the listwise branch never calls ``_get_tokenizer``.

        Demanding the four tokenizer files would report a complete gguf
        model as an interrupted download — a false skip.
        """
        names = _required_files(_LISTWISE)
        self.assertEqual(names, ["rank_zephyr_7b_v1_full.Q4_K_M.gguf"])
        with tempfile.TemporaryDirectory() as tmp:
            _complete_model(Path(tmp), _LISTWISE)
            with mock.patch.dict(sys.modules, {"llama_cpp": types.ModuleType("llama_cpp")}):
                ok, why = rerank_model_status(cache_dir=tmp, model=_LISTWISE)
        self.assertTrue(ok, why)

    def test_a_listwise_ranker_without_its_weights_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / _LISTWISE).mkdir()
            (Path(tmp) / _LISTWISE / "tokenizer.json").write_text("{}")
            with mock.patch.dict(sys.modules, {"llama_cpp": types.ModuleType("llama_cpp")}):
                ok, why = rerank_model_status(cache_dir=tmp, model=_LISTWISE)
                self.assertFalse(ok)  # no manifest: the loader refuses it first (pd#412)
                _record(Path(tmp), _LISTWISE)  # recorded: the probe's own check names the missing weights
                ok, why = rerank_model_status(cache_dir=tmp, model=_LISTWISE)
        self.assertFalse(ok)
        self.assertIn("Q4_K_M.gguf", why)

    def test_a_listwise_ranker_without_llama_cpp_is_unavailable(self):
        """Its loader raises ImportError without llama_cpp: skip, don't fail."""
        with tempfile.TemporaryDirectory() as tmp:
            _complete_model(Path(tmp), _LISTWISE)
            with mock.patch.dict(sys.modules, {"llama_cpp": None}):
                ok, why = rerank_model_status(cache_dir=tmp, model=_LISTWISE)
        self.assertFalse(ok)
        self.assertIn("llama_cpp", why)

    def test_without_flashrank_the_probe_says_so(self):
        with mock.patch.dict(sys.modules, {"flashrank": None}):
            ok, why = rerank_model_status(cache_dir="/nonexistent", model=_MODEL)
        self.assertFalse(ok)
        self.assertIn("flashrank not installed", why)


class TestAgainstRealFlashrank(unittest.TestCase):
    """The two checks that need the real package; they skip without it."""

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

    def test_the_stub_matches_the_real_package(self):
        """Keeps ``_stub_flashrank`` honest about the values it copies."""
        try:
            from flashrank.Config import listwise_rankers, model_file_map
            from flashrank.Ranker import default_cache_dir
        except Exception:
            self.skipTest("flashrank not installed")
        stub = _stub_flashrank()
        self.assertEqual(stub["flashrank.Config"].listwise_rankers, set(listwise_rankers))
        for model, weights in stub["flashrank.Config"].model_file_map.items():
            self.assertEqual(model_file_map[model], weights)
        self.assertEqual(stub["flashrank.Ranker"].default_cache_dir, default_cache_dir)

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
