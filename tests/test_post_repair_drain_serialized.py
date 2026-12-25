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

        async def _fake_pass():
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.passes += 1
            try:
                if self.passes == 1:
                    await self.first_pass_gate.wait()
                else:
                    await asyncio.sleep(0.05)
            finally:
                self.active -= 1
            return 0

        @contextlib.asynccontextmanager
        async def _no_lock():
            yield

        self._patches = [
            patch.object(main, "_drain_pending_mines", _fake_pass),
            patch.object(main, "_pending_mines_path", lambda: os.path.join(self.tmp, "absent.jsonl")),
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


if __name__ == "__main__":
    unittest.main()
