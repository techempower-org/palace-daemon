"""The re-mine tail pass after its CodeRabbit review on pd#403 (2026-12-20, review 6428723961), one test per finding.

C2 path-free pause reasons · C3a a partial append still starts the drain · C3b a hook arrival replaces an owned
re-mine entry · C4 only a regular file is a target, and the drain refuses a re-mine entry that is not one ·
C5 no cached wing lookup · C6 the cursor survives an oversized singleton · C7 the backoff runs from the failure ·
arch 2 the witness keeps ``limit`` and a re-mine line never supersedes a hook line · unverified: the selection holds a
read slot, so an exclusive palace operation never overlaps its collection lookups.
"""

import json
import os
import time
import unittest
from unittest.mock import MagicMock, patch

import main
import remine_tail
from tests import test_remine_tail as _base
from tests.test_remine_tail import LINE, OLD, _append, _DrainFixture, _witness, _write


class TestSelectReview(unittest.TestCase):
    # TestSelect's fixture, not its tests (a subclass would run them all again here)
    setUp = _base.TestSelect.setUp
    tearDown = _base.TestSelect.tearDown
    _tx = _base.TestSelect._tx
    _select = _base.TestSelect._select

    def test_c4_a_witnessed_transcript_that_became_a_directory_is_excluded(self):
        path = self._tx("gone.jsonl")
        state = {f"{path}::convos": _witness(path, wing="proj")}
        os.remove(path)
        os.mkdir(path)
        for i in range(40):
            _write(os.path.join(path, f"{i}.jsonl"), LINE % "x")
        os.utime(path, (OLD, OLD))
        targets, c = self._select(state)
        self.assertEqual(targets, [])
        self.assertEqual(c["skipped"]["excluded"], 1)

    def test_c5_a_failed_wing_lookup_is_asked_again_next_pass(self):
        path = self._tx("legacy.jsonl")
        state = {f"{path}::convos": _witness(path)}  # a witness from before the drain recorded the wing
        _append(path, LINE % "tail")
        targets, c = self._select(state, lookup_result=(None, "no_wing"))
        self.assertEqual((targets, c["skipped"]["no_wing"]), ([], 1))
        targets, _ = self._select(state, lookup_result=("proj", None))
        self.assertEqual([t.wing for t in targets], ["proj"])

    def test_c5_a_wing_is_read_from_the_drawers_as_they_are_now(self):
        path = self._tx("legacy.jsonl")
        state = {f"{path}::convos": _witness(path)}
        _append(path, LINE % "tail")
        self._select(state, lookup_result=("old", None))
        targets, c = self._select(state, lookup_result=(None, "wing_ambiguous"))
        self.assertEqual((targets, c["skipped"]["wing_ambiguous"]), ([], 1))

    def test_c6_the_cursor_survives_an_oversized_singleton(self):
        big, small = self._tx("a-big.jsonl"), self._tx("b-small.jsonl")
        state = {f"{p}::convos": _witness(p, wing="proj") for p in (big, small)}
        _append(big, LINE % ("x" * 4000))
        _append(small, LINE % "tail")
        self.cfg = remine_tail.Config(enabled=True, quiet_s=1800, max_files=5, max_bytes=1000, scan_s=5)
        targets, _ = self._select(state)
        self.assertEqual([t.path for t in targets], [big])
        self.assertEqual(self.ps.resume_at, f"{big}::convos")  # not None: the next pass goes on from here
        remine_tail.hold(self.ps, targets, self.cfg)
        targets, _ = self._select(state)
        self.assertEqual([t.path for t in targets], [small])

    def test_c7_a_failure_restarts_the_backoff(self):
        path = self._tx("a.jsonl")
        state = {f"{path}::convos": _witness(path, wing="proj")}
        _append(path, LINE % "tail")
        t = [1000.0]
        clock = lambda: t[0]  # noqa: E731
        targets, _ = self._select(state, clock=clock)
        remine_tail.hold(self.ps, targets, self.cfg, clock=clock)
        t[0] += self.cfg.backoff_s - 1  # the queue wait plus the mine took almost the whole backoff
        remine_tail.hold_failed(self.ps, path, "convos", self.cfg, clock=clock)
        t[0] += 2
        targets, c = self._select(state, clock=clock)
        self.assertEqual((targets, c["skipped"]["backoff"]), ([], 1))


