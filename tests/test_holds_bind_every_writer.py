"""A wing hold binds EVERY writer (Sen 2026-12-26 09:04, ruling on row b67aa239; follow-up to #459/#461).

#459 kept the diary path out of a held wing. Every other writer still filed into it: POST /memory and the MCP
``mempalace_add_drawer`` tool, ``mempalace_update_drawer`` (PATCH /memory/{id}), ``mempalace_checkpoint``,
``mempalace_rename_wing``, ``mempalace_rate_memory`` (a metadata upsert) and the MCP ``mempalace_mine`` tool,
which no mining pause reached then (it does since Flow dd1b5e86). Sen's ruling: "a wing hold binds EVERY writer: POST /memory, add_drawer, the diary
path and any upsert refuse a held wing with one named error, via bench_lock in ONE shared helper, not per
endpoint; red test per path ...; the lead-run refile is the one flagged exception."

Every refusal carries the same named error (``error_code: wing_held``, ``held: true``) and the same message
shape; each endpoint keeps its own status convention (the diary paths answer 200, POST and PATCH /memory 409, an
MCP tool a ``success: false`` result). A refused write never reaches the tool executor. A hold with no wings line
still pauses mining only and blocks no writer, and an unheld wing is written as before.
"""

from __future__ import annotations

import asyncio
import collections
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import bench_lock
import main
from search_models import SilentSaveBody

HOLD = "morpheus-palace-money-pin-hold"


class _Reached(Exception):
    """Raised where the tool executor would be entered: the write was not refused."""


class _LockDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / ".bench-active.lock"
        self.dir.mkdir()
        env = mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(self.dir), "PALACE_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)

    def hold(self, name=HOLD, text="why\nwings: money\n"):
        (self.dir / f"{name}.hold").write_text(text, encoding="utf-8")

    def mining_only_hold(self):
        self.hold("x-bench", "pause the drain for a bench\n")

    def call(self, tool, arguments, drawer_wing="palace_nemotron"):
        """Run one MCP tools/call through main._call. Returns the result payload when the write was refused;
        raises _Reached when it got as far as the tool executor."""
        req = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        # the slot is granted (the drawer's wing is read inside it, CodeRabbit review 6517581923 on #464); the
        # tool executor is where _Reached is raised
        with (
            mock.patch.object(main, "_sem_for", return_value=_AsyncCM()),
            mock.patch.object(main._mp, "handle_request", side_effect=_Reached(tool)) as executor,
            mock.patch.object(main, "_drawer_wing_of", return_value=drawer_wing, create=True),
        ):
            out = asyncio.run(main._call(req))
        self.assertEqual(out["id"], 5)
        if "result" not in out:  # the executor's _Reached came back as an error envelope: not refused
            # another error envelope (the in-flight limit's -32003) is no proof that the write got through
            self.assertTrue(executor.called, out)
            raise _Reached(tool)
        self.assertFalse(executor.called, "refused, but the executor ran")
        return json.loads(out["result"]["content"][0]["text"])

    def assert_held(self, payload, wing="money"):
        self.assertFalse(payload["success"])
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], bench_lock.WING_HELD)
        self.assertIn(HOLD, payload["error"])
        self.assertIn(f"wing {wing} is held", payload["error"])


# ── the one shared helper ──────────────────────────────────────────────────


