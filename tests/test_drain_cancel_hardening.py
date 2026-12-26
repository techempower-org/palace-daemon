"""Follow-ups from the #445 reviews on the drain's cancel and boundary paths (Flows 948194ae, e6486a48, e556b9a8,
88c2da65): what a cancel or a failing boundary must still leave recoverable."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main

_real_atomic_write_lines = main._atomic_write_lines


class DrainHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self.srcs = []
        for i in range(3):
            p = os.path.join(self.tmp.name, f"s{i}.jsonl")
            with open(p, "wb") as f:
                f.write(b'{"type":"user"}\n' * 10)
            self.srcs.append(p)
        self.spawned = []
        self.procs = []
        self.on_mine = None  # awaited inside the first mine's communicate
        self._patches = [
            patch.object(main, "_pending_mines_path", return_value=self.queue),
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_mineable_path_problem", return_value=None),
            patch.object(main, "_LOCK_REQUEUE_DELAY_S", 0),
            patch.object(main, "_drain_cooldown_until", 0.0),
            patch.object(main, "_drain_burst_pending", None, create=True),
            patch.object(main, "_drain_blks_read", AsyncMock(return_value=None)),
            patch.object(main, "_drain_cooldown_s", return_value=0.0),
        ]
        for p in self._patches:
            p.start()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    async def _spawn(self, *args, **kwargs):
        self.spawned.append(args[list(args).index("mine") + 1])
        phase = (kwargs.get("env") or {}).get(main._MINE_PHASE_ENV)
        if phase:
            with open(phase, "w") as f:
                json.dump({"phase": "done", "since": time.time(), "drawers_filed": 1}, f)
        proc = MagicMock()
        first = len(self.spawned) == 1

        async def communicate(*a, **k):
            if first and self.on_mine is not None:
                await self.on_mine()
            return (b"", b"")

        proc.communicate = communicate
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        proc.pid = 4242
        self.procs.append(proc)
        return proc

    async def _enqueue(self, *dirs, **entry_fields):
        for d in dirs:
            if not entry_fields:
                await main._enqueue_pending_mine({"dir": d, "wing": "w", "mode": "convos"})
                continue
            with main._pending_mines_lock(self.queue), open(self.queue, "a", encoding="utf-8") as f:
                f.write(json.dumps({"payload": {"dir": d, "wing": "w", "mode": "convos"}, **entry_fields}) + "\n")

    def _recovered(self):
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        with open(self.queue) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    async def _run(self):
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", AsyncMock()):
            return await main._drain_pending_mines()


class TestOwedWriteFailsOnCancel(DrainHarness):
    async def test_a_failed_owed_write_on_a_cancel_keeps_the_next_piece(self):
        """Flow 948194ae (xreview r6 #3 on #445): a partial first mine's next piece lives only in requeue_lines; if
        the write of what is owed fails during the cancel, the piece must still be recoverable."""
        await self._enqueue(*self.srcs[:2])
        partial = iter([1])

        async def cancel_rest(_s):
            raise asyncio.CancelledError

        with patch.object(main, "_drain_cooldown_s", return_value=5.0), \
                patch.object(main, "_drain_write_pass_lines", side_effect=OSError("disk full")), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=cancel_rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        queued = self._recovered()
        piece = [q for q in queued if q["payload"]["dir"] == self.srcs[0]]
        self.assertEqual([q.get("pieces") for q in piece], [1], queued)
        self.assertEqual(len([q for q in queued if q["payload"]["dir"] == self.srcs[1]]), 1, queued)


class TestPartialBoundary(DrainHarness):
    async def test_a_boundary_whose_processing_rewrite_fails_loses_no_arrival(self):
        """Flow e6486a48 (xreview r6 #4 on #445): the boundary renames the queue to .merge, reads the arrivals and
        removes it; when the rewrite of .processing then fails, the arrival must not be held by nothing."""
        await self._enqueue(*self.srcs[:2])

        async def arrival():
            await self._enqueue(self.srcs[2])

        self.on_mine = arrival

        def write(path, lines):
            if str(path).endswith(".processing"):
                raise OSError("disk full")
            return _real_atomic_write_lines(path, lines)

        async def cancel_rest(_s):
            raise asyncio.CancelledError

        with patch.object(main, "_drain_cooldown_s", return_value=5.0), \
                patch.object(main, "_atomic_write_lines", side_effect=write), \
                patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=cancel_rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        dirs = [q["payload"]["dir"] for q in self._recovered()]
        self.assertIn(self.srcs[2], dirs, dirs)  # the arrival
        self.assertIn(self.srcs[1], dirs, dirs)  # the entry not yet run


    async def test_a_boundary_that_raises_after_the_merge_hands_the_arrivals_back(self):
        """Flow e6486a48: any error between reading the arrivals and the rewrite of .processing (here the sort)
        returns their lines to the live queue; the pass ends as it did, and recovery holds them."""
        await self._enqueue(*self.srcs[:2])

        async def arrival():
            await self._enqueue(self.srcs[2])

        self.on_mine = arrival
        calls = []
        real = main._drain_entry_priority

        def boom(entry):
            if not self.spawned:  # the pass's own ordering, before any mine
                return real(entry)
            calls.append(1)
            raise ValueError("sort broke")

        with patch.object(main, "_drain_entry_priority", side_effect=boom):
            await self._run()
        self.assertTrue(calls)
        dirs = [q["payload"]["dir"] for q in self._recovered()]
        self.assertIn(self.srcs[2], dirs, dirs)
        self.assertIn(self.srcs[1], dirs, dirs)


class TestCancelMidMine(DrainHarness):
    async def test_a_child_running_when_the_drain_is_cancelled_stays_reachable_by_shutdown(self):
        """Flow e556b9a8 (xreview r5/r6 on #445): the slot's finally discarded the child from active_mines on a
        cancel, so lifespan shutdown never terminated it and it ran on beside the requeued entry."""
        exits = asyncio.Event()
        active = set()

        async def spawn(*a, **k):
            proc = await self._spawn(*a, **k)

            async def cancelled(*_a, **_k):
                raise asyncio.CancelledError

            proc.communicate = cancelled
            proc.returncode = None  # still running
            proc.wait = exits.wait
            return proc

        await self._enqueue(self.srcs[0])
        with patch.object(main.app.state, "active_mines", active, create=True), \
                patch("asyncio.create_subprocess_exec", side_effect=spawn), \
                patch.object(main, "_drain_rest", AsyncMock()), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual(active, {self.procs[0]}, "lifespan shutdown walks this set to terminate children")
        self.assertEqual([q["payload"]["dir"] for q in self._recovered()], self.srcs[:1])
        # and the set does not keep a child that has gone
        self.procs[0].returncode = -15
        exits.set()
        for _ in range(20):
            if not active:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(active, set())

    async def test_a_child_that_returned_is_forgotten_at_once(self):
        active = set()
        await self._enqueue(self.srcs[0])
        with patch.object(main.app.state, "active_mines", active, create=True):
            await self._run()
        self.assertEqual(active, set())
        self.assertEqual(self.spawned, self.srcs[:1])


class TestJunkDeferrals(DrainHarness):
    async def test_an_arrival_with_a_non_integer_drain_deferrals_survives_the_boundary(self):
        """Flow 88c2da65 (found reviewing #445 r6): the merge file is removed before the arrivals' drain_deferrals
        are read with int(); 'x' raised and the boundary's arrivals went with it."""
        await self._enqueue(self.srcs[0])

        async def arrival():
            await self._enqueue(self.srcs[1], drain_deferrals="x")
            await self._enqueue(self.srcs[2])

        self.on_mine = arrival
        await self._run()
        left = [q["payload"]["dir"] for q in self._recovered()] if os.path.exists(self.queue) else []
        self.assertEqual(sorted(set(self.spawned + left)), sorted(self.srcs), (self.spawned, left))

    async def test_a_queue_line_with_a_junk_deferral_count_does_not_stall_the_pass(self):
        """The same count read at pass start and at the deferral write: a junk value is zero, not an exception."""
        await self._enqueue(self.srcs[0], drain_deferrals=[1])
        await self._enqueue(self.srcs[1], drain_deferrals="x")
        await self._run()
        self.assertEqual(sorted(self.spawned), sorted(self.srcs[:2]))
        self.assertFalse(os.path.exists(self.queue + ".processing"))
        self.assertEqual(main._entry_deferrals({"drain_deferrals": float("inf")}), 0)
        self.assertEqual(main._entry_deferrals({"drain_deferrals": "3"}), 3)
        self.assertEqual(main._entry_deferrals({"drain_deferrals": True}), 0)


if __name__ == "__main__":
    unittest.main()
