"""A cancelled drain's owed lines after CodeRabbit's review of pd#447 at 66997515.

- Inline 5063513799 (Major): when a target sits both in ``.processing`` (B, absorbed at a boundary) and on the live
  queue (C, posted later), the live request is the newer one. The cancel's carrier copies C, not B, and the next
  drain's recovery puts ``.processing`` back BEFORE the live queue, so the next pass's dedup (the last line wins,
  with the group's highest ``drain_deferrals``) runs C with the count the target earned.
- Review 6518012864 (architecture, trivial): an owed continuation (``pieces`` > 0) dropped for a same-target repost
  hands its ``pieces`` to the carrier too, so the rest of the transcript resumes at once instead of waiting out the
  fresh-request interval, and the piece cap still counts from where it was.
"""

import json
import os
import unittest
from unittest.mock import patch

import main
from tests.test_drain_cancel_review import _Dir, _line


def _write(path, *lines):
    with open(path, "a", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")


class TestTheLiveRequestBeatsTheProcessingCopy(_Dir):
    def test_the_carrier_copies_the_live_request_not_the_processing_one(self):
        _write(self.proc, _line("/t", "general"))  # B: absorbed into the claim at a boundary
        _write(self.live, _line("/t", "projects"))  # C: posted during the cooldown, newer than B
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", deferrals=5)])  # A
        carried = [e for e in self.lines() if e["payload"]["dir"] == "/t"][1:]
        self.assertEqual([(e["payload"]["extract"], e.get("drain_deferrals")) for e in carried], [("projects", 5)])

    def test_the_filter_reads_processing_as_older_than_the_live_queue(self):
        _write(self.proc, _line("/t", "general"))
        _write(self.live, _line("/t", "projects"))
        [carrier] = main._drain_lines_not_superseded((self.proc, self.live), [_line("/t", "exchange", deferrals=5)])
        self.assertEqual(json.loads(carrier)["payload"]["extract"], "projects")


class TestRecoveryPutsProcessingBeforeTheLiveQueue(_Dir):
    def test_a_live_request_still_wins_after_recovery(self):
        _write(self.proc, _line("/t", "general", deferrals=2))
        _write(self.live, _line("/t", "projects"))
        self.assertEqual(main._recover_orphaned_processing(self.live, self.proc), 1)
        self.assertFalse(os.path.exists(self.proc))
        won = self.winner("/t")
        self.assertEqual((won["payload"]["extract"], won["drain_deferrals"]), ("projects", 2))

    def test_every_line_of_both_files_is_kept_in_order(self):
        _write(self.proc, _line("/p1"), _line("/p2"))
        _write(self.live, _line("/l1"), _line("/l2"))
        main._recover_orphaned_processing(self.live, self.proc)
        self.assertEqual([e["payload"]["dir"] for e in self.lines()], ["/p1", "/p2", "/l1", "/l2"])

    def test_no_live_queue_recovers_processing_alone(self):
        _write(self.proc, _line("/p1"))
        self.assertEqual(main._recover_orphaned_processing(self.live, self.proc), 1)
        self.assertEqual([e["payload"]["dir"] for e in self.lines()], ["/p1"])

    def test_a_lock_that_cannot_be_taken_still_recovers_every_line(self):
        _write(self.proc, _line("/p1"))
        _write(self.live, _line("/l1"))
        with patch.object(main, "_pending_mines_lock", side_effect=OSError(13, "EACCES")):
            self.assertEqual(main._recover_orphaned_processing(self.live, self.proc), 1)
        self.assertEqual(sorted(e["payload"]["dir"] for e in self.lines()), ["/l1", "/p1"])
        self.assertFalse(os.path.exists(self.proc))

    def test_recovery_runs_under_the_appenders_lock(self):
        _write(self.proc, _line("/p1"))
        held = []
        real = main._pending_mines_lock

        def spy(path):
            held.append(path)
            return real(path)

        with patch.object(main, "_pending_mines_lock", side_effect=spy):
            main._recover_orphaned_processing(self.live, self.proc)
        self.assertEqual(held, [self.live])


class TestTheABCSequenceRunsC(_Dir):
    def test_cancel_then_recovery_runs_the_live_request_with_the_earned_count(self):
        _write(self.proc, _line("/t", "general"))  # B in the claim
        # C live, its limit inside the payload, where replay reads it (CodeRabbit 5064316602)
        _write(self.live, json.dumps({"payload": {"dir": "/t", "wing": "w", "mode": "convos", "extract": "projects",
                                                  "limit": 7}}))
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", deferrals=5)])  # A owed
        main._recover_orphaned_processing(self.live, self.proc)  # the next drain's first step
        won = self.winner("/t")
        self.assertEqual(won["payload"]["extract"], "projects")
        self.assertEqual(won["payload"].get("limit"), 7)
        self.assertEqual(won["drain_deferrals"], 5)


class TestAContinuationHandsOverItsPieces(_Dir):
    def test_an_equivalent_repost_carries_the_continuations_pieces(self):
        _write(self.live, _line("/t", "exchange"))  # an identical background repost, no pieces
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", pieces=2)])
        won = self.winner("/t")
        self.assertEqual((won["payload"]["extract"], won.get("pieces")), ("exchange", 2))

    def test_pieces_and_deferrals_are_both_carried(self):
        _write(self.live, _line("/t", "general", deferrals=1))
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", deferrals=4, pieces=3)])
        won = self.winner("/t")
        self.assertEqual((won["payload"]["extract"], won["drain_deferrals"], won.get("pieces")), ("general", 4, 3))

    def test_a_newer_request_with_more_pieces_needs_no_carrier(self):
        _write(self.live, _line("/t", "exchange", pieces=5))
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", pieces=2)])
        self.assertEqual(len(self.lines()), 1)

    def test_a_bool_is_not_a_piece_count(self):
        _write(self.live, _line("/t", "exchange"))
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", pieces=True)])
        self.assertEqual(len(self.lines()), 1)

    def test_two_owed_continuations_carry_the_higher_pieces(self):
        _write(self.live, _line("/t", "exchange"))
        owed = [_line("/t", "exchange", pieces=4), _line("/t", "exchange", pieces=1)]
        [carrier] = main._drain_lines_not_superseded((self.live,), owed)
        self.assertEqual(json.loads(carrier).get("pieces"), 4)


if __name__ == "__main__":
    unittest.main()
