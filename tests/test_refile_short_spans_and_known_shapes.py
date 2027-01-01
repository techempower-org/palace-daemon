"""--refile judges a change by what it takes out, not by the placeholder kind alone.

A drawer is re-filed when a write today would store it differently. Two things made that count noise:

* a metadata value (``aaak_source``, the compressed index line) whose only change is a one- to three-digit run
  after a word like "code" or "PIN": the one-time-code rule, as a write applies it today, takes "exit code 2";
* two shapes the full redactor takes that are not secrets: a timestamp id (``YYYYMMDD-HHMMSS-NN``) after a
  cue, and a path (``src/fakeName/Fake123Name``) read as an encoded value.

A short run in the document itself stays a reason (it may be a real short PIN or card code, and the judge never
sees the cue that made the redactor take it), and so does any token: a label shape is also how people write
passphrases.

Such a change is not a reason to re-file: the row is left as it is and counted under ``refused`` as
``short or known shape``. Whenever the same change takes out anything else (a key, a longer code, a token with a
random segment), the row is re-filed with the full redaction, short spans included, exactly as before.

The real redactor, with HOME an empty directory (never this host's config or vault); every value is a fake built
here. No database.
"""

from __future__ import annotations

import collections
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

_spec = importlib.util.spec_from_file_location("check_palace_secrets", CHECKS / "palace_secrets.py")
psec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(psec)

NOT_A_REASON = "short or known shape"


def fake_key(tail: str = "FAKE2345FAKE6789") -> str:
    return "AK" + "IA" + tail


def meta(**extra) -> dict:
    from mempalace.redact import redact_metadatas

    base = {"wing": "fake", "room": "sessions", "filed_at": "2026-12-24T10:00:00-08:00", "chunk_index": 0}
    return redact_metadatas([{**base, **extra}])[0]


def row(did, m, doc="a plain line about nothing"):
    return (did, "fake", doc, m, "a", "b", "c")


