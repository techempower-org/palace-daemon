"""A cancelled drain's owed lines after the CodeRabbit review of pd#447.

- 5050469900: the superseded filter and the requeue append run under the pending-mines lock, so a /mine POST for the
  same target cannot land between them and lose to the older owed line.
- 5050900523: only a real dict payload is keyed; ``[]``, ``""``, ``0``, ``false`` or ``null`` keep the owed line and
  supersede nothing.
- architecture (minor, review 6501411341): an owed line dropped for a newer same-target request hands its higher
  ``drain_deferrals`` to that request, so the target keeps the priority it earned.
"""

import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import main


def _line(dir_, extract="exchange", deferrals=None, **extra):
    entry = {"payload": {"dir": dir_, "wing": "w", "mode": "convos", "extract": extract}, **extra}
    if deferrals is not None:
        entry["drain_deferrals"] = deferrals
    return json.dumps(entry)


class _Dir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pd447-")
        self.addCleanup(self._tmp.cleanup)
        self.live = os.path.join(self._tmp.name, "pending-mines.jsonl")
        self.proc = self.live + ".processing"

    def lines(self):
        if not os.path.exists(self.live):
            return []
        with open(self.live, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def winner(self, dir_):
        """What the next pass's dedup runs for ``dir_``: the last line, with the group's highest deferral count."""
        group = [e for e in self.lines() if e["payload"]["dir"] == dir_]
        last = dict(group[-1])
        last["drain_deferrals"] = max(int(e.get("drain_deferrals", 0) or 0) for e in group)
        return last


class TestThePostCannotSlipBetweenFilterAndAppend(_Dir):
    def test_a_post_racing_the_cancel_write_still_wins(self):
        real = main._drain_lines_not_superseded
        threads = []

        def filter_then_race(files, lines):
            kept = real(files, lines)
            t = threading.Thread(target=main._append_pending_mine_line, args=(self.live, _line("/t", "general")))
            t.start()
            t.join(0.5)  # unlocked, the POST lands now, before the owed append
            threads.append(t)
            return kept

        with patch.object(main, "_drain_lines_not_superseded", side_effect=filter_then_race):
            main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange")])
        for t in threads:
            t.join(5)
        self.assertEqual(self.winner("/t")["payload"]["extract"], "general")


class TestOnlyADictPayloadIsKeyed(_Dir):
    def test_an_owed_line_with_a_non_dict_payload_is_kept(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(json.dumps({}) + "\n")  # keys as (None, None, "convos") if a fallback makes it a dict
        for payload in ([], "", 0, False, None):
            with self.subTest(payload=payload):
                owed = [json.dumps({"payload": payload})]
                self.assertEqual(main._drain_lines_not_superseded((self.live,), owed), owed)

    def test_a_disk_line_with_a_non_dict_payload_supersedes_nothing(self):
        owed = [json.dumps({"payload": {}})]  # a keyable entry: (None, None, "convos")
        for payload in ([], "", 0, False, None):
            with self.subTest(payload=payload):
                with open(self.live, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"payload": payload}) + "\n")
                self.assertEqual(main._drain_lines_not_superseded((self.live,), owed), owed)


class TestTheEarnedPriorityIsKept(_Dir):
    def test_a_dropped_owed_line_hands_its_deferral_count_to_the_newer_request(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/t", "general") + "\n")  # the newer repost, no count yet
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", deferrals=4)])
        won = self.winner("/t")
        self.assertEqual(won["payload"]["extract"], "general")  # the newer request still wins
        self.assertEqual(won["drain_deferrals"], 4)  # with the count the target earned

    def test_the_handoff_works_when_the_newer_request_sits_in_processing(self):
        with open(self.proc, "w", encoding="utf-8") as f:
            f.write(_line("/t", "general", deferrals=1) + "\n")
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", deferrals=4)])
        carried = [e for e in self.lines() if e["payload"]["dir"] == "/t"]
        self.assertEqual([(e["payload"]["extract"], e.get("drain_deferrals")) for e in carried], [("general", 4)])

    def test_nothing_extra_is_written_when_the_newer_request_has_the_higher_count(self):
        with open(self.live, "w", encoding="utf-8") as f:
            f.write(_line("/t", "general", deferrals=5) + "\n")
        main._drain_write_owed_on_cancel(self.live, self.proc, [], [_line("/t", "exchange", deferrals=2)])
        self.assertEqual(len(self.lines()), 1)


if __name__ == "__main__":
    unittest.main()