class TheHelper(_LockDir):
    def test_one_named_error_with_a_fixed_message(self):
        self.hold()
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("Money")])
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertEqual(got.wing, "money")
        self.assertEqual(got.holds, [HOLD])
        self.assertEqual(
            got.payload(),
            {
                "success": False,
                "held": True,
                "error_code": "wing_held",
                "error": f"wing money is held ({HOLD}): not written",
                "warnings": [],
                "errors": [f"wing money is held ({HOLD}): not written"],
            },
        )

    def test_an_unheld_wing_and_a_mining_only_hold_refuse_nothing(self):
        self.hold()
        self.assertIsNone(bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")]))
        (self.dir / f"{HOLD}.hold").unlink()
        self.mining_only_hold()
        self.assertIsNone(bench_lock.refuse_if_held([bench_lock.wing_spellings("money")]))

    def test_every_spelling_a_writer_files_under(self):
        # one copy of #459's sanitize-then-slug rule, now in bench_lock: the name the store files after it strips
        # control characters (cut at the length cap first), then the raw name's slug
        self.assertEqual(bench_lock.wing_spellings("wing_Money"), ["money"])
        self.assertEqual(bench_lock.wing_spellings("mo\x01ney"), ["money", "mo_ney"])
        padded = bench_lock.wing_spellings(" " * 10 + "money" + " " * 241 + "tail")
        self.assertEqual(padded[0], "money")  # the cut drops the tail; the raw slug keeps it
        self.assertTrue(padded[1].startswith("money_") and padded[1].endswith("_tail"), padded)
        # tool_diary_write files a diary with no wing in wing_<agent>, spaces as underscores
        self.assertEqual(bench_lock.wing_spellings("Mo Ney", agent=True), ["mo_ney"])
        self.assertEqual(bench_lock.wing_spellings("   "), [])

    def test_an_agent_whose_name_starts_with_wing(self):
        # tool_diary_write files agent "Wing Ops" in wing_wing_ops, which normalizes to ops: every leading wing_ goes
        # (Flow 31a3cd82). So agents "Wing Ops" and "Ops" share a hold, however the hold spells the wing: it may
        # refuse one agent too many, never one too few.
        for name in ("Wing Ops", "Wing_Ops", "Ops"):
            self.assertEqual(bench_lock.wing_spellings(name, agent=True), ["ops"], name)
        for wing in ("wing_wing_ops", "wing_ops", "ops"):
            self.hold(text=f"why\nwings: {wing}\n")
            for name in ("Wing Ops", "Ops"):
                with self.subTest(hold=wing, agent=name):
                    got = bench_lock.refuse_if_held([bench_lock.wing_spellings(name, agent=True)])
                    self.assertIsInstance(got, bench_lock.WingHeld)
            # only the prefix goes: another agent is still free to write
            self.assertIsNone(bench_lock.refuse_if_held([bench_lock.wing_spellings("Wing Opsy", agent=True)]))

    def test_a_hold_on_the_raw_slug_refuses_the_write(self):
        # POST /memory slugs the raw name: "mo<0x01>ney" is filed in mo_ney there, so a hold on mo_ney (the second
        # spelling, not the first) refuses it
        self.hold(text="why\nwings: mo_ney\n")
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("mo\x01ney")])
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertEqual(got.holds, [HOLD])

    def test_main_keeps_no_copy_of_the_spelling_rule(self):
        self.assertFalse(hasattr(main, "_diary_wing_names"))
        self.assertFalse(hasattr(main, "_diary_held_reason"))

    def test_any_target_is_held_by_any_wing_hold(self):
        # a write whose wing cannot be known (a mine with no wing, a drawer whose wing cannot be read)
        self.hold()
        got = bench_lock.refuse_if_held([[bench_lock.ANY_WING]])
        self.assertEqual(got.holds, [HOLD])
        self.mining_only_hold()
        (self.dir / f"{HOLD}.hold").unlink()
        self.assertIsNone(bench_lock.refuse_if_held([[bench_lock.ANY_WING]]))


class DrawerWingOf(unittest.TestCase):
    """The drawer read the update and rate gates use: the update tool's own resolver, the record's wing."""

    def _mp(self, record):
        fake = mock.Mock()
        fake._get_collection.return_value = "col"
        fake._logical_drawer_record.return_value = record
        return mock.patch.object(main, "_mp", fake)

    def test_the_wing_comes_from_the_update_tools_resolver(self):
        with self._mp({"metadata": {"wing": "money"}}) as fake:
            self.assertEqual(main._drawer_wing_of("d1"), "money")
        fake._logical_drawer_record.assert_called_once_with("col", "d1")

    def test_a_missing_drawer_or_wing_is_none(self):
        for record in (None, {"metadata": {}}, {"metadata": {"wing": "  "}}, {"metadata": None}):
            with self.subTest(record=record), self._mp(record):
                self.assertIsNone(main._drawer_wing_of("d1"))


# ── POST /memory and PATCH /memory/{id} ────────────────────────────────────


async def _no_novelty(content, wing, room, call):
    return {"enabled": False}


