"""A boundary whose ``.processing`` rewrite fails hands its arrivals back (#462), also the one that took a re-mine
line's place (pd#403): that arrival is not mined in this pass as well, and the re-mine line it replaced returns."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import main


def _entry(d="/a", **extra):
    return {"payload": {"dir": d, "wing": "w", "mode": "convos"}, **extra}


class TestHandBackOverAReMineLine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.queue = os.path.join(self.tmp.name, "q")
        self.proc = self.queue + ".processing"
        self.remine = _entry(origin=main._REMINE_ORIGIN)
        self.owned = [(json.dumps(self.remine), self.remine)]

    def arrive(self, *entries):
        with open(self.queue, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e) + "\n" for e in entries)

    def queued(self):
        if not os.path.exists(self.queue):
            return []
        with open(self.queue, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f]

    def rebalance(self, budget=5, written=True):
        real = main._write_processing
        with patch.object(main, "_write_processing", side_effect=lambda *a: real(*a) if written else False):
            return main._rebalance_claim(self.owned, budget, self.queue, self.proc)

    def test_a_request_takes_the_re_mine_lines_place(self):
        self.arrive(_entry(limit=3))
        keep, absorbed, displaced = self.rebalance()
        self.assertEqual([e for _ln, e in keep], [_entry(limit=3)])
        self.assertEqual((absorbed, displaced, self.queued()), (0, [], []))

    def test_a_failed_rewrite_returns_the_re_mine_line_and_hands_the_request_back(self):
        self.arrive(_entry(limit=3), _entry("/b"))
        keep, absorbed, displaced = self.rebalance(written=False)
        self.assertEqual([e for _ln, e in keep], [self.remine])
        self.assertEqual((absorbed, displaced), (0, []))
        self.assertEqual(self.queued(), [_entry(limit=3), _entry("/b")])

    def test_so_does_one_past_the_cap(self):
        other = _entry("/c", drain_deferrals=99)
        self.owned.append((json.dumps(other), other))
        self.arrive(_entry(limit=3))
        keep, _absorbed, displaced = self.rebalance(budget=1, written=False)
        self.assertEqual([e for _ln, e in keep], [other])
        self.assertEqual([e for _ln, e in displaced], [self.remine])
        self.assertEqual(self.queued(), [_entry(limit=3)])

    def test_junk_counts_on_either_side_are_no_error(self):
        for ours, theirs in (("x", [1]), (2, "x"), ({}, 2)):
            with self.subTest(ours=ours, theirs=theirs):
                line = _entry(origin=main._REMINE_ORIGIN, drain_deferrals=ours)
                self.owned = [(json.dumps(line), line)]
                self.arrive(_entry(drain_deferrals=theirs))
                want = max(main._entry_deferrals(line), main._entry_deferrals({"drain_deferrals": theirs}))
                keep, _absorbed, _displaced = self.rebalance()
                self.assertEqual(len(keep), 1)
                self.assertEqual(main._entry_deferrals(keep[0][1]), want)


if __name__ == "__main__":
    unittest.main()
