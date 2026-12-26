"""An MCP ``mempalace_mine`` pauses on any active hold, as POST /mine, the drain and the watcher do (Flow dd1b5e86).

From pd#464 Oracle r1 L8: POST /mine skips with ``skipped: true`` while ANY bench-lock hold is active
(``_bench_lock_active``, a ``<lane>-<why>.hold`` file included), and the drain stops between mines; but a
``tools/call`` of ``mempalace_mine`` over /mcp goes straight to the tool executor and mines into a wing that is not
held while a hold stands. The decision (DESIGN-dd1b5e86.md): the MCP mine pauses on any hold too, answering before
the semaphore and the executor like the held diary write does, with ``success: false, held: true, skipped: true``
and the reason, nothing queued.

Expected RED on main today: the tool is reached.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import main


class McpMineOnAHold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / ".bench-active.lock"
        self.dir.mkdir()
        env = mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(self.dir)})
        env.start()
        self.addCleanup(env.stop)

    def hold(self, name, text):
        (self.dir / f"{name}.hold").write_text(text, encoding="utf-8")

    def _mine(self, arguments):
        req = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "mempalace_mine", "arguments": arguments},
        }
        # a paused mine must answer before the semaphore and the tool executor (the slow path) are reached
        with mock.patch.object(main, "_sem_for", side_effect=AssertionError("the mine tool was reached")):
            return asyncio.run(main._call(req))

    def test_a_hold_that_names_another_wing_still_pauses_the_mcp_mine(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out = self._mine({"dir": "/srv/x", "wing": "unrelated"})
        self.assertEqual(out["id"], 9)
        payload = json.loads(out["result"]["content"][0]["text"])
        self.assertFalse(payload["success"])
        self.assertTrue(payload["held"])
        self.assertTrue(payload["skipped"])
        self.assertIn("morpheus-palace-money-pin-hold", payload["error"])
        self.assertEqual(payload["error_code"], "mining_paused")  # a mine into an unheld wing

    def test_the_target_wing_being_held_is_wing_held(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        payload = json.loads(self._mine({"dir": "/srv/x", "wing": "Money"})["result"]["content"][0]["text"])
        self.assertEqual((payload["held"], payload["error_code"]), (True, "wing_held"))

    def test_no_wing_given_and_a_wing_hold_standing_is_wing_held(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        payload = json.loads(self._mine({"dir": "/srv/x"})["result"]["content"][0]["text"])
        self.assertEqual(payload["error_code"], "wing_held")

    def test_a_mining_only_hold_pauses_it_too(self):
        self.hold("x-bench", "pause the drain\n")
        payload = json.loads(self._mine({"dir": "/srv/x", "wing": "unrelated"})["result"]["content"][0]["text"])
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], "mining_paused")

    def test_the_bench_lock_file_pauses_it(self):
        (self.dir / "owner").write_text("bench", encoding="utf-8")
        payload = json.loads(self._mine({"dir": "/srv/x", "wing": "money"})["result"]["content"][0]["text"])
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], "mining_paused")

    def test_no_hold_lets_the_mine_through_to_the_tool(self):
        with self.assertRaises(AssertionError):  # reaches _sem_for: the slow path, as before
            self._mine({"dir": "/srv/x", "wing": "unrelated"})


if __name__ == "__main__":
    unittest.main()
