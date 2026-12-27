"""An MCP ``mempalace_mine`` pauses on any active hold, as POST /mine, the drain and the watcher do (Flow dd1b5e86).

From pd#464 Oracle r1 L8: POST /mine skips with ``skipped: true`` while ANY bench-lock hold is active
(``_bench_lock_active``, a ``<lane>-<why>.hold`` file included), and the drain stops between mines; but a
``tools/call`` of ``mempalace_mine`` over /mcp goes straight to the tool executor and mines into a wing that is not
held while a hold stands. The decision (DESIGN-dd1b5e86.md): the MCP mine pauses on any hold too, answering before
the semaphore and the executor like the held diary write does, with ``success: false, held: true, skipped: true``
and the reason, nothing queued.

Since #464 a wing hold refuses a mine into its own wing; the rest of this file is what that left out.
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
        env = mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(self.dir), "PALACE_DISABLE_AUTOMINE": ""})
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
        self.assertTrue(payload["skipped"], "a held mine is told apart by error_code alone")

    def test_no_wing_given_and_a_wing_hold_standing_is_wing_held(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        payload = json.loads(self._mine({"dir": "/srv/x"})["result"]["content"][0]["text"])
        self.assertEqual(payload["error_code"], "wing_held")

    def test_a_mining_only_hold_pauses_it_too(self):
        self.hold("x-bench", "pause the drain\n")
        payload = json.loads(self._mine({"dir": "/srv/x", "wing": "unrelated"})["result"]["content"][0]["text"])
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], "mining_paused")

    def test_a_bench_marker_pauses_it(self):
        (self.dir / "4242.marker").write_text("bench", encoding="utf-8")
        payload = json.loads(self._mine({"dir": "/srv/x", "wing": "money"})["result"]["content"][0]["text"])
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], "mining_paused")

    def test_the_single_file_bench_lock_pauses_it(self):
        self.dir.rmdir()
        self.dir.write_text("", encoding="utf-8")
        payload = json.loads(self._mine({"dir": "/srv/x", "wing": "money"})["result"]["content"][0]["text"])
        self.assertEqual(payload["error_code"], "mining_paused")

    def test_a_refusal_carries_both_lists_as_every_write_response_does(self):
        self.hold("x-bench", "pause the drain\n")
        payload = json.loads(self._mine({"dir": "/srv/x", "wing": "unrelated"})["result"]["content"][0]["text"])
        self.assertEqual((payload["warnings"], payload["errors"]), ([], [payload["error"]]))

    def test_the_switch_that_stops_post_mine_stops_it_too(self):
        with mock.patch.dict(os.environ, {"PALACE_DISABLE_AUTOMINE": "1"}):
            payload = json.loads(self._mine({"dir": "/srv/x", "wing": "unrelated"})["result"]["content"][0]["text"])
        self.assertEqual(payload["error_code"], "mining_paused")
        self.assertIn("PALACE_DISABLE_AUTOMINE", payload["error"])

    def _in_slot(self, tool, on_enter):
        """One tools/call that gets its slot; ``on_enter`` runs while it takes it. (answer, the executor ran)."""

        class Slot:
            async def __aenter__(self):
                on_enter()

            async def __aexit__(self, *exc):
                return False

        req = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
               "params": {"name": tool, "arguments": {"dir": "/srv/x", "wing": "unrelated", "content": "x"}}}
        ok = {"jsonrpc": "2.0", "id": 9, "result": {}}
        with (
            mock.patch.object(main, "_sem_for", return_value=Slot()),
            mock.patch.object(main._mp, "handle_request", return_value=ok) as executor,
        ):
            return asyncio.run(main._call(req)), executor.called

    def test_a_hold_written_while_the_mine_waited_for_its_slot_pauses_it(self):
        out, ran = self._in_slot("mempalace_mine", lambda: self.hold("x-bench", "pause the drain\n"))
        self.assertFalse(ran, "the mine ran under a hold")
        payload = json.loads(out["result"]["content"][0]["text"])
        self.assertEqual(payload["error_code"], "mining_paused")

    def test_a_mining_only_hold_pauses_no_other_writer(self):
        self.hold("x-bench", "pause the drain\n")
        _, ran = self._in_slot("mempalace_add_drawer", lambda: None)
        self.assertTrue(ran)

    def test_no_hold_runs_the_mine_in_its_slot(self):
        _, ran = self._in_slot("mempalace_mine", lambda: None)
        self.assertTrue(ran)

    def test_no_hold_lets_the_mine_through_to_the_tool(self):
        with self.assertRaises(AssertionError):  # reaches _sem_for: the slow path, as before
            self._mine({"dir": "/srv/x", "wing": "unrelated"})


if __name__ == "__main__":
    unittest.main()