class MemoryEndpoints(_LockDir):
    def setUp(self):
        super().setUp()
        nov = mock.patch("novelty.compute_novelty_for_write", new=_no_novelty)
        nov.start()
        self.addCleanup(nov.stop)
        self.client = TestClient(main.app)

    def _send(self, method, path, body, drawer_wing="palace_nemotron"):
        with (
            mock.patch.object(main, "_sem_for", return_value=_AsyncCM()),
            mock.patch.object(main._mp, "handle_request", side_effect=_Reached(path)),
            mock.patch.object(main, "_drawer_wing_of", return_value=drawer_wing, create=True),
        ):
            return self.client.request(method, path, json=body)

    def assert_reached(self, resp):
        # the app's exception handler answers the executor's _Reached as a 500 naming its class
        # the slot is granted and the executor's _Reached comes back as a 500 naming it, or inside an error envelope
        self.assertIn("_Reached", resp.text)
        self.assertNotIn("wing_held", resp.text)

    def assert_409(self, resp, wing="money"):
        self.assertEqual(resp.status_code, 409, resp.text)
        detail = resp.json()["detail"]
        self.assertEqual(detail["error_code"], "wing_held")
        self.assertTrue(detail["held"])
        self.assertIn(f"wing {wing} is held ({HOLD})", detail["error"])

    def test_post_memory_into_a_held_wing_is_409_and_never_written(self):
        self.hold()
        self.assert_409(self._send("POST", "/memory", {"content": "x", "wing": "Money", "room": "discoveries"}))

    def test_post_memory_into_another_wing_reaches_the_tool(self):
        self.hold()
        self.assert_reached(self._send("POST", "/memory", {"content": "x", "wing": "palace_nemotron"}))

    def test_post_memory_under_a_mining_only_hold_reaches_the_tool(self):
        self.mining_only_hold()
        self.assert_reached(self._send("POST", "/memory", {"content": "x", "wing": "money"}))

    def test_patch_moving_a_drawer_into_a_held_wing_is_409(self):
        self.hold()
        self.assert_409(self._send("PATCH", "/memory/d1", {"wing": "money"}))

    def test_patch_of_a_drawer_in_a_held_wing_is_409(self):
        # the content of a drawer already in the held wing is an upsert into it
        self.hold()
        self.assert_409(self._send("PATCH", "/memory/d1", {"content": "new"}, drawer_wing="money"))

    def test_patch_elsewhere_reaches_the_tool(self):
        self.hold()
        self.assert_reached(self._send("PATCH", "/memory/d1", {"content": "new"}, drawer_wing="palace_nemotron"))


# ── the MCP write tools, through /mcp and the internal _call ───────────────


class McpWriteTools(_LockDir):
    def test_add_drawer(self):
        self.hold()
        self.assert_held(self.call("mempalace_add_drawer", {"wing": "money", "room": "discoveries", "content": "x"}))

    def test_add_drawer_with_a_control_byte(self):
        self.hold()
        self.assert_held(self.call("mempalace_add_drawer", {"wing": "mo\x01ney", "room": "r", "content": "x"}))

    def test_update_drawer_into_a_held_wing(self):
        self.hold()
        self.assert_held(self.call("mempalace_update_drawer", {"drawer_id": "d1", "wing": "money"}))

    def test_update_drawer_in_a_held_wing(self):
        self.hold()
        self.assert_held(self.call("mempalace_update_drawer", {"drawer_id": "d1", "content": "y"}, drawer_wing="money"))

    def test_rate_memory_in_a_held_wing(self):
        self.hold()
        self.assert_held(self.call("mempalace_rate_memory", {"drawer_id": "d1", "useful": True}, drawer_wing="money"))

    def test_checkpoint_with_an_item_in_a_held_wing(self):
        self.hold()
        items = [
            {"wing": "palace_nemotron", "room": "r", "content": "a"},
            {"wing": "Money", "room": "r", "content": "b"},
        ]
        self.assert_held(self.call("mempalace_checkpoint", {"items": items}))

    def test_checkpoint_whose_diary_files_into_a_held_wing(self):
        self.hold()
        diary = {"agent_name": "money", "entry": "e"}  # no wing: tool_diary_write files it in wing_money
        self.assert_held(self.call("mempalace_checkpoint", {"items": [], "diary": diary}))

    def test_rename_into_a_held_wing(self):
        self.hold()
        self.assert_held(self.call("mempalace_rename_wing", {"from_wing": "palace_nemotron", "to_wing": "money"}))

    def test_rename_out_of_a_held_wing(self):
        self.hold()
        self.assert_held(self.call("mempalace_rename_wing", {"from_wing": "money", "to_wing": "elsewhere"}))

    def test_mine_into_a_held_wing(self):
        self.hold()
        self.assert_held(self.call("mempalace_mine", {"source": "/x", "wing": "money"}))

    def test_mine_with_no_wing_while_a_wing_is_held(self):
        # tool_mine derives the wing from the mining config: it may be the held one
        self.hold()
        payload = self.call("mempalace_mine", {"source": "/x"})
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], "wing_held")
        self.assertIn(HOLD, payload["error"])

    def test_a_drawer_whose_wing_cannot_be_read_is_refused_while_a_wing_is_held(self):
        self.hold()
        payload = self.call("mempalace_update_drawer", {"drawer_id": "d1", "content": "y"}, drawer_wing=None)
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], "wing_held")