class ShortSpansAndKnownShapes(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMPALACE_", "XDG_"))}
        p = mock.patch.dict(os.environ, {**env, "HOME": home.name}, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def judge(self, rows):
        refused = collections.Counter()
        return psec.judge_refile("mempalace_drawers", rows, psec.full_redactor(), refused), refused

    def assert_left(self, rows, n=1):
        found, refused = self.judge(rows)
        self.assertEqual(found, [])
        self.assertEqual(refused[NOT_A_REASON], n)

    def assert_found(self, rows, gone=None):
        found, refused = self.judge(rows)
        self.assertEqual(len(found), 1, found)
        self.assertEqual(refused[NOT_A_REASON], 0)
        if gone is not None:
            self.assertNotIn(gone, found[0][3] + repr(found[0][4]))
        return found[0]

    # -- the short-span rule: one to three digits after a cue is not a re-file reason --

    def test_short_code_runs_in_a_metadata_value_alone_are_not_a_reason(self):
        m = {**meta(), "aaak_source": "DEC|exit code 2 then code 17 and PIN 415 ok"}  # as an older write stored it
        self.assert_left([row("d1", m)])

    def test_a_four_digit_run_in_a_metadata_value_is_still_a_reason(self):
        m = {**meta(), "aaak_source": "DEC|exit code 2 then PIN 4150 ok"}
        self.assert_found([row("d1", m)], gone="4150")

    def test_short_code_runs_in_another_metadata_key_are_still_a_reason(self):
        m = {**meta(), "note": "DEC|exit code 2 then code 17 and PIN 415 ok"}
        self.assert_found([row("d1", m)])

    def test_short_code_runs_in_the_document_are_still_a_reason(self):
        self.assert_found([row("d1", meta(), doc="DEC|exit code 2 then code 17 and PIN 415 ok")])
        self.assert_found([row("d2", meta(), doc="the door PIN 415 opens the side gate")])

    def test_a_six_digit_code_is_still_a_reason(self):
        self.assert_found([row("d1", meta(), doc="the verification code: 482113 came by text")], gone="482113")

    def test_a_placeholder_the_document_already_held_is_not_a_reason(self):
        m = {**meta(), "aaak_source": "DEC|[redacted token] then code 17 and PIN 415 ok"}
        self.assert_left([row("d1", m)])

    def test_a_short_run_beside_a_real_secret_is_refiled_in_full(self):
        m = {**meta(), "aaak_source": "DEC|exit code 2 then code 17 and PIN 415 ok"}
        hit = self.assert_found([row("d1", m, doc=f"the key {fake_key()} was here")], gone=fake_key())
        self.assertNotIn("PIN 415", hit[4]["aaak_source"])  # the write's whole redaction, short spans too

    # -- three shapes that are not secrets --

    def test_a_timestamp_id_after_a_cue_is_not_a_reason(self):
        self.assert_left([row("d1", meta(), doc="the passcode 20261101-093015-07 run finished")])

    def test_a_timestamp_shape_that_is_no_date_is_still_a_reason(self):
        self.assert_found([row("d1", meta(), doc="the passcode 20261399-993015-07 run finished")])

    def test_a_label_shaped_token_is_still_a_reason(self):
        self.assert_found([row("d1", meta(), doc="set FAKE_LABEL-2026_Status here")])

    def test_a_label_with_a_random_segment_is_still_a_reason(self):
        self.assert_found([row("d1", meta(), doc="set FAKE_Xk9qB4-2026_Status here")])
        self.assert_found([row("d2", meta(), doc="set Xk9Q_qB4L-7zR2_pW4mZ here")])

    def test_a_path_read_as_an_encoded_value_is_not_a_reason(self):
        self.assert_left([row("d1", meta(), doc="key: src/fakeName/Fake123Name")])

    def test_a_slashed_value_with_random_case_is_still_a_reason(self):
        self.assert_found([row("d1", meta(), doc="key: sR9/xKQpZ/aB3c7Wd1eQ")])  # gitleaks:allow (synthetic shape)

    # -- splits: each chunk is judged by what it loses --

    def test_a_split_whose_only_change_is_a_short_run_is_left(self):
        rows = [
            row(f"p_c{i}", {**meta(parent_drawer_id="p", split_total=2, chunk_index=i),
                            "aaak_source": ("DEC|exit code 2 then code 17 and PIN 415 ok" if i else "DEC|a first half")})
            for i in range(2)
        ]
        self.assert_left(rows)

    def test_a_split_with_a_real_secret_in_one_chunk_is_refiled(self):
        rows = [
            row(f"p_c{i}", meta(parent_drawer_id="p", split_total=2, chunk_index=i),
                doc=(f"the key {fake_key()} was here" if i else "a plain first half"))
            for i in range(2)
        ]
        found, refused = self.judge(rows)
        self.assertEqual([h[1] for h in found], ["p_c1"])
        self.assertEqual(refused[NOT_A_REASON], 0)

    def test_a_code_cut_across_chunks_is_refiled_in_every_chunk_it_touches(self):
        # the head keeps three digits of a six-digit code: a short span on its own, but one half of a straddle
        docs = ["the verification code: 482", "113 came by text"]
        rows = [row(f"p_c{i}", meta(parent_drawer_id="p", split_total=2, chunk_index=i), doc=docs[i]) for i in range(2)]
        found, refused = self.judge(rows)
        self.assertEqual(sorted(h[1] for h in found), ["p_c0", "p_c1"], found)
        self.assertEqual(refused[NOT_A_REASON], 0)
        self.assertNotIn("482", found[0][3] if found[0][1] == "p_c0" else found[1][3])

    def test_a_straddle_whose_head_looks_like_a_known_shape_is_refiled_in_every_chunk(self):
        # the head chunk keeps a path-shaped part of a longer value: on its own it would pass the path rule
        docs = ["key: src/fakeName/Fake123Name", "/moreName then plain text"]
        rows = [row(f"p_c{i}", meta(parent_drawer_id="p", split_total=2, chunk_index=i), doc=docs[i]) for i in range(2)]
        found, refused = self.judge(rows)
        self.assertEqual(sorted(h[1] for h in found), ["p_c0", "p_c1"], found)
        self.assertEqual(refused[NOT_A_REASON], 0)

    def test_a_cut_across_chunks_is_refiled_when_both_chunks_gain_a_placeholder(self):
        # the tail also gains its own code, so neither chunk shows the "straddle" kind; the crossing still counts
        docs = ["the passcode 20261101-093015", "-07123 then PIN 4150 ok"]
        rows = [row(f"p_c{i}", meta(parent_drawer_id="p", split_total=2, chunk_index=i), doc=docs[i]) for i in range(2)]
        found, refused = self.judge(rows)
        self.assertEqual(sorted(h[1] for h in found), ["p_c0", "p_c1"], found)
        self.assertEqual(refused[NOT_A_REASON], 0)

    def test_refile_split_reports_the_chunks_a_crossing_touches(self):
        crossed = []
        psec.refile_split(["the passcode 20261101-093015", "-07123 then PIN 4150 ok"], psec.full_redactor(), crossed)
        self.assertEqual(sorted(set(crossed)), [0, 1])
        crossed = []
        psec.refile_split(["the key " + fake_key() + " here", " and a plain tail"], psec.full_redactor(), crossed)
        self.assertEqual(crossed, [])

    # -- the rule sees only what a placeholder stands for --

    def test_not_a_reason_reads_each_span(self):
        nar = psec.not_a_refile_reason
        self.assertTrue(nar("code", "7", in_index=True) and nar("code", "17", in_index=True)
                        and nar("code", "415", in_index=True))
        self.assertFalse(nar("code", "7") or nar("code", "415"))  # in the document: a reason
        self.assertFalse(nar("code", "4821") or nar("code", "17a") or nar("code", ""))
        self.assertTrue(nar("code", "20261101-093015-07") and nar("code", "20261101-093015"))
        self.assertFalse(nar("code", "20261301-093015-07") or nar("code", "19991101-093015-07"))
        self.assertFalse(nar("token", "FAKE_LABEL-2026_Status") or nar("token", "FAKE_Xk9qB4-2026_Status"))
        self.assertTrue(nar("encoded", "src/fakeName/Fake123Name"))
        self.assertFalse(nar("encoded", "sR9/xKQpZ/aB3c7Wd1eQ") or nar("encoded", "src/fake+Name/Fake123Name=")
                         or nar("encoded", "src/fakeName") or nar("encoded", "src/fa4ke/Name12"))
        self.assertFalse(nar("assignment", "7") or nar("vault listed", "src/fakeName/Fake123Name"))


if __name__ == "__main__":
    unittest.main()