class TestDrainReview(_DrainFixture):
    def _stale_pair(self):
        other = os.path.join(self.tmp.name, "other.jsonl")
        _write(other, LINE % "first" * 5)
        state = {main._mined_state_key(p, "convos"): _witness(p, wing="proj") for p in (self.src, other)}
        main._save_mined_state(state)
        _append(self.src, LINE % "tail")
        _append(other, LINE % "tail")
        return other

    async def test_c2_pause_reasons_carry_no_path(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        cases = (
            ("_mine_disk_floor_problem", "free space below the floor on /srv/palace", "paused: disk_floor"),
            ("_mine_pause_problem", "bench-active.lock present (lane-why unreadable=/srv/l/x.hold)", "paused: mining_paused"),
        )
        for name, why, want in cases:
            with self.subTest(name=name), patch.object(main, name, return_value=why):
                status = await main._remine_pass(self.cfg)
                self.assertEqual(status["skipped_reason"], want)
                self.assertEqual(main._REMINE_STATUS["skipped_reason"], want)

    async def test_c3a_entries_written_before_an_append_failure_are_drained(self):
        self._stale_pair()
        real = main._append_pending_mine_line
        calls = []

        def append(path, line):
            calls.append(line)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return real(path, line)

        with patch.object(main, "_append_pending_mine_line", side_effect=append):
            with self.assertRaises(OSError):
                await main._remine_pass(self.cfg)
        self.assertEqual(len(self._entries()), 1)
        main._kick_mine_drain.assert_called()

    async def test_c3b_a_hook_arrival_replaces_an_owned_remine_entry(self):
        remine = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos", "extract": "exchange"},
                  "origin": "remine", "drain_deferrals": 3}
        hook = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos", "extract": "general",
                            "tunnels": True}, "drain_deferrals": 0}
        with open(self.queue, "w") as f:
            f.write(json.dumps(hook) + "\n")
        owned, _absorbed, _displaced = main._rebalance_claim(
            [(json.dumps(remine), remine)], 5, self.queue, self.queue + ".processing"
        )
        [(_ln, kept)] = owned
        self.assertIsNone(kept.get("origin"))
        self.assertEqual(kept["payload"]["extract"], "general")
        self.assertEqual(kept["drain_deferrals"], 3)  # the highest count survives

    async def test_c3b_an_owned_hook_entry_still_wins_over_a_remine_arrival(self):
        hook = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos", "extract": "general"}}
        remine = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos", "extract": "exchange"},
                  "origin": "remine"}
        with open(self.queue, "w") as f:
            f.write(json.dumps(remine) + "\n")
        owned, _a, _d = main._rebalance_claim([(json.dumps(hook), hook)], 5, self.queue, self.queue + ".processing")
        [(_ln, kept)] = owned
        self.assertEqual(kept["payload"]["extract"], "general")

    async def test_arch2_a_newer_remine_line_never_supersedes_a_hook_line(self):
        hook = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos", "extract": "general"},
                "enqueued_at": "2026-12-26T10:00:00"}
        remine = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos", "extract": "exchange"},
                  "enqueued_at": "2026-12-26T10:01:00", "origin": "remine"}
        with open(self.queue, "w") as f:
            f.write(json.dumps(hook) + "\n" + json.dumps(remine) + "\n")
        with patch.object(main, "_translate_client_path", side_effect=lambda p: p):
            await self._drain()
        [args] = self._mined(self.src)
        self.assertIn("general", args)
        self.assertNotIn("exchange", args)

    async def test_arch2_the_witness_keeps_the_limit_and_the_remine_entry_carries_it(self):
        await self._hook_mine(limit=7)
        rec = main._load_mined_state()[main._mined_state_key(self.src, "convos")]
        self.assertEqual(rec.get("limit"), 7)
        _append(self.src, LINE % "tail")
        await main._remine_pass(self.cfg)
        [entry] = self._entries()
        self.assertEqual(entry["payload"].get("limit"), 7)

    async def test_c4_the_drain_refuses_a_remine_entry_that_is_not_a_regular_file(self):
        d = os.path.join(self.tmp.name, "became-a-dir.jsonl")
        os.mkdir(d)
        _write(os.path.join(d, "inner.jsonl"), LINE % "x" * 5)
        entry = {"payload": {"dir": d, "wing": "proj", "mode": "convos"}, "origin": "remine",
                 "enqueued_at": "2026-12-26T10:00:00"}
        with open(self.queue, "w") as f:
            f.write(json.dumps(entry) + "\n")
        await self._drain()
        self.assertEqual(self.spawned, [])

    async def test_c7_a_failed_remine_mine_restarts_the_backoff_at_the_failure(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        await main._remine_pass(self.cfg)
        key = main._mined_state_key(self.src, "convos")
        sig, _deadline = main._REMINE_STATE.backoff[key]
        main._REMINE_STATE.backoff[key] = (sig, time.monotonic() + 10)  # a queue wait ate the backoff

        async def failing(*args, **kwargs):
            proc = await self._spawn(*args, **kwargs)
            proc.returncode = 1
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=failing):
            await main._drain_pending_mines()
        _sig, deadline = main._REMINE_STATE.backoff[key]
        self.assertGreater(deadline, time.monotonic() + remine_tail.config_from_env().backoff_s - 60)

    async def test_unverified_the_selection_holds_a_read_slot(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        free_before = main._read_sem._value
        seen = []
        real = remine_tail.select

        def select(*a, **kw):
            seen.append(main._read_sem._value)
            return real(*a, **kw)

        with patch.object(main._remine_tail, "select", side_effect=select):
            await main._remine_pass(self.cfg)
        self.assertEqual(seen, [free_before - 1])


if __name__ == "__main__":
    unittest.main()