class McpWriteToolsControls(_LockDir):
    CASES = [
        ("mempalace_add_drawer", {"wing": "palace_nemotron", "room": "r", "content": "x"}),
        ("mempalace_update_drawer", {"drawer_id": "d1", "content": "y"}),
        ("mempalace_rate_memory", {"drawer_id": "d1", "useful": True}),
        ("mempalace_checkpoint", {"items": [{"wing": "palace_nemotron", "room": "r", "content": "a"}]}),
        ("mempalace_rename_wing", {"from_wing": "a", "to_wing": "b"}),
        # not mempalace_mine: any hold pauses it, whatever its wing (Flow dd1b5e86, test_mcp_mine_honours_holds)
        ("mempalace_diary_write", {"agent_name": "claude", "entry": "x", "wing": "palace_nemotron"}),
        ("mempalace_create_tunnel", {"source_wing": "a", "source_room": "r", "target_wing": "b", "target_room": "r", "label": "x"}),
    ]

    def test_an_unheld_wing_reaches_every_tool(self):
        self.hold()
        for tool, args in self.CASES:
            with self.subTest(tool=tool), self.assertRaises(_Reached):
                self.call(tool, args)

    def test_a_mining_only_hold_blocks_no_writer(self):
        self.mining_only_hold()
        for tool, args in self.CASES:
            held_args = {**args, "wing": "money"} if "wing" in args else args
            with self.subTest(tool=tool), self.assertRaises(_Reached):
                self.call(tool, held_args, drawer_wing="money")

    def test_no_drawer_read_while_no_wing_is_held(self):
        self.mining_only_hold()
        req = {
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "mempalace_update_drawer", "arguments": {"drawer_id": "d1", "content": "y"}},
        }
        # a mock, not a raising side effect: the gate logs and swallows a failed drawer read
        with (
            mock.patch.object(main, "_sem_for", side_effect=_Reached("tool")),
            mock.patch.object(main, "_drawer_wing_of", return_value="money", create=True) as read,
            self.assertRaises(_Reached),
        ):
            asyncio.run(main._call(req))
        read.assert_not_called()


# ── Oracle r1 on #464 (comment 8100645012) ─────────────────────────────────


class _AsyncCM:
    def __init__(self, on_enter=None):
        self.on_enter = on_enter

    async def __aenter__(self):
        if self.on_enter:
            self.on_enter()
        return self

    async def __aexit__(self, *exc):
        return False


