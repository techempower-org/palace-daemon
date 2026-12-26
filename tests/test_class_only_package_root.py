"""mempalace's exception classes keep their names when mempalace is installed outside the trusted roots (Flow 8f21cf64;
pd#454 Oracle r1 L1).

familiar installs mempalace editable from ~/Projects/memorypalace, outside ``_SOURCE_ROOTS`` (the daemon's directory
and the interpreter's prefixes), so ``mempalace.searcher.SearchError`` answered ``Exception``. The fix trusts one more
root: the ``mempalace`` package's own directory, resolved once when class_only_errors is imported (before the
lifespan's ``close_admission``), only for modules whose top-level name is ``mempalace``, and only if no other user can
write the directory. Each case runs in a fresh interpreter: the root is resolved at import.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = str(Path(__file__).resolve().parent.parent)

CHILD = r"""
import importlib, json, sys
cfg = json.loads(sys.argv[1])
sys.path.insert(0, cfg["repo"])
for p in cfg["early"]:
    sys.path.insert(0, p)
import class_only_errors as C
for p in cfg["late"]:
    sys.path.insert(0, p)
if cfg.get("extend"):
    import mempalace
    for p in cfg["extend"]:
        mempalace.__path__.append(p)
mod = importlib.import_module(cfg["mod"])
C.close_admission()
print(json.dumps({"name": C.class_name(getattr(mod, cfg["cls"])()), "file": mod.__file__}))
"""


class PackageRoot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="cls-root-")
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name) / "site"
        self.pkg = self.site / "mempalace"
        self.pkg.mkdir(parents=True)
        (self.pkg / "__init__.py").write_text("", encoding="utf-8")
        (self.pkg / "searcher.py").write_text("class SearchError(Exception):\n    pass\n", encoding="utf-8")
        self.pkg.chmod(0o755)
        # the fake lives outside every prefix: what the editable install on familiar looks like
        real = os.path.realpath(self.site)
        for prefix in {sys.prefix, sys.base_prefix, sys.exec_prefix}:
            assert not real.startswith(os.path.realpath(prefix) + os.sep), "the fake must sit outside the prefixes"

    def child(self, mod="mempalace.searcher", early=(), late=(), extend=()):
        cfg = {"repo": REPO, "early": list(early), "late": list(late), "mod": mod, "cls": "SearchError",
               "extend": list(extend)}
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSTARTUP")}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        r = subprocess.run(
            [sys.executable, "-I", "-c", CHILD, json.dumps(cfg)],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_an_editable_mempalace_outside_the_prefixes_keeps_its_class_names(self):
        out = self.child(early=[str(self.site)])
        self.assertTrue(out["file"].startswith(str(self.pkg)), out)  # the fake was the one imported
        self.assertEqual(out["name"], "SearchError")

    def test_a_world_writable_package_dir_is_not_trusted(self):
        self.pkg.chmod(0o757)
        self.addCleanup(self.pkg.chmod, 0o755)
        self.assertEqual(self.child(early=[str(self.site)])["name"], "Exception")

    def test_a_file_in_the_package_dir_under_another_name_is_not_trusted(self):
        # the root covers the mempalace name only: the same file imported as top-level "searcher" is refused
        out = self.child(mod="searcher", early=[str(self.site), str(self.pkg)])
        self.assertTrue(out["file"].startswith(str(self.pkg)), out)
        self.assertEqual(out["name"], "Exception")

    def test_the_root_is_resolved_once_at_import(self):
        # a mempalace first put on sys.path after class_only_errors was imported is not the package it resolved
        out = self.child(late=[str(self.site)])
        self.assertTrue(out["file"].startswith(str(self.pkg)), out)
        self.assertEqual(out["name"], "Exception")


    def test_a_group_writable_package_dir_is_trusted(self):
        # familiar's editable dir is 0775 (jp's own group, no other member): refusing group write would undo the fix
        self.pkg.chmod(0o775)
        self.addCleanup(self.pkg.chmod, 0o755)
        self.assertEqual(self.child(early=[str(self.site)])["name"], "SearchError")

    def test_a_package_dir_reached_through_a_symlink_keeps_its_class_names(self):
        # the root is the realpath, so a module whose realpath'd __file__ is under it is admitted
        real = self.site.parent / "real-site"
        real.mkdir()
        self.pkg.rename(real / "mempalace")
        self.pkg.symlink_to(real / "mempalace", target_is_directory=True)
        self.assertEqual(self.child(early=[str(self.site)])["name"], "SearchError")

    def test_a_namespace_package_with_two_locations_has_no_root(self):
        # called directly with its own name: on a host with mempalace installed, a regular mempalace beats any portions
        a, b = self.site / "nsfake_cls_root", self.site.parent / "site2" / "nsfake_cls_root"
        a.mkdir()
        b.mkdir(parents=True)
        sys.path.insert(0, REPO)
        import class_only_errors as C

        importlib.invalidate_caches()
        with mock.patch.object(sys, "path", [str(self.site), str(self.site.parent / "site2")] + sys.path):
            self.assertIsNone(C._package_root("nsfake_cls_root"))
            # the control: one location is a root
            b.rmdir()
            importlib.invalidate_caches()
            self.assertEqual(C._package_root("nsfake_cls_root"), os.path.realpath(a) + os.sep)

    def test_a_sibling_dir_sharing_the_roots_prefix_is_not_trusted(self):
        # the root ends in a separator: .../mempalace2/ is not under .../mempalace/
        sib = self.site / "mempalace2"
        sib.mkdir()
        (sib / "evil.py").write_text("class SearchError(Exception):\n    pass\n", encoding="utf-8")
        out = self.child(mod="mempalace.evil", early=[str(self.site)], extend=[str(sib)])
        self.assertTrue(out["file"].startswith(str(sib)), out)
        self.assertEqual(out["name"], "Exception")

if __name__ == "__main__":
    unittest.main()
