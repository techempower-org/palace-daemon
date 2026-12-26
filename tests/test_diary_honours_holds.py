"""A hold that names wings keeps the diary path out of them too (Sen 2026-12-26 04:53, ruling (a) on row da26f153).

A ``<lane>-<why>.hold`` file in the bench-lock directory pauses mining for every wing (bench_lock, #450). On
2026-12-26 the money hold stood while the Stop hook's diary checkpoints kept writing into the held wing: 9355 of
the 11573 runs the secret check counted were diary drawers, filed through ``mempalace_diary_write``, which no hold
reached. Now a hold can name wings with a ``wings: money, other`` line, and a diary write whose wing is one of
them is refused before anything is written, on both diary paths: POST /silent-save answers 200 with
``held: true`` and its reason, and the MCP save tool answers ``success: false``. Nothing is queued: a queue would
be one more copy of text the hold exists to keep out, and the transcript stays the source to re-mine from once
the hold is lifted. A hold with no wings line still pauses mining only, as before.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bench_lock
import main
from search_models import SilentSaveBody


def _diary_holds(arguments):
    """The holds that keep a diary write with these arguments out of its wing, through the shared gate
    (main._write_hold, row b67aa239: #459's diary-only helper gave way to it)."""
    held = asyncio.run(main._write_hold("mempalace_diary_write", arguments))
    return held.holds if held is not None else []


class _LockDir(unittest.TestCase):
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


class HeldWings(_LockDir):
    def test_a_wings_line_names_the_held_wings(self):
        self.hold("morpheus-palace-money-pin-hold", "money transcripts hold a PIN; redactor unproven\nwings: money\n")
        self.assertEqual(bench_lock.held_wings(), {"money": ["morpheus-palace-money-pin-hold"]})

    def test_several_holds_several_wings_any_case_and_separator(self):
        self.hold("a-one", "Wings: Money, sdp_spending\n")
        self.hold("b-two", "why\n  wings = money jp\n")
        self.assertEqual(
            bench_lock.held_wings(),
            {"money": ["a-one", "b-two"], "sdp_spending": ["a-one"], "jp": ["b-two"]},
        )

    def test_a_hold_without_a_wings_line_holds_no_diary(self):
        self.hold("x-mining-only", "pause the drain for a bench\n")
        self.assertEqual(bench_lock.held_wings(), {})
        # it still pauses mining, as before
        self.assertTrue(bench_lock.bench_lock_active()[0])

    def test_a_marker_is_not_a_hold(self):
        (self.dir / "1234.marker").write_text("wings: money\n", encoding="utf-8")
        self.assertEqual(bench_lock.held_wings(), {})

    def test_no_lock_directory_holds_nothing(self):
        with mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(self.dir / "absent")}):
            self.assertEqual(bench_lock.held_wings(), {})

    def test_a_plain_file_lock_holds_no_diary(self):
        plain = Path(self.tmp.name) / "plain.lock"
        plain.write_text("wings: money\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(plain)}):
            self.assertEqual(bench_lock.held_wings(), {})


class DiaryWing(unittest.TestCase):
    def test_the_named_wing_or_the_agents_wing(self):
        self.assertEqual(main._diary_wing({"wing": "Money", "agent_name": "x"}), "money")
        self.assertEqual(main._diary_wing({"wing": "wing_money"}), "money")
        # tool_diary_write files a diary with no wing in wing_<agent>
        self.assertEqual(main._diary_wing({"wing": "", "agent_name": "Money"}), "money")
        self.assertEqual(main._diary_wing({}), "")

    def test_holds_for_a_wing(self):
        held = {"money": ["morpheus-palace-money-pin-hold"]}
        with mock.patch.object(main, "_held_wings", return_value=held):
            self.assertEqual(_diary_holds({"wing": "wing_money"}), ["morpheus-palace-money-pin-hold"])
            self.assertEqual(_diary_holds({"wing": "palace_nemotron"}), [])
            self.assertEqual(_diary_holds({"agent_name": "money"}), ["morpheus-palace-money-pin-hold"])


class SilentSave(_LockDir):
    def _save(self, wing, agent="claude"):
        body = SilentSaveBody(session_id="s-1", wing=wing, entry="AUTO-SAVE:s-1|checkpoint", agent_name=agent)
        write = mock.AsyncMock(return_value={"success": True, "entry_id": "d1"})
        with mock.patch.object(main, "_check_auth"), mock.patch.object(main, "_do_silent_save_write", write):
            out = asyncio.run(main.silent_save(body, x_api_key="k"))
        return out, write

    def test_a_held_wing_is_not_written(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out, write = self._save("money")
        write.assert_not_called()
        self.assertTrue(out["held"])
        self.assertFalse(out["queued"])
        self.assertIn("morpheus-palace-money-pin-hold", " ".join(out["warnings"]))
        self.assertIn("money", out["systemMessage"])

    def test_the_hold_and_the_save_meet_in_the_normalized_wing(self):
        # a hold written "wing_money" holds the diary filed to "Money", and the other way round
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: wing_money\n")
        out, write = self._save("Money")
        write.assert_not_called()
        self.assertTrue(out["held"])

    def test_another_wing_is_written(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out, write = self._save("palace_nemotron")
        write.assert_called_once()
        self.assertFalse(out.get("held", False))

    def test_a_mining_only_hold_lets_the_diary_through(self):
        self.hold("x-bench", "pause the drain\n")
        _out, write = self._save("money")
        write.assert_called_once()


class McpDiaryWrite(_LockDir):
    def _call(self, arguments):
        req = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "mempalace_diary_write", "arguments": arguments},
        }
        # a held write must answer before the semaphore and the tool executor (the slow path) are reached
        with mock.patch.object(main, "_sem_for", side_effect=AssertionError("the diary tool was reached")):
            return asyncio.run(main._call(req))

    def test_a_held_wing_is_refused_before_the_tool_runs(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out = self._call({"agent_name": "claude", "entry": "x", "wing": "money"})
        self.assertEqual(out["id"], 7)
        payload = json.loads(out["result"]["content"][0]["text"])
        self.assertFalse(payload["success"])
        self.assertTrue(payload["held"])
        self.assertIn("morpheus-palace-money-pin-hold", payload["error"])

    def test_the_agents_own_wing_is_held_too(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out = self._call({"agent_name": "money", "entry": "x"})
        payload = json.loads(out["result"]["content"][0]["text"])
        self.assertFalse(payload["success"])

    def test_another_wing_reaches_the_tool(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        with (
            mock.patch.object(main, "_write_hold", wraps=main._write_hold) as gate,
            mock.patch.object(main, "_sem_for", side_effect=RuntimeError("reached the slow path")),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(
                main._call(
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {
                            "name": "mempalace_diary_write",
                            "arguments": {"agent_name": "claude", "entry": "x", "wing": "palace_nemotron"},
                        },
                    }
                )
            )
        gate.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class ControlBytesInTheName(_LockDir):
    """Oracle r1 on #459 (1): the store strips control characters from a wing or agent name before it files the
    write (sanitize_write_name), so "mo<0x01>ney" lands in money; the gate must see money too, not mo_ney."""

    def test_the_gate_sees_the_wing_the_store_files_to(self):
        self.assertEqual(main._diary_wing({"wing": "mo\x01ney"}), "money")
        self.assertEqual(main._diary_wing({"agent_name": "Mo\x00Ney"}), "money")
        self.assertEqual(main._diary_wing({"wing": "wing_mo\x7fney"}), "money")

    def test_an_mcp_write_with_a_control_byte_is_held(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        req = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "mempalace_diary_write", "arguments": {"agent_name": "c", "entry": "x", "wing": "mo\x01ney"}},
        }
        with mock.patch.object(main, "_sem_for", side_effect=AssertionError("the diary tool was reached")):
            out = asyncio.run(main._call(req))
        self.assertTrue(json.loads(out["result"]["content"][0]["text"])["held"])

    def test_an_agent_name_with_a_control_byte_is_held(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        self.assertEqual(_diary_holds({"agent_name": "mo\x1bney"}), ["morpheus-palace-money-pin-hold"])

    def test_a_silent_save_with_a_control_byte_never_reaches_the_held_wing(self):
        # SilentSaveBody slugs the wing on the way in, so this path files "mo<0x01>ney" in mo_ney: a hold on that
        # spelling holds it, and with a hold on money the write goes to mo_ney, never into money
        def save():
            body = SilentSaveBody(session_id="s-1", wing="mo\x01ney", entry="AUTO-SAVE:s-1|c", agent_name="c")
            write = mock.AsyncMock(return_value={"success": True})
            with mock.patch.object(main, "_check_auth"), mock.patch.object(main, "_do_silent_save_write", write):
                return asyncio.run(main.silent_save(body, x_api_key="k")), write

        self.hold("morpheus-palace-money-pin-hold", "why\nwings: mo_ney\n")
        out, write = save()
        write.assert_not_called()
        self.assertTrue(out["held"])
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out, write = save()
        self.assertNotEqual(write.call_args.args[0]["wing"], "money")
        self.assertNotEqual(main._diary_wing({"wing": write.call_args.args[0]["wing"]}), "money")


    def test_the_gate_truncates_before_it_strips_as_the_store_does(self):
        # Oracle r2 on #459: the tool cuts the unstripped name at 256 characters, then strips; a name padded so the
        # cut drops its tail is filed in money, so the gate must cut first too
        name = " " * 10 + "money" + " " * 241 + "tail"
        self.assertEqual(main._diary_wing({"wing": name}), "money")
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        self.assertEqual(_diary_holds({"wing": name}), ["morpheus-palace-money-pin-hold"])
        self.assertEqual(_diary_holds({"agent_name": name}), ["morpheus-palace-money-pin-hold"])

    def test_a_sanitizer_failure_still_checks_the_raw_name(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        with mock.patch("mempalace.write_sanitizer.sanitize_write_name", side_effect=RuntimeError("broken")):
            self.assertEqual(_diary_holds({"wing": "Money"}), ["morpheus-palace-money-pin-hold"])


class TheWriteItselfHonoursTheHold(_LockDir):
    """Oracle r1 on #459 (2): the rebuild drain replays queued silent-saves through _do_silent_save_write, so the
    check lives there too: a save queued before the hold was written is not filed into the held wing on replay."""

    def setUp(self):
        super().setUp()
        self.tool = mock.Mock(return_value={"success": True, "entry_id": "d1"})
        patcher = mock.patch("mempalace.mcp_server.tool_diary_write", self.tool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_held_write_never_reaches_the_tool(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out = asyncio.run(main._do_silent_save_write({"wing": "Money", "entry": "x", "agent_name": "c"}))
        self.assertFalse(out["success"])
        self.assertTrue(out["held"])
        self.tool.assert_not_called()

    def test_another_wing_is_written(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        out = asyncio.run(main._do_silent_save_write({"wing": "palace_nemotron", "entry": "x", "agent_name": "c"}))
        self.assertTrue(out["success"])
        self.tool.assert_called_once()

    def test_the_drain_drops_a_held_entry_and_quarantines_nothing(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        pending = Path(self.tmp.name) / "pending_writes.jsonl"
        lines = [
            json.dumps({"payload": {"wing": "money", "entry": "held text", "agent_name": "c"}}),
            json.dumps({"payload": {"wing": "palace_nemotron", "entry": "free text", "agent_name": "c"}}),
        ]
        pending.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with mock.patch.object(main, "_pending_writes_path", return_value=str(pending)):
            n = asyncio.run(main._drain_pending_writes())
        self.assertEqual(n, 1)
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.kwargs["wing"], "palace_nemotron")
        left = sorted(q.name for q in Path(self.tmp.name).iterdir() if q.name != ".bench-active.lock")
        self.assertEqual(left, [], "a held entry is dropped, not quarantined (a quarantine is one more copy)")


class AnUnreadableHoldIsLogged(_LockDir):
    def test_the_skip_is_logged(self):
        (self.dir / "x-why.hold").mkdir()  # a directory named like a hold: open() fails
        with self.assertLogs("bench_lock", level="WARNING") as cm:
            # fail closed (Sen 2026-12-26 10:51, Oracle r1 M2 on #464): its wings cannot be known, so any wing
            self.assertEqual(bench_lock.held_wings(), {bench_lock.UNREADABLE: ["x-why"]})
        self.assertIn("x-why.hold", " ".join(cm.output))

    def test_the_skip_is_logged_once_per_name(self):
        (self.dir / "y-why.hold").mkdir()
        with self.assertLogs("bench_lock", level="WARNING") as cm:
            bench_lock.held_wings()
            bench_lock.held_wings()
            bench_lock._log.warning("sentinel")  # assertLogs needs one record even when the hold logs none
        self.assertEqual(sum("y-why.hold" in line for line in cm.output), 1)

    def test_a_hold_unreadable_again_after_a_good_read_is_logged_again(self):
        # Oracle on #461 (8099629926): the once-per-name set never cleared, so a hold that went unreadable a
        # second time, after a good read, was silent. A good read forgets the name.
        hold = self.dir / "z-why.hold"
        hold.mkdir()
        with self.assertLogs("bench_lock", level="WARNING") as cm:
            bench_lock.held_wings()  # unreadable: warns
            hold.rmdir()
            hold.write_text("why\nwings: money\n", encoding="utf-8")
            self.assertEqual(bench_lock.held_wings(), {"money": ["z-why"]})  # readable
            hold.unlink()
            hold.mkdir()
            bench_lock.held_wings()  # unreadable again: warns again
        self.assertEqual(sum("z-why.hold" in line for line in cm.output), 2)
