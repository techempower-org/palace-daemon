"""pd#447 after the Oracle's delta read 2 (comment 8110783860).

- L1: recovery now puts ``.processing`` BEFORE the live queue, so a continuation there (``pieces`` > 0) is followed
  by a same-target repost. The pass dedup keeps the last line and only the group's highest ``drain_deferrals``, and
  the boundary dedup does the same, so the continuation's ``pieces`` was lost: the rest of the transcript waited out
  the fresh-request interval and the piece cap restarted. Both dedups now carry the group's highest ``pieces`` too.
- L2: a recovery whose lock cannot be taken appends; it never rewrites the live queue unlocked, which would drop a
  line a racing POST appended between the read and the replace.
"""

import json
import os
import threading
import unittest
from unittest.mock import patch

import main
from tests import test_drain_mine_pieces as _pieces  # the module, so its TestPieces is not collected here too
from tests.test_drain_cancel_review import _Dir, _line


def _write(path, *lines):
    with open(path, "a", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")


class TestL1APassAfterRecoveryKeepsTheContinuationsPieces(unittest.IsolatedAsyncioTestCase):
    # TestPieces' fake files and fake miner, without its own tests.
    asyncSetUp = _pieces.TestPieces.asyncSetUp
    asyncTearDown = _pieces.TestPieces.asyncTearDown
    _spawn = _pieces.TestPieces._spawn
    _queued = _pieces.TestPieces._queued
    _drain = _pieces.TestPieces._drain

    async def test_a_continuation_in_processing_keeps_its_pieces_over_a_live_repost(self):
        cont = {"payload": {"dir": self.src, "wing": "w", "mode": "convos"}, "pieces": 2, "drain_deferrals": 3}
        repost = {"payload": {"dir": self.src, "wing": "w", "mode": "convos"}}
        _write(self.queue + ".processing", json.dumps(cont))
        _write(self.queue, json.dumps(repost))
        self.partial = [1]  # still partial: the entry goes back with pieces + 1
        await self._drain(enqueue=False)
        [queued] = [q for q in self._queued() if q["payload"]["dir"] == self.src]
        self.assertEqual(queued.get("pieces"), 3)

    async def test_the_continuation_skips_the_fresh_request_interval(self):
        cont = {"payload": {"dir": self.src, "wing": "w", "mode": "convos"}, "pieces": 2}
        repost = {"payload": {"dir": self.src, "wing": "w", "mode": "convos"}}
        _write(self.queue + ".processing", json.dumps(cont))
        _write(self.queue, json.dumps(repost))
        self.partial = [0]
        with patch.object(main, "_drain_recently_mined", return_value=600.0):  # a fresh request would wait
            await self._drain(enqueue=False)
        self.assertEqual(len(self.cmds), 1, "the continuation did not run at once")


class TestL1TheBoundaryDedupCarriesPieces(_Dir):
    def test_an_older_continuation_arrival_hands_its_pieces_to_the_newer_repost(self):
        _write(self.live, _line("/t", "exchange", pieces=4, deferrals=1), _line("/t", "general"))
        keep, _absorbed, _displaced = main._rebalance_claim([], 5, self.live, self.proc)
        [(_ln, entry)] = [(ln, e) for ln, e in keep if e["payload"]["dir"] == "/t"]
        self.assertEqual((entry["payload"]["extract"], entry.get("pieces"), entry.get("drain_deferrals")),
                         ("general", 4, 1))

    def test_a_claimed_entry_takes_an_arrivals_higher_pieces(self):
        owned_line = _line("/t", "general")
        owned = [(owned_line, json.loads(owned_line))]
        _write(self.live, _line("/t", "exchange", pieces=2))
        keep, _absorbed, _displaced = main._rebalance_claim(owned, 5, self.live, self.proc)
        [(_ln, entry)] = [(ln, e) for ln, e in keep if e["payload"]["dir"] == "/t"]
        self.assertEqual(entry.get("pieces"), 2)

    def test_a_bool_is_not_a_piece_count(self):
        _write(self.live, _line("/t", "exchange", pieces=True), _line("/t", "general"))
        keep, _absorbed, _displaced = main._rebalance_claim([], 5, self.live, self.proc)
        [(_ln, entry)] = [(ln, e) for ln, e in keep if e["payload"]["dir"] == "/t"]
        self.assertIsNone(entry.get("pieces"))


class TestL2AnUnlockedRecoveryNeverRewrites(_Dir):
    def test_a_line_appended_during_an_unlocked_recovery_survives(self):
        _write(self.proc, _line("/p1"))
        _write(self.live, _line("/l1"))
        racer = _line("/racing-post")
        raced = []
        real_atomic = main._atomic_write_lines

        def append_from_another_thread():
            t = threading.Thread(target=_write, args=(self.live, racer))
            t.start()
            t.join()
            raced.append(1)

        def atomic_with_a_race(path, lines):
            if path == self.live and not raced:
                append_from_another_thread()  # lands between the read of the live queue and the replace
            return real_atomic(path, lines)

        with patch.object(main, "_pending_mines_lock", side_effect=OSError(13, "EACCES")), patch.object(
            main, "_atomic_write_lines", atomic_with_a_race
        ):
            main._recover_orphaned_processing(self.live, self.proc)
            if not raced:
                append_from_another_thread()  # the append path: the POST simply lands after it
        self.assertEqual(sorted(e["payload"]["dir"] for e in self.lines()), ["/l1", "/p1", "/racing-post"])


if __name__ == "__main__":
    unittest.main()
