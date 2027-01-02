"""CodeRabbit's round on pd#464 (Flow a930b6e9): an unreadable hold must not eat a queued save, /silent-save checks the
hold again before the durable enqueue, and bench-lock.sh status counts broken symlinks and says what it checked.

Review 6517164726; inline 5062884878 (the drain drops an entry an unreadable hold refused), 5062884881 (broken
symlinks), and the architecture findings (the enqueue gap, the status label).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import bench_lock
import main
from search_models import SilentSaveBody
from tests.test_holds_bind_every_writer import _AsyncCM, _LockDir

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "bench-lock.sh")


def _unreadable(lockdir: Path, name: str = "x-why") -> None:
    (lockdir / f"{name}.hold").mkdir()  # a directory named like a hold: open() fails


class ThePayloadSaysWhyItRefused(_LockDir):
    def test_an_unreadable_hold_is_exposed_in_the_payload(self):
        _unreadable(self.dir)
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")])
        self.assertTrue(got.payload().get("unreadable"))

    def test_a_named_wing_hold_is_not_marked_unreadable(self):
        self.hold()
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("money")])
        self.assertFalse(got.payload().get("unreadable"))

    def test_an_all_wings_hold_keeps_the_save_queued_and_is_not_called_unreadable(self):
        self.hold("morpheus-palace-all-hold", "why\nwings: *\n")
        payload = bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")]).payload()
        self.assertIs(payload.get("keep_queued"), True)
        self.assertNotIn("unreadable", payload)

    def test_an_unreadable_hold_keeps_the_save_queued_and_says_unreadable(self):
        _unreadable(self.dir)
        payload = bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")]).payload()
        self.assertIs(payload.get("keep_queued"), True)
        self.assertIs(payload.get("unreadable"), True)


class TheDrainKeepsWhatAnUnreadableHoldRefused(_LockDir):
    def setUp(self):
        super().setUp()
        self.pending = Path(self.tmp.name) / "pending_writes.jsonl"
        self.tool = mock.Mock(return_value={"success": True, "entry_id": "d1"})
        for p in (
            mock.patch("mempalace.mcp_server.tool_diary_write", self.tool),
            mock.patch.object(main, "_pending_writes_path", return_value=str(self.pending)),
        ):
            p.start()
            self.addCleanup(p.stop)

    def entry(self, wing, text):
        return json.dumps({"payload": {"wing": wing, "entry": text, "agent_name": "c"}})

    def test_an_entry_an_unreadable_hold_refused_goes_back_to_the_pending_file(self):
        _unreadable(self.dir)
        line = self.entry("palace_nemotron", "queued text")
        self.pending.write_text(line + "\n", encoding="utf-8")
        n = asyncio.run(main._drain_pending_writes())
        self.assertEqual(n, 0)
        self.tool.assert_not_called()
        self.assertEqual(self.pending.read_text(encoding="utf-8").splitlines(), [line], "the entry was lost")
        names = sorted(q.name for q in Path(self.tmp.name).iterdir() if q.name not in (".bench-active.lock", self.pending.name))
        self.assertEqual(names, [], "a requeued entry is not also quarantined or left as .processing")

    def test_the_next_drain_files_it_once_the_hold_is_readable(self):
        _unreadable(self.dir)
        self.pending.write_text(self.entry("palace_nemotron", "queued text") + "\n", encoding="utf-8")
        asyncio.run(main._drain_pending_writes())
        (self.dir / "x-why.hold").rmdir()
        n = asyncio.run(main._drain_pending_writes())
        self.assertEqual(n, 1)
        self.tool.assert_called_once()

    def test_a_named_wing_hold_still_drops_its_entry(self):
        # unchanged: the transcript is the source to re-mine once the hold is lifted (ruling (a) on da26f153); a
        # queue copy is one more copy of text the hold keeps out. Only the unreadable refusal is requeued.
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        self.pending.write_text(self.entry("money", "held text") + "\n", encoding="utf-8")
        self.assertEqual(asyncio.run(main._drain_pending_writes()), 0)
        self.assertFalse(self.pending.exists())

    def test_an_all_wings_hold_keeps_the_entry_queued_until_it_is_lifted(self):
        # the caller was told "queued", and nothing named its wing; only a hold that names the wing drops the save
        self.hold("morpheus-palace-all-hold", "why\nwings: *\n")
        line = self.entry("palace_nemotron", "queued text")
        self.pending.write_text(line + "\n", encoding="utf-8")
        self.assertEqual(asyncio.run(main._drain_pending_writes()), 0)
        self.tool.assert_not_called()
        self.assertTrue(self.pending.exists(), "the entry was lost")
        self.assertEqual(self.pending.read_text(encoding="utf-8").splitlines(), [line])
        names = sorted(q.name for q in Path(self.tmp.name).iterdir() if q.name not in (".bench-active.lock", self.pending.name))
        self.assertEqual(names, [], "a requeued entry is not also quarantined or left as .processing")
        (self.dir / "morpheus-palace-all-hold.hold").unlink()
        self.assertEqual(asyncio.run(main._drain_pending_writes()), 1)
        self.tool.assert_called_once()
        self.assertFalse(self.pending.exists())

    def test_a_requeue_keeps_an_entry_that_arrived_during_the_drain(self):
        _unreadable(self.dir)
        first = self.entry("palace_nemotron", "first")
        late = self.entry("palace_nemotron", "late")
        self.pending.write_text(first + "\n", encoding="utf-8")
        real = main._do_silent_save_write

        async def arrive_then_refuse(payload):
            with open(self.pending, "a", encoding="utf-8") as f:  # a /silent-save appending mid-drain
                f.write(late + "\n")
            return await real(payload)

        with mock.patch.object(main, "_do_silent_save_write", arrive_then_refuse):
            asyncio.run(main._drain_pending_writes())
        self.assertEqual(sorted(self.pending.read_text(encoding="utf-8").splitlines()), sorted([first, late]))


class SilentSaveChecksAgainBeforeTheQueue(_LockDir):
    def setUp(self):
        super().setUp()
        self.queue = mock.AsyncMock()
        self.body = SilentSaveBody(session_id="s-1", wing="money", entry="AUTO-SAVE:s-1|c", agent_name="c")
        orig = dict(main._repair_state)
        main._repair_state.update(in_progress=True, mode="rebuild")
        self.addCleanup(lambda: (main._repair_state.clear(), main._repair_state.update(orig)))

    def run_save(self, on_enter):
        with (
            mock.patch.object(main, "_write_sem", _AsyncCM(on_enter=on_enter)),
            mock.patch.object(main, "_enqueue_pending_write", self.queue),
        ):
            return asyncio.run(main.silent_save(self.body, x_api_key="k"))

    def test_a_hold_written_while_the_save_waits_for_its_slot_is_not_queued(self):
        out = self.run_save(self.hold)
        self.queue.assert_not_called()
        self.assertTrue(out["held"])
        self.assertFalse(out["queued"])
        self.assertEqual(out["error_code"], "wing_held")

    def test_an_unreadable_hold_written_in_that_gap_is_not_queued_either(self):
        out = self.run_save(lambda: _unreadable(self.dir))
        self.queue.assert_not_called()
        self.assertTrue(out["held"])

    def test_the_check_in_the_slot_gates_the_wing_as_finally_stored(self):
        """As the check before the slot does (M1 on #464): the wing checked again in the slot is the wing the save
        is stored under, after the last normalization, not the wing as the caller spelled it."""
        for raw in ("Wing Wing Money", "wing-wing-money"):
            self.queue.reset_mock()
            self.body = SilentSaveBody(session_id="s-1", wing=raw, entry="AUTO-SAVE:s-1|c", agent_name="c")
            for held in self.dir.glob("*.hold"):
                held.unlink()
            with self.subTest(raw=raw):
                out = self.run_save(self.hold)
                self.queue.assert_not_called()
                self.assertTrue(out.get("held"), out)
                self.assertEqual(out["error_code"], "wing_held")

    def test_with_no_hold_the_save_is_still_queued_during_a_rebuild(self):
        out = self.run_save(None)
        self.queue.assert_awaited_once()
        self.assertTrue(out["queued"])


class BenchLockStatusCountsEveryEntryAndSaysWhatItChecked(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def status(self):
        env = dict(os.environ, PALACE_BENCH_LOCK_PATH=self.dir, PALACE_BENCH_MANAGE_EXTRACTOR="0")
        return subprocess.run(["bash", SCRIPT, "status"], env=env, capture_output=True, text=True, timeout=30)

    def test_a_broken_symlink_hold_is_counted_and_listed(self):
        os.symlink(os.path.join(self.dir, "missing-target"), os.path.join(self.dir, "lane-ghost.hold"))
        out = self.status()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("1 live", out.stdout, "status says 0 holds while the daemon refuses every wing write")
        line = next(ln for ln in out.stdout.splitlines() if "lane-ghost" in ln)
        self.assertIn("unreadable", line)

    def test_a_hold_line_is_labelled_a_local_check_as_the_shell_user(self):
        Path(self.dir, "lane-a.hold").write_text("why\nwings: money\n", encoding="utf-8")
        out = self.status()
        self.assertEqual(out.returncode, 0, out.stderr)
        text = out.stdout
        self.assertIn("local file check", text)
        self.assertIn("service user", text)
        self.assertIn("65536", text)


class NoHoldReadsNoDrawer(_LockDir):
    """_write_hold's contract: nothing is read beyond the hold files unless a hold names a wing, so with no hold an
    update or a rating never looks up its drawer's wing in the live collection."""

    def test_with_no_hold_the_drawer_is_not_looked_up(self):
        lookup = mock.Mock(return_value="money")
        with mock.patch.object(main, "_drawer_wing_of", lookup):
            for tool in ("mempalace_update_drawer", "mempalace_rate_memory"):
                with self.subTest(tool=tool):
                    self.assertIsNone(asyncio.run(main._write_hold(tool, {"drawer_id": "d-1"})))
        lookup.assert_not_called()

    def test_with_a_hold_the_drawer_is_looked_up(self):
        (self.dir / "x-why.hold").write_text("why\nwings: money\n", encoding="utf-8")
        lookup = mock.Mock(return_value="money")
        with mock.patch.object(main, "_drawer_wing_of", lookup):
            got = asyncio.run(main._write_hold("mempalace_rate_memory", {"drawer_id": "d-1"}))
        lookup.assert_called_once_with("d-1")
        self.assertIsNotNone(got)


if __name__ == "__main__":
    unittest.main()
