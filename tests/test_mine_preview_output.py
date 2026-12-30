"""A real chroma ``/mine`` preview prints nothing beyond what a real mine of the same directory prints, apart from
the documented additions (palace-daemon#418 WARN, Flow 370a9f55).

docs/MINE-PREVIEW-AUDIT.md section 1 was read from the miner's source. This test captures the side-by-side run it
lacked: for each file mode, one fixture directory with one file already filed by a real mine and one new file, then a
real preview (the command ``/mine`` builds, with a fresh private checkpoint store as the route gives it) and a real
mine of the same directory in the same throwaway HOME and palace, each with the argv the route builds for a directory
with ``tunnels`` false (``--no-tunnels``) and with it omitted (no flag). ``/mine`` returns stdout and stderr verbatim, so
every non-blank line of the preview's two streams must be a line the real mine printed (counts may differ) or one of the
additions the audit documents (``_DOCUMENTED``), and a file it names must be one of the fixture's. Neither run may print
the files' own text. The positive controls (``TestTheComparison``) prove the comparison flags a line it does not know.
A whole line in onnxruntime's own warning format (its logger, not the miner's output: a CI runner prints a
device-discovery warning in each child) is dropped from both runs. onnxruntime has no environment setting for its log
severity, so it cannot be quieted in the children instead.

It runs only where ``/mine`` runs a preview at all: ``main._miner_confines_preview_checkpoints()`` (CodeRabbit on
7eede6f8). Locally it is skipped without it; in CI, where the fork is installed, its absence fails the class.

What it does not cover: the backend is chroma (the route copies the daemon's ``MEMPALACE_*`` settings into the child,
so a postgres daemon runs a postgres preview, not compared here); and a line is judged against the mine's stdout and
stderr together, so a line that moved from one stream to the other is not reported (the session banner does: stderr
in a mine, stdout in a preview; ``/mine`` returns both streams).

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
from pathlib import Path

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


# A count is a number standing alone: "Files: 2", "(4 drawers)", "+2", "[   2/2]", "skipped 0.". Digits inside a path, a
# file name or an id ("customer1", "/2024/", "run-2", "drawer_ab12") are not counts: they are compared as printed.
_COUNT = re.compile(r"(?<![\w./-])\d+(?:/\d+)?(?![\w/-]|\.\w)")


def _norm(line):
    return _COUNT.sub("N", line.strip())


# onnxruntime's warning line: optional color, its timestamp, "[W:onnxruntime:<logger>, <file>:<line> <function>]", the
# message, optional color reset. The whole line must have this form; the prefix quoted inside other text does not.
_ORT_WARNING = re.compile(r"(?:\x1b\[[0-9;]*m)?\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ \[W:onnxruntime:[^\]\n]*\] [^\n]*?(?:\x1b\[m)?")


def _output_lines(text):
    """The non-blank stripped lines of a run's output, onnxruntime's own warnings left out."""
    return [s for s in (line.strip() for line in text.splitlines()) if s and not _ORT_WARNING.fullmatch(s)]


def _lines_beyond(preview_text, mine_text, names):
    """The non-blank lines of ``preview_text`` that are neither a line of ``mine_text`` (counts aside: the preview's
    counts are its own) nor a documented addition naming a file in ``names``. onnxruntime's warnings are neither run's
    output (``_output_lines``)."""
    known = {_norm(line) for line in _output_lines(mine_text)}
    extra = []
    for s in _output_lines(preview_text):
        if _norm(s) in known:
            continue
        hit = next((m for m in (p.fullmatch(s) for p in _DOCUMENTED) if m), None)
        if hit is not None and hit.groupdict().get("name", names[0]) in names:
            continue
        extra.append(s)
    return extra


# The fixture files' own text: the user questions and assistant answers of ``_convo``, the heading and body of ``_notes``.
_FIXTURE_TEXT = re.compile(r"\b(?:filed|fresh) (?:question \d+ built for the test|answer \d+|notes built for the test)"
                           r"|\ba (?:filed|fresh) line of text")


def _fixture_text(preview_text, mine_text):
    """The fixture files' text that either run printed, as ``"<run>: <text>"``. Neither run prints any."""
    return [f"{run}: {m.group(0)}" for run, text in (("preview", preview_text), ("mine", mine_text))
            for m in _FIXTURE_TEXT.finditer(text)]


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

    def test_onnxruntime_warnings_are_not_output_and_nothing_else_hides_behind_them(self):
        """CI job 161700115353 at 7eede6f8: the runner's onnxruntime printed its own device-discovery warning, colored
        and timestamped, so the two runs' copies differ. A whole line in onnxruntime's warning format is dropped from
        both runs; a line that only quotes the prefix, an onnxruntime error, and any other extra line are still
        reported."""
        ort = ('\x1b[0;93m2026-12-28 11:38:55.767279712 [W:onnxruntime:Default, device_discovery.cc:133 GetPciBusId] '
               'Skipping pci_bus_id for PCI path at "/sys/devices/x"\x1b[m')
        mine = "  Files processed: 1\n" + ort.replace("11:38:55.767279712", "11:38:51.002000001") + "\n"
        preview = "  Files processed: 2\n" + ort + "\n"
        self.assertEqual(_lines_beyond(preview, mine, ["fresh.md"]), [])
        self.assertEqual(_lines_beyond(preview, "  Files processed: 1\n", ["fresh.md"]), [])
        others = ["a fresh line of text [W:onnxruntime:Default, x.cc:1 F] y",
                  "Mined 2026-12-28 11:38:55.767279712 [W:onnxruntime:Default, x.cc:1 F] y",
                  "\x1b[0;91m2026-12-28 11:38:55.767279712 [E:onnxruntime:Default, x.cc:1 F] failed\x1b[m",
                  "Warning: /private/customer2/token"]
        for line in others:
            with self.subTest(line=line):
                self.assertEqual(_lines_beyond(preview + line + "\n", mine, ["fresh.md"]), [line.strip()])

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


