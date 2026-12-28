"""A real ``/mine`` preview prints nothing beyond what a real mine of the same directory prints, apart from the
documented additions (palace-daemon#418 WARN, Flow 370a9f55).

docs/MINE-PREVIEW-AUDIT.md section 1 was read from the miner's source. This test captures the side-by-side run it
lacked: for each file mode, one fixture directory with one file already filed by a real mine and one new file, then a
real preview (the command ``/mine`` builds, with a fresh private checkpoint store as the route gives it) and a real
mine of the same directory in the same throwaway HOME and palace. ``/mine`` returns stdout and stderr verbatim, so
every non-blank line of the preview's two streams must be a line the real mine printed (on either stream; counts may
differ) or one of the additions the audit documents (``_DOCUMENTED``), and a file it names must be one of the fixture's.
The positive control (``test_the_comparison_sees_an_extra_line``) proves the comparison flags a line it does not know.

Run with::

    python -m unittest tests.test_mine_preview_output -v
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402

_MP_BIN = os.path.join(os.path.dirname(sys.executable), "mempalace")
_MP_REQUIRED = bool(os.environ.get("CI"))  # in CI the fork's CLI is installed beside this python: never skipped there

# The lines a preview may print that a real mine does not (docs/MINE-PREVIEW-AUDIT.md section 1). ``name`` must be a
# file of the fixture directory.
_DOCUMENTED = (
    re.compile(r"DRY RUN -- nothing will be filed"),  # projects and convos banner
    re.compile(r"DRY RUN — no writes"),  # session banner
    re.compile(r"\[DRY RUN\] (?P<name>[^/\s]+) -> room:\S+ \(\d+ drawers\)"),  # projects, convos
    re.compile(r"\[DRY RUN\] (?P<name>[^/\s]+) -> \d+ memories \(.*\)"),  # convos in general extract mode
    re.compile(r"\[DRY RUN\] (?P<name>[^/\s]+) → drawer_\w+ \(\d+ exchanges\)"),  # session
    re.compile(r"Files skipped \(read error or too short\): \d+"),  # the projects preview's footer label
)


def _norm(line):
    return re.sub(r"\d+", "N", line.strip())


def _lines_beyond(preview_text, mine_text, names):
    """The non-blank lines of ``preview_text`` that are neither a line of ``mine_text`` (digits aside: the preview's
    counts are its own) nor a documented addition naming a file in ``names``."""
    known = {_norm(line) for line in mine_text.splitlines() if line.strip()}
    extra = []
    for line in preview_text.splitlines():
        s = line.strip()
        if not s or _norm(s) in known:
            continue
        hit = next((m for m in (p.fullmatch(s) for p in _DOCUMENTED) if m), None)
        if hit is not None and hit.groupdict().get("name", names[0]) in names:
            continue
        extra.append(s)
    return extra


_FILED = re.compile(r"Drawers filed: [1-9]|Wrote [1-9]\d* session manifest drawers")


def _convo(path, tag):
    rows = []
    for i in range(4):
        rows.append({"type": "user", "timestamp": f"2026-12-21T10:0{i}:00Z",
                     "message": {"role": "user", "content": f"{tag} question {i} built for the test"}})
        rows.append({"type": "assistant", "timestamp": f"2026-12-21T10:0{i}:30Z",
                     "message": {"role": "assistant", "content": [{"type": "text", "text": f"{tag} answer {i} " * 30}]}})
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(json.dumps(r) for r in rows) + "\n")


def _notes(path, tag):
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# {tag} notes built for the test\n\n" + f"a {tag} line of text\n" * 40)


class TestTheComparison(unittest.TestCase):
    def test_the_comparison_sees_an_extra_line(self):
        """The positive control: a line the mine never printed (here, file text) and a documented form naming a file
        outside the fixture are both reported; known lines, counts and documented additions are not."""
        mine = "  Files processed: 1\n  + [   2/2] fresh.md     +2\n"
        preview = ("  Files processed: 2\n    [DRY RUN] filed.md -> room:general (2 drawers)\n"
                   "  a fresh line of text\n    [DRY RUN] other.md -> room:general (2 drawers)\n\n")
        self.assertEqual(_lines_beyond(preview, mine, ["filed.md", "fresh.md"]),
                         ["a fresh line of text", "[DRY RUN] other.md -> room:general (2 drawers)"])

    def test_control_a_path_or_id_that_differs_only_in_its_digits_is_reported(self):
        """Only counts are the preview's own (CodeRabbit 5070684698): a path, file name or id whose digits differ is a
        line the mine did not print. The count forms here are the ones the real runs print."""
        mine = ("  Files processed: 1\n  + [   1/2] fresh.jsonl      +4\n    general              1 files\n"
                "Wrote 2 session manifest drawers; skipped 0.\nWarning: /private/customer1/token\n"
                "  Source:  /w/run-1/src\n  Id:  drawer_ab12\n")
        preview = ("  Files processed: 2\n  + [   2/2] fresh.jsonl      +12\n    general              2 files\n"
                   "Wrote 3 session manifest drawers; skipped 1.\nWarning: /private/customer2/token\n"
                   "  Source:  /w/run-2/src\n  Source:  /w/2024/src\n  Id:  drawer_ab13\n")
        self.assertEqual(_lines_beyond(preview, mine, ["filed.md", "fresh.jsonl"]),
                         ["Warning: /private/customer2/token", "Source:  /w/run-2/src", "Source:  /w/2024/src",
                          "Id:  drawer_ab13"])

    def test_the_files_text_is_reported_from_either_role_or_part_in_either_run(self):
        """CodeRabbit 5070684708: a user question, an assistant answer, a notes heading or a body line is reported
        whether the preview printed it, the real mine did, or both did (the subset comparison passes that last case)."""
        for text in ("filed question 0 built for the test", "fresh answer 2 fresh answer 2 ",
                     "# fresh notes built for the test", "a filed line of text"):
            for preview, mine in ((text, ""), ("", text), (text, text)):
                with self.subTest(text=text, in_preview=bool(preview), in_mine=bool(mine)):
                    self.assertTrue(_fixture_text(preview, mine), "the files' text went unreported")
        self.assertEqual(_fixture_text("  Files processed: 2\n    [DRY RUN] fresh.md -> room:general (2 drawers)",
                                       "  + [   2/2] fresh.md     +2\n  Source:  /w/src/filed.md"), [])


@unittest.skipUnless(os.access(_MP_BIN, os.X_OK) or _MP_REQUIRED, "needs the mempalace CLI beside this python")
class TestPreviewOutputAgainstARealMine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # the real mine embeds, and the embedding model lives under HOME: one copy for the class (from this user's
        # cache when it has one, else the first mine downloads it), linked into each throwaway HOME
        cls._models = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._models.cleanup)
        mine_cache = os.path.expanduser("~/.cache/chroma/onnx_models")
        if os.path.isdir(mine_cache):
            shutil.copytree(mine_cache, os.path.join(cls._models.name, "onnx_models"), symlinks=False)

    def _run(self, cmd, env, cwd, what):
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=cwd, timeout=900)
        self.assertEqual(r.returncode, 0, f"{what}: {r.stderr[-400:]}")
        return r.stdout + "\n" + r.stderr

    def _side_by_side(self, mode, make, ext):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as work:
            os.makedirs(os.path.join(home, ".cache"))
            os.symlink(self._models.name, os.path.join(home, ".cache", "chroma"))
            src = os.path.join(work, "src")
            os.makedirs(src)
            env = {"HOME": home, "PATH": "/usr/bin:/bin", "MEMPALACE_BACKEND": "chroma"}

            def cmd(dry):
                return main._mine_command(_MP_BIN, src, source=None, mode=mode, wing="w", extract=None, limit=None,
                                          no_tunnels=True, dry_run=dry)

            names = [f"filed{ext}", f"fresh{ext}"]
            make(os.path.join(src, names[0]), "filed")
            seed = self._run(cmd(False), env, work, f"{mode}: the seeding mine")
            self.assertRegex(seed, _FILED, f"{mode}: the seeding mine filed nothing, so no file was already filed")
            make(os.path.join(src, names[1]), "fresh")

            store = tempfile.mkdtemp(prefix="mine-preview-ckpt-")  # as the route does for a preview
            try:
                preview = self._run(cmd(True), {**env, "MEMPALACE_MINE_CHECKPOINT_DIR": store}, work,
                                    f"{mode}: the preview")
            finally:
                shutil.rmtree(store, ignore_errors=True)
            mine = self._run(cmd(False), env, work, f"{mode}: the real mine")
            self.assertIn("DRY RUN", preview, f"{mode}: the preview printed no dry-run banner")
            self.assertRegex(mine, _FILED, f"{mode}: the real mine filed nothing")
            for tag in ("filed", "fresh"):  # neither run prints the files' text
                self.assertNotIn(f"{tag} answer" if ext == ".jsonl" else f"a {tag} line", preview)
            self.assertEqual(_lines_beyond(preview, mine, names), [],
                             f"{mode}: the preview printed lines the real mine did not, beyond the documented additions")

    def test_a_preview_prints_nothing_beyond_a_real_mine_and_the_documented_additions(self):
        for mode, make, ext in (("projects", _notes, ".md"), ("convos", _convo, ".jsonl"),
                                ("session", _convo, ".jsonl")):
            with self.subTest(mode=mode):
                self._side_by_side(mode, make, ext)


if __name__ == "__main__":
    unittest.main()