class OracleR1(_LockDir):
    def unreadable_hold(self, name="x-why"):
        (self.dir / f"{name}.hold").mkdir()  # a directory named like a hold: open() fails, the refcount counts it

    # M1: the wing gated is the wing handed to tool_diary_write, after the last normalization
    def test_silent_save_gates_the_wing_as_finally_stored(self):
        self.hold()
        for raw in ("Wing Wing Money", "wing-wing-money"):
            body = SilentSaveBody(session_id="s-1", wing=raw, entry="AUTO-SAVE:s-1|c", agent_name="c")
            write = mock.AsyncMock(return_value={"success": True})
            with self.subTest(raw=raw), mock.patch.object(main, "_do_silent_save_write", write):
                out = asyncio.run(main.silent_save(body, x_api_key="k"))
                write.assert_not_called()
                self.assertTrue(out.get("held"), out)
                self.assertEqual(out["error_code"], "wing_held")

    def test_the_drain_write_gates_the_wing_as_finally_stored(self):
        self.hold()
        tool = mock.Mock(return_value={"success": True})
        with mock.patch("mempalace.mcp_server.tool_diary_write", tool):
            out = asyncio.run(main._do_silent_save_write({"wing": "wing_wing_money", "entry": "x", "agent_name": "c"}))
        tool.assert_not_called()
        self.assertTrue(out.get("held"), out)

    # M2: fail closed (Sen 12-26 10:51): an unreadable hold refuses every wing write, held or not
    def test_an_unreadable_hold_refuses_a_held_and_an_unheld_wing(self):
        self.unreadable_hold()
        for wing in ("money", "palace_nemotron"):
            with self.subTest(wing=wing):
                payload = self.call("mempalace_add_drawer", {"wing": wing, "room": "r", "content": "x"})
                self.assertTrue(payload["held"])
                self.assertEqual(payload["error_code"], "wing_held")
                self.assertIn("x-why", payload["error"])
                self.assertIn("unreadable", payload["error"])

    def test_an_unreadable_hold_refuses_post_memory_with_409(self):
        self.unreadable_hold()
        client = TestClient(main.app)
        with mock.patch.object(main, "_sem_for", side_effect=_Reached("/memory")):
            resp = client.post("/memory", json={"content": "x", "wing": "palace_nemotron", "room": "discoveries"})
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["detail"]["error_code"], "wing_held")

    # L3: a hold that is gone leaves the warned set, so a new unreadable hold of the same name is warned
    def test_a_removed_unreadable_hold_is_warned_again_when_it_returns(self):
        hold = self.dir / "l3-why.hold"
        with self.assertLogs("bench_lock", level="WARNING") as cm:
            hold.mkdir()
            bench_lock.held_wings()
            hold.rmdir()
            bench_lock.held_wings()  # gone
            hold.mkdir()
            bench_lock.held_wings()  # unreadable again, never read in between
        self.assertEqual(sum("l3-why.hold" in line for line in cm.output), 2)

    # L4: create_tunnel stores a free-text label on both endpoints
    def test_create_tunnel_into_or_out_of_a_held_wing(self):
        self.hold()
        for src, dst in (("money", "palace_nemotron"), ("palace_nemotron", "Money")):
            with self.subTest(src=src, dst=dst):
                self.assert_held(
                    self.call(
                        "mempalace_create_tunnel",
                        {"source_wing": src, "source_room": "r", "target_wing": dst, "target_room": "r", "label": "x"},
                    )
                )

    # L5: rooms_rename (daemon-native, /mcp outside _call) cascades to drawers in every wing: refused while a wing is held
    def _rooms_rename(self):
        native = mock.Mock(return_value={"old": "a", "new": "b", "affected_drawers": 1})
        client = TestClient(main.app)
        body = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {"name": "mempalace_rooms_rename", "arguments": {"old": "a", "new": "b"}}}
        with mock.patch.dict(main._DAEMON_NATIVE_TOOLS, {"mempalace_rooms_rename": native}):
            resp = client.post("/mcp", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return native, resp.json()

    def test_rooms_rename_is_refused_while_a_wing_is_held(self):
        self.hold()
        native, out = self._rooms_rename()
        native.assert_not_called()
        payload = json.loads(out["result"]["content"][0]["text"])
        self.assertTrue(payload["held"])
        self.assertEqual(payload["error_code"], "wing_held")

    def test_rooms_rename_runs_under_a_mining_only_hold(self):
        self.mining_only_hold()
        native, _out = self._rooms_rename()
        native.assert_called_once()

    # CodeRabbit 5062323992: the shared refusal keeps the write-response contract (warnings + errors lists)
    def test_the_refusal_carries_warnings_and_errors(self):
        self.hold()
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("money")]).payload()
        self.assertEqual(got["warnings"], [])
        self.assertEqual(got["errors"], [got["error"]])
        payload = self.call("mempalace_add_drawer", {"wing": "money", "room": "r", "content": "x"})
        self.assertEqual(payload["errors"], [payload["error"]])

    # CodeRabbit 5062324003: a hold written while /silent-save waits for its write slot answers held, not 500
    def test_silent_save_held_inside_its_slot_answers_held(self):
        body = SilentSaveBody(session_id="s-1", wing="money", entry="AUTO-SAVE:s-1|c", agent_name="c")
        tool = mock.Mock(return_value={"success": True})
        with (
            mock.patch.object(main, "_write_sem", _AsyncCM(on_enter=self.hold)),
            mock.patch("mempalace.mcp_server.tool_diary_write", tool),
        ):
            out = asyncio.run(main.silent_save(body, x_api_key="k"))
        tool.assert_not_called()
        self.assertTrue(out["held"])
        self.assertEqual(out["error_code"], "wing_held")
        self.assertFalse(out["queued"])
        self.assertIn(out["error"], out["warnings"])

    # L6: a hold written while the call waits for its slot still refuses it (checked again inside the slot)
    def test_a_hold_written_while_the_call_waits_for_its_slot(self):
        req = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
               "params": {"name": "mempalace_add_drawer", "arguments": {"wing": "money", "room": "r", "content": "x"}}}
        # past the slot, the call meets the in-flight bound (forced full): that answer means the write went on
        with (
            mock.patch.object(main, "_sem_for", return_value=_AsyncCM(on_enter=self.hold)),
            mock.patch.object(main, "_tool_inflight", 10**6),
        ):
            out = asyncio.run(main._call(req))
        self.assertNotIn("error", out, "the call went past its slot into a held wing")
        self.assert_held(json.loads(out["result"]["content"][0]["text"]))