class TestTheCapabilityGate(unittest.TestCase):
    """CodeRabbit on 7eede6f8: /mine refuses a preview (409) on a mempalace without
    ``jsonl_checkpoint.checkpoint_dir``, so the side-by-side has nothing to compare there: skipped locally, a failure
    in CI."""

    def test_without_the_capability_the_side_by_side_is_skipped_locally_and_fails_in_ci(self):
        import unittest.mock as um

        with um.patch.object(main, "_miner_confines_preview_checkpoints", return_value=False):
            with um.patch(f"{__name__}._MP_REQUIRED", False), self.assertRaises(unittest.SkipTest):
                TestPreviewOutputAgainstARealMine.setUpClass()
            with um.patch(f"{__name__}._MP_REQUIRED", True):
                try:
                    TestPreviewOutputAgainstARealMine.setUpClass()
                except AssertionError:
                    pass
                except unittest.SkipTest:  # a SkipTest would escape assertRaises and pass this test as skipped
                    self.fail("in CI a mempalace without the capability must fail the class, not skip it")
                else:
                    self.fail("in CI a mempalace without the capability must fail the class")


@unittest.skipUnless(os.access(_MP_BIN, os.X_OK) or _MP_REQUIRED, "needs the mempalace CLI beside this python")
class TestPreviewOutputAgainstARealMine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # /mine refuses a preview (409) on a mempalace that cannot keep its checkpoints aside: there is no preview
        # output to compare (CodeRabbit on 7eede6f8). Skipped locally; in CI the fork has it, so its absence fails.
        if not main._miner_confines_preview_checkpoints():
            if _MP_REQUIRED:
                raise AssertionError("the installed mempalace has no jsonl_checkpoint.checkpoint_dir: /mine would 409")
            raise unittest.SkipTest("/mine refuses a preview on this mempalace (no jsonl_checkpoint.checkpoint_dir)")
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

    def _side_by_side(self, mode, make, ext, tunnels):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as work:
            os.makedirs(os.path.join(home, ".cache"))
            os.symlink(self._models.name, os.path.join(home, ".cache", "chroma"))
            src = os.path.join(work, "src")
            os.makedirs(src)
            env = {"HOME": home, "PATH": "/usr/bin:/bin", "MEMPALACE_BACKEND": "chroma"}

            no_tunnels = not main._tunnels_for_target(Path(src), tunnels)  # as /mine decides it
            self.assertEqual(no_tunnels, tunnels is False)

            def cmd(dry):
                return main._mine_command(_MP_BIN, src, source=None, mode=mode, wing="w", extract=None, limit=None,
                                          no_tunnels=no_tunnels, dry_run=dry)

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
            self.assertEqual(_fixture_text(preview, mine), [], f"{mode}: a run printed the files' text")
            self.assertEqual(_lines_beyond(preview, mine, names), [],
                             f"{mode}: the preview printed lines the real mine did not, beyond the documented additions")

    def test_a_preview_prints_nothing_beyond_a_real_mine_and_the_documented_additions(self):
        for tunnels in (False, None):  # a directory's two argv forms: --no-tunnels, and none (tunnels omitted)
            for mode, make, ext in (("projects", _notes, ".md"), ("convos", _convo, ".jsonl"),
                                    ("session", _convo, ".jsonl")):
                with self.subTest(mode=mode, tunnels=tunnels):
                    self._side_by_side(mode, make, ext, tunnels)


if __name__ == "__main__":
    unittest.main()
