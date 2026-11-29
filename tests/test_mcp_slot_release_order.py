"""A finished MCP tool call gives its lane slot back before its caller resumes (row 7bfcebcf).

tests/test_save_lane.py::test_save_slots_are_released_after_completion failed ~1 run in 8 on a lane host
(2026-11-28): sequential diary_writes, each awaited, and the next was refused "daemon busy: 1 MCP tool
call(s) in flight". A slot is released by a done-callback on the concurrent future (_on_done, so a
timed-out call keeps its slot until its THREAD ends). concurrent.futures.Future.set_result marks the
future finished, then invokes the callbacks it holds outside its lock. If asyncio.wrap_future registers
its own callback in that gap, it finds a finished future and schedules the caller's wakeup at once from
the loop thread, while the worker, preempted, has not yet scheduled _on_done's release. The caller
resumes and its next call meets the slot still held.

A loop cannot aim at that window (0 in 6,000 sequential saves on two hosts), so this test builds it: the
future is marked finished right after main registers its release callback, and the worker holds its
callbacks until the test lets them go.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import os
import sys
import threading
import unittest
from concurrent.futures._base import FINISHED
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402

RESULT = {"jsonrpc": "2.0", "id": 7, "result": {"saved": True}}


class _LateCallbacks(cf.Future):
    """Finishes right after its first add_done_callback (main's release) and invokes the callbacks it holds
    only when ``gate`` is set: the worker preempted between set_result's two halves, made deterministic."""

    def __init__(self, gate: threading.Event):
        super().__init__()
        self._gate = gate
        self._adds = 0
        self._finished = threading.Event()
        self.worker = None

    def add_done_callback(self, fn):
        self._adds += 1
        super().add_done_callback(fn)
        if self._adds == 1:
            self.worker = threading.Thread(target=self._finish, daemon=True)
            self.worker.start()
            self._finished.wait(5)

    def _finish(self):
        with self._condition:  # set_result's first half: the state, under the lock
            self._result = RESULT
            self._state = FINISHED
            self._condition.notify_all()
        self._finished.set()
        self._gate.wait(5)  # ... preempted here ...
        self._invoke_callbacks()  # set_result's second half: the callbacks held so far


class _Executor:
    def __init__(self, gate):
        self.gate = gate
        self.futures: list[_LateCallbacks] = []

    def submit(self, fn, *args, **kwargs):
        f = _LateCallbacks(self.gate)
        self.futures.append(f)
        return f


def _req(tool):
    return {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": {"x": 1}}}


class SlotReleasedBeforeTheCallerResumes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        main._tool_inflight = 0
        main._save_inflight = 0
        self.gate = threading.Event()
        self.ex = _Executor(self.gate)
        self.released = {"save": 0, "tool": 0}
        real_save, real_tool = main._release_save_slot, main._release_tool_slot

        def count_save():
            self.released["save"] += 1
            real_save()

        def count_tool():
            self.released["tool"] += 1
            real_tool()

        self._p = [
            patch.object(main, "PALACE_MCP_SAVE_MAX_INFLIGHT", 1),
            patch.object(main, "PALACE_MCP_TOOL_MAX_INFLIGHT", 1),
            patch.object(main, "_SAVE_EXECUTOR", self.ex),
            patch.object(main, "_TOOL_EXECUTOR", self.ex),
            patch.object(main, "_release_save_slot", count_save),
            patch.object(main, "_release_tool_slot", count_tool),
            patch.object(main, "_save_sem", asyncio.Semaphore(2)),
            patch.object(main, "_write_sem", asyncio.Semaphore(2)),
            patch.object(main, "_read_sem", asyncio.Semaphore(4)),
        ]
        for p in self._p:
            p.start()

    async def asyncTearDown(self):
        self.gate.set()
        for f in self.ex.futures:
            if f.worker is not None:
                f.worker.join(5)
        for p in self._p:
            p.stop()
        main._tool_inflight = 0
        main._save_inflight = 0

    async def _two_in_a_row(self, tool, lane):
        first = await asyncio.wait_for(main._call(_req(tool)), timeout=5)
        self.assertEqual(first, RESULT)
        # the worker has NOT run its callbacks yet: the slot must already be free
        inflight = main._save_inflight if lane == "save" else main._tool_inflight
        self.assertEqual(inflight, 0, f"{tool}: the caller resumed while its {lane} slot was still held")
        second = await asyncio.wait_for(main._call(_req(tool)), timeout=5)
        self.assertNotIn("error", second, second)
        # now the held callbacks run: each call is released exactly once, never twice
        self.gate.set()
        for f in self.ex.futures:
            f.worker.join(5)
        for _ in range(50):
            await asyncio.sleep(0.01)
        self.assertEqual(self.released[lane], 2)
        self.assertEqual(main._save_inflight if lane == "save" else main._tool_inflight, 0)

    async def test_a_save_slot_is_free_when_the_save_returns(self):
        await self._two_in_a_row("mempalace_diary_write", "save")

    async def test_a_read_slot_is_free_when_the_read_returns(self):
        await self._two_in_a_row("mempalace_search", "tool")


if __name__ == "__main__":
    unittest.main()
