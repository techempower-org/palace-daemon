"""A cancelled drain's owed lines after Oracle round 1 on pd#447 (comment 8105201915), one test per finding.

- L1: an error raised as the pending-mines lock exits is logged, never let out of the cancel write (it would replace
  the CancelledError and the pass would swallow it, the #445 r5 shape).
- L2: Q1 a lock that cannot be taken still writes the owed lines · Q6 two owed lines for one target keep the
  higher count · Q7 the newer request is the LAST line on disk · Q5 a bool is not a deferral count.
- L3 (cross-PR with #403): a re-mine pass line on disk never supersedes an owed hook line.
"""

import contextlib
import json
import unittest
from unittest.mock import patch

import main
from tests.test_drain_cancel_review import _Dir, _line


class TestL1AnErrorAtUnlockStaysInside(_Dir):
    def test_an_error_raised_as_the_lock_exits_is_logged_not_raised(self):
        @contextlib.contextmanager
        def lock_failing_on_exit(_path):
            yield
            raise OSError(5, "EIO on unlock/close")

        with patch.object(main, "_pending_mines_lock", side_effect=lock_failing_on_exit), \
                self.assertLogs(main._log, level="ERROR"):
            main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t")])  # must not raise
        self.assertEqual([e["payload"]["dir"] for e in self.lines()], ["/t"])  # and the line was written


class TestL2(_Dir):
    def test_q1_a_lock_that_cannot_be_taken_still_writes_the_owed_lines(self):
        with patch.object(main, "_pending_mines_lock", side_effect=OSError(13, "EACCES")):
            main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/a")])
        self.assertEqual([e["payload"]["dir"] for e in self.lines()], ["/a"])

    def test_q6_two_owed_lines_for_one_target_keep_the_higher_count(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/t", "general") + "\n")
        owed = [_line("/t", "exchange", deferrals=5), _line("/t", "exchange", deferrals=2)]
        kept = main._drain_lines_not_superseded((self.live,), owed)
        self.assertEqual([json.loads(ln).get("drain_deferrals") for ln in kept], [5])

    def test_q7_the_newer_request_is_the_last_line_on_disk(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/t", "general") + "\n" + _line("/t", "projects") + "\n")
        [carrier] = main._drain_lines_not_superseded((self.live,), [_line("/t", "exchange", deferrals=3)])
        self.assertEqual(json.loads(carrier)["payload"]["extract"], "projects")

    def test_q5_a_bool_is_not_a_deferral_count(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/t", "general") + "\n")
        self.assertEqual(main._drain_lines_not_superseded((self.live,), [_line("/t", deferrals=True)]), [])


class TestL3ARemineLineNeverSupersedesAHookLine(_Dir):
    def test_an_owed_hook_line_is_kept_over_a_remine_line_on_disk(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/x", "general", deferrals=4, origin="remine") + "\n")
        hook = json.loads(_line("/x", "exchange"))
        hook["payload"]["limit"] = 7  # where a hook request carries its limit
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [json.dumps(hook)])
        won = self.winner("/x")  # the last line wins on main, and #403's dedup prefers the hook either way round
        self.assertIsNone(won.get("origin"))
        self.assertEqual((won["payload"]["extract"], won["payload"]["limit"]), ("exchange", 7))
        self.assertEqual(won["drain_deferrals"], 4)

    def test_an_owed_remine_line_is_still_superseded_by_a_newer_line(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/x", "general") + "\n")
        kept = main._drain_lines_not_superseded((self.live,), [_line("/x", "exchange", origin="remine")])
        self.assertEqual(kept, [])


class TestR2ANewerHookLineBehindARemineLineStillWins(_Dir):
    """Oracle r2 on #447 (comment 8106417657): the owed line is compared with the last NON-remine disk line."""

    def _disk(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/x", "general") + "\n")  # the newer request
            f.write(_line("/x", "closets", origin="remine") + "\n")  # a re-mine line queued after it

    def test_an_older_owed_hook_line_does_not_beat_a_newer_hook_line_behind_a_remine_line(self):
        self._disk()
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/x", "exchange", deferrals=5)])
        won = self.winner("/x")
        self.assertIsNone(won.get("origin"))
        self.assertEqual(won["payload"]["extract"], "general")  # the newer request runs
        self.assertEqual(won["drain_deferrals"], 5)  # with the owed line's earned count

    def test_the_owed_line_is_dropped_against_the_newer_hook_line(self):
        self._disk()
        kept = main._drain_lines_not_superseded((self.live,), [_line("/x", "exchange")])
        self.assertEqual(kept, [])

    def test_a_carrier_copies_the_newer_hook_line_not_the_remine_line(self):
        self._disk()
        [carrier] = main._drain_lines_not_superseded((self.live,), [_line("/x", "exchange", 6, origin="remine")])
        entry = json.loads(carrier)
        self.assertEqual((entry["payload"]["extract"], entry.get("origin"), entry["drain_deferrals"]),
                         ("general", None, 6))

    def test_remine_lines_alone_on_disk_still_keep_the_owed_hook_line(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/x", "general", origin="remine") + "\n")
            f.write(_line("/x", "closets", origin="remine") + "\n")
        hook = _line("/x", "exchange")
        self.assertEqual(main._drain_lines_not_superseded((self.live,), [hook]), [hook])

    def test_an_owed_remine_line_behind_remine_lines_alone_is_carried_on_the_last_one(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/x", "general", origin="remine") + "\n")
            f.write(_line("/x", "closets", origin="remine") + "\n")
        [carrier] = main._drain_lines_not_superseded((self.live,), [_line("/x", "exchange", 6, origin="remine")])
        entry = json.loads(carrier)
        self.assertEqual((entry["payload"]["extract"], entry["drain_deferrals"]), ("closets", 6))


if __name__ == "__main__":
    unittest.main()