# ── the diary paths answer with the same named error ───────────────────────


class DiaryPathsShareTheError(_LockDir):
    def test_mcp_diary_write(self):
        self.hold()
        self.assert_held(self.call("mempalace_diary_write", {"agent_name": "c", "entry": "x", "wing": "money"}))

    def test_silent_save(self):
        self.hold()
        body = SilentSaveBody(session_id="s-1", wing="money", entry="AUTO-SAVE:s-1|c", agent_name="c")
        write = mock.AsyncMock(return_value={"success": True})
        with mock.patch.object(main, "_do_silent_save_write", write):
            out = asyncio.run(main.silent_save(body, x_api_key="k"))
        write.assert_not_called()
        self.assertTrue(out["held"])
        self.assertEqual(out["error_code"], "wing_held")
        self.assertEqual(out["error"], f"wing money is held ({HOLD}): not written")
        self.assertIn(out["error"], out["warnings"])

    def test_the_write_function_the_drain_replays_through(self):
        self.hold()
        tool = mock.Mock(return_value={"success": True})
        with mock.patch("mempalace.mcp_server.tool_diary_write", tool):
            out = asyncio.run(main._do_silent_save_write({"wing": "Money", "entry": "x", "agent_name": "c"}))
        tool.assert_not_called()
        self.assert_held(out)


# ── the one flagged exception: the lead-run refile ─────────────────────────


CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"


class TheRefileIsTheFlaggedException(_LockDir):
    """scripts/checks/palace_secrets.py --refile removes secrets from drawers already filed, through its own
    psycopg connection (redact_rows): it never goes through the daemon or the hold helper, so it keeps working on
    a held wing, which is where the secrets it removes are."""

    def test_the_refile_commits_into_a_held_wing_without_the_helper(self):
        import importlib.util

        sys.path.insert(0, str(CHECKS))
        self.addCleanup(sys.path.remove, str(CHECKS))
        spec = importlib.util.spec_from_file_location("check_palace_secrets_holds", CHECKS / "palace_secrets.py")
        psec = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(psec)

        self.hold()
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state, True)
        found = [("mempalace_drawers", "d1", "money", "x", {}, collections.Counter({"code": 1}), ("a", "b", "c"))]
        calls = []
        with (
            mock.patch.dict(os.environ, {"PALACE_SECRETS_STATE_DIR": str(state)}),
            mock.patch.dict(sys.modules, {"psycopg": mock.MagicMock()}),
            mock.patch.object(psec, "read_var", lambda *a: "x"),
            mock.patch.object(psec, "full_redactor", lambda: (lambda t: t)),
            mock.patch.object(psec, "refile_scope", lambda conn, args, refused, progress: (found, 1)),
            mock.patch.object(psec, "redact_rows", lambda conn, rows, bdir: calls.append(rows) or (len(rows), 0)),
            mock.patch.object(bench_lock, "refuse_if_held", side_effect=AssertionError("the refile met the hold"), create=True),
            redirect_stdout(io.StringIO()),
        ):
            rc = psec.main(["--refile", "--since", "2026-12-25T20:44", "--wing", "money", "--commit"])
        self.assertEqual(rc, 0)
        self.assertEqual([r[1] for r in calls[0]], ["d1"])

    def test_the_refile_imports_neither_the_daemon_nor_the_hold_helper(self):
        src = (CHECKS / "palace_secrets.py").read_text(encoding="utf-8")
        self.assertNotRegex(src, r"(?m)^\s*(import|from)\s+(bench_lock|main)\b")


if __name__ == "__main__":
    unittest.main()
