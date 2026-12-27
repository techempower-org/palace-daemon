"""The re-mine tail pass after Oracle round 1 on pd#403 (comment 8105200707), one test per finding.

M1 with the pass off, the unchanged check is main's (size and mtime; no inode) · L1 a hook line beats a newer
re-mine line also when both arrive in one claim boundary · L2 tests for the surviving mutants O5 (rebuild
pause), O8 and O9 (a failed re-mine entry's backoff on the raise and lock give-up branches), O16 (the pass-level
swap keeps the higher deferral count) and O2 (the selector refuses a '..' path).
"""

import json
import os
import time
import unittest
from unittest.mock import patch

import main
import remine_tail
from tests.test_remine_tail import LINE, _append, _DrainFixture, _write


class TestOracleR1(_DrainFixture):
    def _redeliver_identical(self):
        """Sync's delivery: an identical copy at the same mtime, renamed over the file (a new inode)."""
        st = os.stat(self.src)
        with open(self.src) as f:
            body = f.read()
        tmp = self.src + ".new"
        _write(tmp, body, mtime=st.st_mtime)
        os.replace(tmp, self.src)
        self.assertNotEqual(os.stat(self.src).st_ino, st.st_ino)

    async def test_m1_off_an_identical_redelivery_is_not_mined_again(self):
        with patch.dict(os.environ, {"PALACE_REMINE_TAIL": ""}):
            await self._hook_mine()
            self._redeliver_identical()
            await self._hook_mine()
        self.assertEqual(len(self._mined(self.src)), 1)

    async def test_m1_on_an_identical_redelivery_is_mined_again(self):
        with patch.dict(os.environ, {"PALACE_REMINE_TAIL": "1"}):
            await self._hook_mine()
            self._redeliver_identical()
            await self._hook_mine()
        self.assertEqual(len(self._mined(self.src)), 2)

    async def test_l1_a_hook_arrival_beats_a_newer_remine_arrival_in_one_boundary(self):
        hook = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos", "extract": "general",
                            "limit": 7}}
        remine = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos"}, "origin": "remine",
                  "drain_deferrals": 2}
        with open(self.queue, "w") as f:
            f.write(json.dumps(hook) + "\n" + json.dumps(remine) + "\n")
        owned, _absorbed, _displaced = main._rebalance_claim([], 10, self.queue, self.queue + ".processing")
        [(_ln, kept)] = owned
        self.assertIsNone(kept.get("origin"))
        self.assertEqual((kept["payload"]["extract"], kept["payload"]["limit"]), ("general", 7))
        self.assertEqual(kept["drain_deferrals"], 2)  # the highest count survives

    async def test_o5_a_rebuild_in_progress_skips_the_pass(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        with patch.dict(main._repair_state, {"in_progress": True, "mode": "rebuild"}):
            status = await main._remine_pass(self.cfg)
        self.assertEqual(status["skipped_reason"], "paused: rebuild")
        self.assertEqual(self._entries(), [])

    async def _queued_with_eaten_backoff(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        await main._remine_pass(self.cfg)
        key = main._mined_state_key(self.src, "convos")
        sig, _deadline = main._REMINE_STATE.backoff[key]
        main._REMINE_STATE.backoff[key] = (sig, time.monotonic() + 10)  # a queue wait ate the backoff
        return key

    def _assert_backoff_restarted(self, key):
        _sig, deadline = main._REMINE_STATE.backoff[key]
        self.assertGreater(deadline, time.monotonic() + remine_tail.config_from_env().backoff_s - 60)

    async def test_o8_a_remine_entry_whose_replay_raises_restarts_its_backoff(self):
        key = await self._queued_with_eaten_backoff()

        async def raising(*args, **kwargs):
            raise RuntimeError("spawn blew up")

        with patch("asyncio.create_subprocess_exec", side_effect=raising):
            await main._drain_pending_mines()
        self._assert_backoff_restarted(key)

    async def test_o9_a_remine_entry_given_up_on_the_lock_restarts_its_backoff(self):
        key = await self._queued_with_eaten_backoff()

        async def locked(*args, **kwargs):
            proc = await self._spawn(*args, **kwargs)
            proc.communicate.return_value = (b"", b"palace lock " + main._LOCK_HELD_MARKER + b" 99")
            proc.returncode = 1
            return proc

        with patch.object(main, "_LOCK_REQUEUE_MAX", 0), patch("asyncio.create_subprocess_exec", side_effect=locked):
            await main._drain_pending_mines()
        self._assert_backoff_restarted(key)

    async def test_o16_the_pass_level_swap_keeps_the_higher_deferral_count(self):
        await self._hook_mine()
        state = main._load_mined_state()
        state[main._mined_state_key(self.src, "convos")]["mined_at"] = time.time() - 60  # in the cooldown
        main._save_mined_state(state)
        _append(self.src, LINE % "tail")
        hook = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos"}, "drain_deferrals": 0,
                "enqueued_at": "2026-12-26T10:00:00"}
        remine = {"payload": {"dir": self.src, "wing": "proj", "mode": "convos"}, "origin": "remine",
                  "drain_deferrals": 2, "enqueued_at": "2026-12-26T10:01:00"}
        with open(self.queue, "w") as f:
            f.write(json.dumps(hook) + "\n" + json.dumps(remine) + "\n")
        await self._drain()
        [entry] = self._entries()  # deferred by the cooldown and requeued
        self.assertIsNone(entry.get("origin"))
        self.assertEqual(entry["drain_deferrals"], 2)  # the re-mine line's count, carried onto the hook line

    async def test_o2_the_selector_refuses_a_dotdot_path_to_a_real_transcript(self):
        os.mkdir(os.path.join(self.tmp.name, "sub"))
        dotted = os.path.join(self.tmp.name, "sub", "..", "session.jsonl")
        self.assertTrue(os.path.isfile(dotted))
        self.assertEqual(main._remine_path_problem(dotted, "convos"), "non-absolute or contains '..'")


if __name__ == "__main__":
    unittest.main()
