"""--refile leaves a drawer whose only new 'code' spans are dates, times, section numbers or pieces of an id.

The PIN rule replaces every digit run in a window around a PIN word, years and amounts included (bound in the
safe direction at write time). Re-filing a stored drawer for such a run changes nothing that was a secret, so these
shapes are not a reason to re-file, and the row is counted under ``short or known shape``:

* a run that starts with a real calendar date, YYYY-MM-DD in 2000-2099, and holds nothing but digits, spaces and
  ``T : . -`` after it (a date, or a date-time of any tail length: a date-time is never a code by its length);
* a one- or two-digit run that is a field of a time (beside ``:`` or after a date's ``T``), a cron field, or a
  number after section / row / item / step / line / part / chapter / ``#``;
* a digit run inside a ``<...@...>`` message id;
* a digit run glued to a-f letters inside one hex token of 8 or more characters (an id's fragment).

Still reasons: a 4-8 digit code after its cue, a grouped PIN or account number, a short PIN in the document
(pd#510's rule), a run that is no real date, a digit run in a short hex-looking word, and any key. When a real code
sits beside one of these shapes, the row is re-filed in full.

The real redactor, with HOME an empty directory (never this host's config or vault). Every value is made up here.
No database.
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

_spec = importlib.util.spec_from_file_location("check_palace_secrets_dates", CHECKS / "palace_secrets.py")
psec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(psec)

NOT_A_REASON = "short or known shape"


def fake_key(tail: str = "FAKE2345FAKE6789") -> str:
    return "AK" + "IA" + tail


def meta() -> dict:
    from mempalace.redact import redact_metadatas

    return redact_metadatas([{"wing": "fake", "room": "sessions", "filed_at": "2026-12-24T10:00:00-08:00"}])[0]


def row(did, doc):
    return (did, "fake", doc, meta(), "a", "b", "c")


class DatesTimesAndIds(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMPALACE_", "XDG_"))}
        p = mock.patch.dict(os.environ, {**env, "HOME": home.name}, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def judge(self, doc):
        refused = collections.Counter()
        found = psec.judge_refile("mempalace_drawers", [row("d1", doc)], psec.full_redactor(), refused)
        return found, refused

    def assert_left(self, docs):
        for doc in docs:
            with self.subTest(doc=doc):
                self.assertNotEqual(psec.full_redactor()(doc), doc, "the fixture must give the redactor a change")
                found, refused = self.judge(doc)
                self.assertEqual(found, [], f"re-filed for: {[h[5] for h in found]}")
                self.assertEqual(refused[NOT_A_REASON], 1)

    def assert_found(self, docs, gone=None):
        for doc in docs:
            with self.subTest(doc=doc):
                found, refused = self.judge(doc)
                self.assertEqual(len(found), 1, f"left: {dict(refused)}")
                self.assertEqual(refused[NOT_A_REASON], 0)
                if gone is not None:
                    self.assertNotIn(gone, found[0][3])

    # -- shapes that are not a reason --

    def test_an_iso_timestamp_as_a_json_value_is_not_a_reason(self):
        self.assert_left([
            'PIN reset {"ts": "2031-04-17T09:41:27", "ok": true}',
            '{"note": "PIN changed", "ts": "2031-04-17T09:41:2"}',
            "PIN set 2031-04-17T09:41:27.123Z",
        ])

    def test_a_date_after_a_word_or_as_a_due_value_is_not_a_reason(self):
        self.assert_left([
            "Your PIN was verified 2031-04-17 by the office",
            "PIN moved to new-date 2031-05-02",
            "PIN task due=2031-06-30 owner none",
            "PIN notice sent 2031-04-17",  # in a PIN word's window, but after another word: the date is a date
        ])

    def test_a_date_time_is_never_a_code_by_its_length(self):
        self.assert_left(["PIN set 2031-04-17 09:41:27", "PIN set 2031-04-17 09"])

    def test_a_time_of_day_and_cron_fields_are_not_a_reason(self):
        self.assert_left([
            "PIN reminder at 14:35 daily",
            "PIN rotation cron 30 4 * * * and 17:45",
        ])

    def test_a_section_or_row_number_is_not_a_reason(self):
        self.assert_left(["PIN rules: see section 3 and row #12", "PIN item 7 of step 2"])

    def test_a_digit_run_inside_a_message_id_is_not_a_reason(self):
        self.assert_left(["PIN notice, message id <r4417283901234567890@mail.example.org>"])

    def test_pieces_of_a_hex_id_are_not_a_reason(self):
        self.assert_left(["PIN near 3921abcd1234 and 00ff12ab34cd", "PIN near 1234abcd"])  # eight characters is an id

    # -- controls: still a reason --

    def test_a_code_after_its_cue_is_still_a_reason(self):
        self.assert_found(["Your PIN is 48213", "the passcode 7319 for the gate"])
        self.assert_found(["is your Google verification code 731904"], gone="731904")

    def test_a_grouped_pin_or_account_number_is_still_a_reason(self):
        self.assert_found(["Your PIN is 4821-7734", "PIN 4821, account number 1234-5678-9012"])

    def test_a_real_pin_beside_a_date_is_still_a_reason(self):
        self.assert_found(["Your PIN is 4821, changed on 2031-04-17", "PIN 4821 stored in 3921abcd1234 section 3"],
                          gone="4821")

    def test_a_date_right_after_pin_otp_or_code_is_still_a_reason(self):
        # the label wins over the parse: a value written as a PIN, one-time code or code is one, whatever it looks like
        self.assert_found([
            "Your PIN is 2031-04-17",
            "PIN card: otp 2031-04-17",
            "PIN reset, code: 2031-04-17T09:41:27",
        ])

    def test_a_run_that_is_no_real_date_is_still_a_reason(self):
        self.assert_found(["PIN set 2031-13-45", "PIN set 1931-04-17"])

    def test_a_short_pin_in_the_document_is_still_a_reason(self):
        self.assert_found(["the door PIN 415 opens the side gate"])

    def test_a_digit_run_in_a_short_hex_looking_word_is_still_a_reason(self):
        # not right after the PIN word (the label would keep it a reason on its own); seven hex characters: no id
        self.assert_found(["PIN near 4821abc for the gate"])

    def test_a_key_is_still_a_reason(self):
        self.assert_found([f"PIN reset 2031-04-17, key {fake_key()}"], gone=fake_key())


if __name__ == "__main__":
    unittest.main()
