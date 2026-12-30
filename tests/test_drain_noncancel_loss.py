"""#462 Oracle r1 (comment 8101113177), folded into round 2: loss paths that are not a cancel, and the lows.

M1: a boundary that fails OUTSIDE a cancel lost the in-memory next piece of a partial mine. M2: the end-of-pass
write raising OSError (disk full), and ``_defer_entries`` swallowing an OSError and the pass then removing the
only copy of the deferred entries. L1: a failed ``.processing`` rewrite handed the arrivals back AND mined them.
L2: the cancel fallback appended the unfiltered failed lines. L3: the ``_wait()`` task kept no reference.
L4: no test used a real ``Task.cancel()``.
"""
import asyncio
import builtins
import fcntl
import gc
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import main
from tests.test_drain_cancel_hardening import DrainHarness, _real_atomic_write_lines


class TestBoundaryFailsOutsideACancel(DrainHarness):
    async def test_p1_a_partial_mines_next_piece_survives_a_boundary_that_raises(self):
        """The first mine is partial (a next piece is owed); a junk arrival makes the boundary raise
        (_dedup_key on a non-dict payload). Nothing is cancelling: the piece must still be recoverable."""
        await self._enqueue(*self.srcs[:2])
        partial = iter([1])

        async def junk_arrival():
            with main._pending_mines_lock(self.queue), open(self.queue, "a", encoding="utf-8") as f:
                f.write(json.dumps({"payload": "not a dict"}) + "\n")

        self.on_mine = junk_arrival
        with patch.object(main, "_drain_cooldown_s", return_value=5.0), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", AsyncMock()):
            await main._drain_pending_mines()
        queued = self._recovered()
        dicts = [q for q in queued if isinstance(q.get("payload"), dict)]
        # recovery may also hold the mined entry itself (a repeat, never a loss): the piece must be there
        self.assertIn(1, [q.get("pieces") for q in dicts if q["payload"].get("dir") == self.srcs[0]], queued)
        self.assertEqual(len([q for q in dicts if q["payload"].get("dir") == self.srcs[1]]), 1, queued)


class TestEndOfPassWrites(DrainHarness):
    async def test_p4_a_full_disk_at_the_end_of_the_pass_keeps_the_owed_piece(self):
        await self._enqueue(self.srcs[0])
        partial = iter([1])
        with patch.object(main, "_drain_cooldown_s", return_value=5.0), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch.object(main, "_drain_write_pass_lines", side_effect=OSError("disk full")), \
                patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", AsyncMock()):
            await main._drain_pending_mines()
        queued = self._recovered()
        self.assertIn(1, [q.get("pieces") for q in queued], queued)  # the owed next piece

    async def test_a_deferral_that_cannot_be_written_is_not_the_only_copy_removed(self):
        """_defer_entries swallowed an OSError and the pass then removed .processing, the only copy."""
        await self._enqueue(*self.srcs[:2])
        real_open = builtins.open

        def open_(file, mode="r", *a, **k):
            if "a" in mode and str(file) == self.queue:
                raise OSError("disk full")
            return real_open(file, mode, *a, **k)

        with patch.object(main, "_drain_batch_size", return_value=1), \
                patch("builtins.open", side_effect=open_), \
                patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", AsyncMock()):
            await main._drain_pending_mines()
        try:
            dirs = [q["payload"]["dir"] for q in self._recovered()]
        except FileNotFoundError:
            dirs = []  # nothing was recovered: the queue file is gone
        self.assertIn(self.srcs[1], dirs, dirs)  # the deferred entry

    def test_defer_entries_raises_rather_than_swallow(self):
        with self.assertRaises(OSError):
            main._defer_entries([(0, {"payload": {"dir": "/x"}})], os.path.join(self.tmp.name, "no", "dir", "q"))


