"""Flow 87320cb0: quarantine files were named to the second (.failed-%Y%m%d%H%M%S), so a second quarantine in
the same second overwrote the first file and its lines were lost. Every quarantine now gets a name no earlier
file holds; the first in a second keeps the old name, so readers that glob or sort ``.failed-*`` see no change."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402

_FROZEN = datetime(2026, 12, 24, 3, 0, 0)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return _FROZEN


def _quarantined(directory: str) -> dict:
    """{file name: lines} for every quarantine file in ``directory``."""
    out = {}
    for name in sorted(os.listdir(directory)):
        if ".failed-" in name and ".tmp-" not in name:
            with open(os.path.join(directory, name), encoding="utf-8") as f:
                out[name] = [ln.rstrip("\n") for ln in f]
    return out


class TestQuarantineNames(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self.proc = self.queue + ".processing"
        patcher = patch.object(main, "datetime", _FrozenDatetime)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_two_quarantines_in_one_second_keep_both_files(self):
        main._drain_write_pass_lines(self.queue, self.proc, ["bad one"], [])
        main._drain_write_pass_lines(self.queue, self.proc, ["bad two"], [])
        files = _quarantined(self.tmp.name)
        self.assertEqual(sorted(ln for lines in files.values() for ln in lines), ["bad one", "bad two"])
        self.assertEqual(len(files), 2)

    def test_the_first_quarantine_in_a_second_keeps_the_old_name(self):
        main._drain_write_pass_lines(self.queue, self.proc, ["bad one"], [])
        self.assertEqual(list(_quarantined(self.tmp.name)), ["pending-mines.jsonl.processing.failed-20261224030000"])

    def test_later_ones_in_that_second_sort_after_it(self):
        for i in range(12):
            main._drain_write_pass_lines(self.queue, self.proc, [f"bad {i}"], [])
        files = _quarantined(self.tmp.name)
        self.assertEqual(len(files), 12)
        # sorted by name is the order they were written, past -9 too
        self.assertEqual([lines[0] for lines in files.values()], [f"bad {i}" for i in range(12)])


class TestQuarantinePathPicksAFreeName(unittest.TestCase):
    """xreview r1 on #444: what counts as taken, and what does not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = os.path.join(self.tmp.name, "q.jsonl.processing")
        self.base = self.proc + ".failed-20261224030000"
        patcher = patch.object(main, "datetime", _FrozenDatetime)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_taken_suffix_is_skipped(self):
        for name in (self.base, self.base + "-001"):
            open(name, "w").close()
        self.assertEqual(main._quarantine_path(self.proc), self.base + "-002")

    def test_a_dangling_symlink_counts_as_taken(self):
        os.symlink(os.path.join(self.tmp.name, "gone"), self.base)
        self.assertEqual(main._quarantine_path(self.proc), self.base + "-001")

    def test_a_stray_temp_file_does_not(self):
        open(self.base + ".tmp-12345", "w").close()
        self.assertEqual(main._quarantine_path(self.proc), self.base)

    def test_past_999_the_name_is_still_new(self):
        open(self.base, "w").close()
        for n in range(1, 1000):
            open(f"{self.base}-{n:03d}", "w").close()
        self.assertEqual(main._quarantine_path(self.proc), self.base + "-1000")

class TestPendingWritesQuarantine(unittest.IsolatedAsyncioTestCase):
    async def test_a_quarantine_in_the_same_second_as_an_earlier_one_keeps_both(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "pending-writes.jsonl")
        earlier = path + ".processing.failed-20261224030000"
        with open(earlier, "w", encoding="utf-8") as f:
            f.write("an earlier failure\n")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"payload": {"content": "x"}}) + "\n")
        failing = AsyncMock(return_value={"success": False, "error": "nope"})
        with patch.object(main, "datetime", _FrozenDatetime), \
                patch.object(main, "_pending_writes_path", return_value=path), \
                patch.object(main, "_do_silent_save_write", failing):
            self.assertEqual(await main._drain_pending_writes(), 0)
        files = _quarantined(tmp.name)
        self.assertEqual(files.pop(os.path.basename(earlier)), ["an earlier failure"])
        self.assertEqual(files, {os.path.basename(earlier) + "-001": [json.dumps({"payload": {"content": "x"}})]})


if __name__ == "__main__":
    unittest.main()
