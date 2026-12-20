"""Mining waits for memory (main._mine_memory_floor_problem).

The palace host, 2026-12-20 09:45: a Stop-hook drain mine of a 133 MB transcript took 1.4 GB, its
postgres backend 1.3 GB more, with 549 MB free and 3.3 GB available; the harness began
killing other jobs. The next drain child started the moment that one ended (1.73 GB at
one minute). Below the floor the drain requeues instead of spawning; nothing is dropped.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main

GIB = 1024**3


class TestFloor(unittest.TestCase):
    def test_under_the_floor_names_the_numbers(self):
        with patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "4"}):
            with patch.object(main, "_mem_available_bytes", return_value=int(3.3 * GIB)):
                why = main._mine_memory_floor_problem()
        self.assertIn("3.3 GB available", why)
        self.assertIn("4 GB", why)

    def test_the_default_floor_is_4_gb(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PALACE_MINE_MIN_AVAIL_GB", None)
            with patch.object(main, "_mem_available_bytes", return_value=int(3.9 * GIB)):
                self.assertIsNotNone(main._mine_memory_floor_problem())
            with patch.object(main, "_mem_available_bytes", return_value=int(4.1 * GIB)):
                self.assertIsNone(main._mine_memory_floor_problem())

    def test_over_the_floor_is_fine(self):
        with patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "4"}):
            with patch.object(main, "_mem_available_bytes", return_value=12 * GIB):
                self.assertIsNone(main._mine_memory_floor_problem())

    def test_zero_turns_it_off(self):
        with patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "0"}):
            with patch.object(main, "_mem_available_bytes", return_value=1):
                self.assertIsNone(main._mine_memory_floor_problem())

    def test_a_setting_that_is_not_a_finite_non_negative_number_keeps_the_4_gb_floor(self):
        # NaN compared false against everything and silently turned the floor off; inf held every
        # mine forever; a negative turned it off. Only 0 turns it off; anything else invalid is 4.
        for raw in ("NaN", "nan", "inf", "-inf", "Infinity", "-1", "-0.5", "4GB", "", "  "):
            with self.subTest(raw=raw), patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": raw}):
                with patch.object(main, "_mem_available_bytes", return_value=int(3.9 * GIB)):
                    problem = main._mine_memory_floor_problem()
                    self.assertIsNotNone(problem)
                    self.assertIn("under the 4 GB mining memory floor", problem)
                with patch.object(main, "_mem_available_bytes", return_value=int(4.1 * GIB)):
                    self.assertIsNone(main._mine_memory_floor_problem())

    def test_a_bad_setting_is_named_in_a_warning(self):
        main._memory_floor_warned.clear()
        with patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "NaN"}):
            with patch.object(main, "_mem_available_bytes", return_value=12 * GIB):
                with self.assertLogs(main._log, level="WARNING") as logs:
                    main._mine_memory_floor_problem()
        self.assertTrue(any("PALACE_MINE_MIN_AVAIL_GB" in line for line in logs.output))

    def test_a_fractional_floor_is_kept(self):
        with patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "0.5"}):
            with patch.object(main, "_mem_available_bytes", return_value=int(0.4 * GIB)):
                self.assertIn("0.5 GB", main._mine_memory_floor_problem())
            with patch.object(main, "_mem_available_bytes", return_value=int(0.6 * GIB)):
                self.assertIsNone(main._mine_memory_floor_problem())

    def test_an_unreadable_meminfo_lets_the_mine_go_ahead(self):
        # the same rule as the disk floor: an instrument that cannot read does not stop mining
        with patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "4"}):
            with patch.object(main, "_mem_available_bytes", return_value=None):
                self.assertIsNone(main._mine_memory_floor_problem())

    def test_mem_available_reads_proc_meminfo_in_bytes(self):
        text = "MemTotal:       31688704 kB\nMemFree:          562176 kB\nMemAvailable:    3460096 kB\n"
        with tempfile.NamedTemporaryFile("w", suffix="meminfo", delete=False) as fh:
            fh.write(text)
        try:
            self.assertEqual(main._mem_available_bytes(fh.name), 3460096 * 1024)
            os.unlink(fh.name)
            self.assertIsNone(main._mem_available_bytes(fh.name))
        finally:
            if os.path.exists(fh.name):
                os.unlink(fh.name)


class TestDrainHoldsTheQueue(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self._patches = [
            patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "4", "PALACE_MINE_MIN_FREE_GB": "0"}),
            patch.object(main, "_pending_mines_path", return_value=self.queue),
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_mineable_path_problem", return_value=None),
            patch.object(main, "_LOCK_REQUEUE_DELAY_S", 0),
        ]
        for p in self._patches:
            p.start()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    def _queued_dirs(self):
        if not os.path.exists(self.queue):
            return []
        with open(self.queue) as f:
            return [json.loads(ln)["payload"]["dir"] for ln in f if ln.strip()]

    async def _spawn(self, *args, **kwargs):
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b"", b""))
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        proc.pid = 4242
        return proc

    async def test_low_memory_requeues_every_entry_and_spawns_nothing(self):
        for i in range(3):
            await main._enqueue_pending_mine({"dir": f"/t/{i}.jsonl", "wing": "w", "mode": "convos"})
        with patch.object(main, "_mem_available_bytes", return_value=int(3.3 * GIB)):
            with patch("asyncio.create_subprocess_exec", side_effect=self._spawn) as spawn:
                await main._drain_pending_mines()
        spawn.assert_not_called()
        self.assertEqual(sorted(self._queued_dirs()), [f"/t/{i}.jsonl" for i in range(3)])

    async def test_with_memory_the_same_queue_drains(self):
        for i in range(3):
            await main._enqueue_pending_mine({"dir": f"/t/{i}.jsonl", "wing": "w", "mode": "convos"})
        with patch.object(main, "_mem_available_bytes", return_value=20 * GIB):
            with patch("asyncio.create_subprocess_exec", side_effect=self._spawn) as spawn:
                await main._drain_pending_mines()
        self.assertEqual(spawn.call_count, 3)
        self.assertEqual(self._queued_dirs(), [])

    async def test_memory_that_drops_while_an_entry_waits_holds_it_at_the_spawn(self):
        # the first read (the per-entry check) sees room, the second (at the spawn, after the slot
        # is ours) does not: the entry goes back to the queue, nothing is spawned
        await main._enqueue_pending_mine({"dir": "/t/late.jsonl", "wing": "w", "mode": "convos"})
        free_slots = main._mine_sem._value
        seen = []  # (reading, slot held?) per read

        def read(*_a):
            held = main._mine_sem._value < free_slots
            seen.append(held)
            return 20 * GIB if not held else int(1.5 * GIB)

        with patch.object(main, "_mem_available_bytes", side_effect=read):
            with patch("asyncio.create_subprocess_exec", side_effect=self._spawn) as spawn:
                await main._drain_pending_mines()
        # exactly two reads: the per-entry check without the slot, then the spawn check with it
        self.assertEqual(seen, [False, True])
        spawn.assert_not_called()
        self.assertEqual(self._queued_dirs(), ["/t/late.jsonl"])


if __name__ == "__main__":
    unittest.main()