class TestProcessingRewriteFails(DrainHarness):
    async def test_l1_arrivals_handed_back_are_not_also_mined_this_pass(self):
        await self._enqueue(self.srcs[0])

        async def arrival():
            await self._enqueue(self.srcs[2])

        self.on_mine = arrival
        calls = []

        def write(path, lines):
            if str(path).endswith(".processing"):
                calls.append(1)
                raise OSError("disk full")
            return _real_atomic_write_lines(path, lines)

        with patch.object(main, "_atomic_write_lines", side_effect=write), \
                patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", AsyncMock()):
            await main._drain_pending_mines()
        self.assertEqual(self.spawned.count(self.srcs[2]), 0, self.spawned)  # not mined in this pass
        self.assertIn(self.srcs[2], [q["payload"]["dir"] for q in self._recovered()])  # still queued


class TestCancelFallbackFilters(unittest.TestCase):
    def test_l2_the_fallback_appends_the_filtered_failed_lines(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path, proc = os.path.join(tmp, "q"), os.path.join(tmp, "q.processing")
            with open(proc, "w") as f:
                f.write("held-line\n")
            failed, requeue = ["held-line", "new-failed"], ["owed"]
            with patch.object(main, "_drain_write_pass_lines", side_effect=OSError("disk full")):
                main._drain_write_owed_on_cancel(path, proc, failed, requeue)
            with open(proc) as f:
                self.assertEqual(f.read().split(), ["held-line", "owed", "new-failed"])  # held-line once


class TestCancelFallbackUnderTheLock(unittest.TestCase):
    """The merge with #447: the fallback runs inside the pending-mines lock and after the superseded filter."""

    def test_a_failed_owed_write_lands_in_processing_without_the_superseded_line(self):
        def line(d, **extra):
            return json.dumps({"payload": {"dir": d, "wing": "w", "mode": "convos"}, **extra})

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "q")
        proc = path + ".processing"
        with open(path, "w", encoding="utf-8") as f:
            f.write(line("/a", limit=9) + "\n")  # a newer request for /a landed while its older line was owed
        open(proc, "w").close()
        real_open, locked = builtins.open, []

        def open_(file, mode="r", *a, **k):
            if "a" in mode and str(file) == path:
                raise OSError("disk full")
            if "a" in mode and str(file) == proc:
                fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked.append(False)
                except BlockingIOError:
                    locked.append(True)
                finally:
                    os.close(fd)
            return real_open(file, mode, *a, **k)

        requeue = [line("/a"), line("/b", pieces=2)]
        with patch("builtins.open", side_effect=open_):
            main._drain_write_owed_on_cancel(path, proc, [], requeue)
        with open(proc, encoding="utf-8") as f:
            self.assertEqual([json.loads(ln) for ln in f], [json.loads(line("/b", pieces=2))])
        self.assertEqual(locked, [True])
        self.assertEqual(requeue, [])


class TestWatcherTaskIsReferenced(unittest.IsolatedAsyncioTestCase):
    async def test_l3_the_wait_task_is_kept_until_done(self):
        gate = asyncio.Event()

        class Proc:
            pid = 1

            async def wait(self):
                await gate.wait()

        active = {object()}
        proc = Proc()
        active.add(proc)
        before = {t for t in asyncio.all_tasks()}
        main._forget_mine_when_done(proc, active)
        gc.collect()
        new = [t for t in asyncio.all_tasks() if t not in before]
        self.assertEqual(len(new), 1)
        self.assertIn(new[0], getattr(main, "_mine_watch_tasks", set()))
        gate.set()
        await asyncio.sleep(0.05)
        self.assertNotIn(proc, active)
        self.assertNotIn(new[0], getattr(main, "_mine_watch_tasks", set()))


class TestRealTaskCancel(DrainHarness):
    async def test_l4_a_real_task_cancel_at_the_semaphore_boundary_loses_nothing(self):
        await self._enqueue(*self.srcs[:2])
        sem = asyncio.Semaphore(0)  # the mine semaphore is never free: the drain parks on it
        with patch.object(main, "_mine_sem", sem, create=True), \
                patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", AsyncMock()):
            task = asyncio.ensure_future(main._drain_pending_mines())
            await asyncio.sleep(0.2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.spawned, [])
        dirs = sorted(q["payload"]["dir"] for q in self._recovered())
        self.assertEqual(dirs, sorted(self.srcs[:2]))


if __name__ == "__main__":
    unittest.main()
