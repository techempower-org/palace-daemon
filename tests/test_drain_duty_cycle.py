"""The drain rests after a long mine, so back-to-back pieces cannot starve other readers.

2026-12-24 00:26 the palace-mine-lag check's drawer lookup (1.0 s between pieces) ran
past its 20 s statement timeout while the drain mined big transcripts in pieces back to
back (about 30 pieces an hour after a restart, against 10-13 the day before). The mine
children already run at idle I/O priority, but the blocks are read by postgres, which
that priority does not govern. So the drain now rests after a mine of at least
_DRAIN_COOLDOWN_MIN_MINE_S seconds, for ratio x the mine's own time (at most
_DRAIN_COOLDOWN_MAX_S), before it spawns the next one: at the default ratio of 1 the
drain is busy at most half the time. The rest is taken without the mine semaphore, so
a live /mine never waits on it. Fixtures are fake files and a fake miner.
"""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main


class TestCooldownSeconds(unittest.TestCase):
    def test_a_long_mine_earns_a_rest_as_long_as_itself(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_cooldown_s(30.0), 30.0)

    def test_a_short_mine_earns_no_rest(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_cooldown_s(main._DRAIN_COOLDOWN_MIN_MINE_S - 0.1), 0.0)
            self.assertEqual(main._drain_cooldown_s(0.0), 0.0)

    def test_the_rest_is_capped(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_cooldown_s(3600.0), main._DRAIN_COOLDOWN_MAX_S)

    def test_the_ratio_scales_the_rest_and_zero_turns_it_off(self):
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0.5"}):
            self.assertEqual(main._drain_cooldown_s(40.0), 20.0)
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0"}):
            self.assertEqual(main._drain_cooldown_s(40.0), 0.0)

    def test_bad_ratios_fall_back_to_the_default(self):
        for raw in ("-1", "lots", "", "inf", "nan", "5"):
            with self.subTest(raw=raw), patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": raw}):
                self.assertEqual(main._drain_cooldown_s(30.0), 30.0)

    def test_a_negative_or_nonfinite_mine_time_earns_no_rest(self):
        with patch.dict(os.environ, {}, clear=True):
            for t in (-5.0, float("nan"), float("inf")):
                with self.subTest(t=t):
                    self.assertEqual(main._drain_cooldown_s(t), 0.0)


class TestDrainRests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self.srcs = []
        for i in range(2):
            p = os.path.join(self.tmp.name, f"s{i}.jsonl")
            with open(p, "wb") as f:
                f.write(b'{"type":"user"}\n' * 10)
            self.srcs.append(p)
        self.events = []  # ("spawn", src) and ("sleep", seconds, sem_locked), in order
        self.clock = [1000.0]
        self.mine_seconds = 30.0
        self._patches = [
            patch.dict(os.environ, {}, clear=False),
            patch.object(main, "_pending_mines_path", return_value=self.queue),
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_mineable_path_problem", return_value=None),
            patch.object(main, "_LOCK_REQUEUE_DELAY_S", 0),
            patch.object(main, "_drain_cooldown_until", 0.0),
            patch.object(main, "_drain_now", side_effect=lambda: self.clock[0]),
        ]
        os.environ.pop("MEMPALACE_DRAIN_COOLDOWN_RATIO", None)
        for p in self._patches:
            p.start()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    async def _spawn(self, *args, **kwargs):
        self.events.append(("spawn", args[list(args).index("mine") + 1]))
        phase = (kwargs.get("env") or {}).get(main._MINE_PHASE_ENV)
        if phase:
            with open(phase, "w") as f:
                json.dump({"phase": "done", "since": time.time(), "drawers_filed": 1}, f)
        proc = MagicMock()

        async def communicate(*a, **k):
            self.clock[0] += self.mine_seconds  # the mine takes this long
            return (b"", b"")

        proc.communicate = communicate
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        proc.pid = 4242
        return proc

    async def _rest(self, seconds):
        self.events.append(("sleep", seconds, main._mine_sem.locked()))
        self.clock[0] += seconds

    async def _drain(self, srcs=None):
        for s in (self.srcs if srcs is None else srcs):
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=self._rest):
            await main._drain_pending_mines()

    def _spawned(self):
        return [e[1] for e in self.events if e[0] == "spawn"]

    async def test_the_drain_rests_between_two_long_mines(self):
        await self._drain()
        self.assertEqual(sorted(self._spawned()), sorted(self.srcs))
        kinds = [e[0] for e in self.events]
        self.assertEqual(kinds, ["spawn", "sleep", "spawn"], self.events)
        self.assertAlmostEqual(self.events[1][1], 30.0)

    async def test_the_rest_is_taken_without_the_mine_semaphore(self):
        await self._drain()
        rests = [e for e in self.events if e[0] == "sleep"]
        self.assertTrue(rests, self.events)
        self.assertFalse(any(locked for _, _, locked in rests), "the drain rested while holding _mine_sem")

    async def test_short_mines_run_back_to_back(self):
        self.mine_seconds = 1.0
        await self._drain()
        self.assertEqual([e[0] for e in self.events], ["spawn", "spawn"], self.events)

    async def test_the_rest_owed_carries_into_the_next_pass(self):
        await self._drain(self.srcs[:1])  # one long mine, nothing after it in this pass: no trailing rest
        self.assertEqual([e[0] for e in self.events], ["spawn"], self.events)
        self.clock[0] += 5.0  # a new pass 5 s later still owes 25 s
        await self._drain(self.srcs[1:])
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep", "spawn"], self.events)
        self.assertAlmostEqual(self.events[1][1], 25.0)

    async def test_ratio_zero_restores_back_to_back_pieces(self):
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0"}):
            await self._drain()
        self.assertEqual([e[0] for e in self.events], ["spawn", "spawn"], self.events)


if __name__ == "__main__":
    unittest.main()
