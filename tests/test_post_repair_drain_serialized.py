"""Flow 8588c7cd's sibling cc518ac8 (palace-daemon#447 r1): the mine drain after a rebuild must not run beside a pass
the background drainer began before the rebuild. The drainer checks for a rebuild only between passes, so a pass
already under way runs on; /repair then called _drain_pending_mines() directly, and two passes shared .processing.
A /mine POST during the post-repair pass must not start a second one either."""

import asyncio
import contextlib
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import main


class _Req:
    async def body(self):
        return b'{"mode": "rebuild"}'

    async def json(self):
        return {"mode": "rebuild"}


class TestThePostRepairDrainIsSerialized(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.active = 0
        self.max_active = 0
        self.passes = 0
        self.first_pass_gate = asyncio.Event()
        self.queue = os.path.join(self.tmp, "pending.jsonl")

        async def _fake_pass():
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.passes += 1
            try:
                if self.passes == 1:
                    await self.first_pass_gate.wait()
                    return 0
                await asyncio.sleep(0.05)
                with contextlib.suppress(FileNotFoundError):  # a later pass drains what was queued
                    os.remove(self.queue)
                    return 1
                return 0
            finally:
                self.active -= 1

        @contextlib.asynccontextmanager
        async def _no_lock():
            yield

        self._patches = [
            patch.object(main, "_drain_pending_mines", _fake_pass),
            patch.object(main, "_pending_mines_path", lambda: self.queue),
            patch.object(main, "_check_auth", lambda _k: None),
            patch.object(main, "_exclusive_palace", _no_lock),
            patch.object(main, "_drain_pending_writes", AsyncMock(return_value=0)),
            patch.object(main, "_warn_if_hnsw_threads_unset", AsyncMock(return_value=None)),
            patch.object(main._mp_repair, "rebuild_index", lambda _p: None),
        ]
        for p in self._patches:
            p.start()
        main._mine_drain_task = None
        main._repair_state.update({"in_progress": False, "mode": None, "started_at": None})

    async def asyncTearDown(self):
        self.first_pass_gate.set()
        t = main._mine_drain_task
        if t is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(t, 5)
        main._mine_drain_task = None
        for p in self._patches:
            p.stop()

    async def test_a_pass_begun_before_the_rebuild_is_not_overlapped(self):
        main._kick_mine_drain()
        for _ in range(200):  # until the drainer's first pass is under way, blocked on the gate
            if self.active:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.active, 1)
        repair = asyncio.create_task(main.repair(_Req(), x_api_key=None, dry_run=False))
        await asyncio.sleep(1.0)  # the rebuild (0.5 s settle) is over; the post-repair drain is reached
        self.first_pass_gate.set()
        out = await asyncio.wait_for(repair, 10)
        self.assertEqual(self.max_active, 1, "two drain passes ran at once")
        self.assertGreaterEqual(self.passes, 2, "the post-repair drain still runs its own pass")
        self.assertEqual(out["mode"], "rebuild")

    async def test_a_kick_during_the_post_repair_pass_starts_no_second_pass(self):
        repair = asyncio.create_task(main.repair(_Req(), x_api_key=None, dry_run=False))
        for _ in range(200):  # until the post-repair pass (the first) is under way
            if self.active:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.active, 1)
        main._kick_mine_drain()  # a /mine POST lands now
        await asyncio.sleep(0.05)
        self.first_pass_gate.set()
        await asyncio.wait_for(repair, 10)
        self.assertEqual(self.max_active, 1, "a kick started a pass beside the post-repair one")

    async def test_an_entry_queued_during_the_post_repair_pass_gets_a_later_pass(self):
        # CodeRabbit on #449 (5051221991): the kick returns while the post-repair pass runs, so the pass's end must
        # start the drainer itself when the queue still holds work, or the accepted entry waits for the next kick
        repair = asyncio.create_task(main.repair(_Req(), x_api_key=None, dry_run=False))
        for _ in range(200):
            if self.active:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.active, 1)
        with open(self.queue, "w") as f:  # a /mine POST appends its entry, then kicks
            f.write('{"payload": {}}\n')
        main._kick_mine_drain()
        self.first_pass_gate.set()
        await asyncio.wait_for(repair, 10)
        for _ in range(200):
            if not os.path.exists(self.queue):
                break
            await asyncio.sleep(0.01)
        self.assertFalse(os.path.exists(self.queue), "the entry queued during the post-repair pass was never drained")
        self.assertEqual(self.max_active, 1, "the continuation ran beside the post-repair pass")

    async def test_the_post_repair_pass_waits_for_the_current_pass_not_the_whole_loop(self):
        # CodeRabbit on #449 (5051624882): a debounced entry keeps the background loop going pass after pass until its
        # debounce ends (6 h for a session mine). /repair must hand off at the next pass boundary, not wait it out.
        with open(self.queue, "w") as f:
            f.write('{"payload": {}}\n')

        async def _debounced_pass():  # the entry is requeued every pass; the file never empties
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.passes += 1
            try:
                if self.passes == 1:  # a pass under way when the rebuild starts, still running when it ends
                    await self.first_pass_gate.wait()
                else:
                    await asyncio.sleep(0.02)
            finally:
                self.active -= 1
            return 0

        with patch.object(main, "_drain_pending_mines", _debounced_pass), patch.object(
            main, "_LOCK_REQUEUE_DELAY_S", 0.02
        ):
            main._kick_mine_drain()
            for _ in range(200):
                if self.active:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(self.active, 1)
            repair = asyncio.create_task(main.repair(_Req(), x_api_key=None, dry_run=False))
            await asyncio.sleep(1.0)  # the rebuild (0.5 s settle) is over and its flag cleared
            self.first_pass_gate.set()  # the background pass ends; the loop would go on over the debounced entry
            try:
                out = await asyncio.wait_for(repair, 5)
            finally:
                os.remove(self.queue)  # let whatever loop runs now end
            self.assertEqual(out["mode"], "rebuild")
            self.assertEqual(self.max_active, 1, "the post-repair pass ran beside a background pass")

    async def test_the_drainer_paces_itself_when_a_pass_drains_nothing(self):
        # CodeRabbit on #449 (5051624887): a pass that cannot claim the queue returns 0 at once; the loop must not
        # spin through its 10,000-pass bound with no pause
        with open(self.queue, "w") as f:
            f.write('{"payload": {}}\n')
        calls = 0

        async def _unclaimable_pass():
            nonlocal calls
            calls += 1
            return 0

        with patch.object(main, "_drain_pending_mines", _unclaimable_pass), patch.object(
            main, "_LOCK_REQUEUE_DELAY_S", 0.1
        ):
            main._kick_mine_drain()
            await asyncio.sleep(0.35)
            seen = calls
            os.remove(self.queue)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(main._mine_drain_task, 2)
        self.assertLess(seen, 10, f"the drainer ran {seen} passes in 0.35 s with nothing drained")


if __name__ == "__main__":
    unittest.main()
