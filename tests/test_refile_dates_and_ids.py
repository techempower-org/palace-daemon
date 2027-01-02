"""--refile leaves a drawer whose only new 'code' spans are numbers with no cue word near them.

The PIN rule replaces every digit run in a window around a PIN word: dates, times, versions, counts, flag values and
pieces of ids. Re-filing a stored drawer for such a run changes nothing that was a secret. So a 'code' span made of
digits, or of a date-time's characters (digits, spaces and ``T : . / -``), is a reason to re-file only when a cue
word is near it: within four words before it (any words between: "the PIN for the gate is 4821") or three words
after it ("4821 is the pin"), in the same sentence. The cues: pin, otp, code, passcode, passwd, password, pw, pass,
account, acct, routing, card, cvv, ssn, member, policy, confirmation, token, secret, key, login, wifi, ssid, also
plural or possessive ("PINs", "card's"), as the last part of a compound, setting or camelCase name ("door-pin",
"DB_PASSWORD", "doorPin"), as the first part of a camelCase name ("accountNumber"), run together with another cue or
"number" or "no" ("pincode", "acctno"), "social security number" / "no." / ":" and "SS#" for ssn. A raw ``\\n``
escape is left as it is. A sentence end (". ", "! ", a ';' or a blank line) closes the window; "?", ":", "no.", an
HTML entity's ';' and a cue with a period or '!' do not end one, and after a sentence that ends with "below" or ':'
the window crosses the one end or blank line that follows. A cue= or cue: label names only the token right after
it: a number joined by '-' or ':' inside that token to a part of two or more letters is part of a name, and that
label is no cue for it, unless the cue is pin, otp, code, passcode or cvv. A one-digit value of a
CONSTANT_NAME= whose last part is no cue is a flag value, never a reason. With no cue the row is counted under
``short or known shape``. The cue also wins over the shape: a date written as a PIN is one.

Each noise fixture below puts its PIN word (what makes the redactor take the run at all) in a sentence of its own.

Reasons with no cue: a grouped number (two or more groups of three or four digits joined by a dash, a space, a
slash or a dot), a run of 13 to 19 digits that passes the Luhn check, a span with any other character, and any key.
When a real code sits beside a number with no cue, the row is re-filed in full. pd#510's rules are kept: a short run
in the index line is no reason, nor is a timestamp id, and its short-PIN fixtures all carry a cue.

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
        return found[0] if found else None  # a subtest above already failed when empty

    # -- shapes that are not a reason --

    def test_an_iso_timestamp_as_a_json_value_is_not_a_reason(self):
        self.assert_left([
            'PIN reset. {"ts": "2031-04-17T09:41:27", "ok": true}',
            'PIN changed. {"ts": "2031-04-17T09:41:2"}',
            "PIN reset. Set 2031-04-17T09:41:27.123Z",
        ])

    def test_a_date_after_a_word_or_as_a_due_value_is_not_a_reason(self):
        self.assert_left([
            "Your PIN was verified. That was 2031-04-17 by the office",
            "PIN notice. Moved to new-date 2031-05-02",
            "PIN notice. Task due=2031-06-30 owner none",
            "PIN notice. Sent 2031-04-17",
        ])

    def test_a_date_time_is_never_a_code_by_its_length(self):
        self.assert_left(["PIN notice. Set 2031-04-17 09:41:27", "PIN notice. Set 2031-04-17 09"])

    def test_a_time_of_day_and_cron_fields_are_not_a_reason(self):
        self.assert_left([
            "PIN reminder. It runs at 14:35 daily",
            "PIN rotation. The cron 30 4 * * * and 17:45",
        ])

    def test_a_section_or_row_number_is_not_a_reason(self):
        self.assert_left(["PIN rules. See section 3 and row #12", "PIN notice. Item 7 of step 2"])

    def test_a_digit_run_inside_a_message_id_is_not_a_reason(self):
        self.assert_left(["PIN notice. Message id <r4417283901234567890@mail.example.org>"])

    def test_pieces_of_a_hex_id_are_not_a_reason(self):
        self.assert_left(["PIN notice. Near 3921abcd1234 and 00ff12ab34cd", "PIN notice. Near 1234abcd"])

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

    def test_a_run_that_is_no_real_date_is_not_a_reason_without_a_cue(self):
        self.assert_left(["PIN notice. Set 2031-13-45", "PIN notice. Set 1931-04-17"])
        self.assert_found(["the PIN 2031-13-45 opens it"])

    def test_a_short_pin_in_the_document_is_still_a_reason(self):
        self.assert_found(["the door PIN 415 opens the side gate"])

    def test_a_digit_run_in_a_short_hex_looking_word_is_not_a_reason_without_a_cue(self):
        self.assert_left(["PIN notice. Near 4821abc for the gate"])

    def test_a_key_is_still_a_reason(self):
        self.assert_found([f"PIN reset 2031-04-17, key {fake_key()}"], gone=fake_key())

    # -- the cue rule: the shapes a sample of stored drawers still re-filed (made-up text in each shape) --

    def test_a_whole_time_of_day_after_since_is_not_a_reason(self):
        self.assert_left([
            "PIN notice. Open since 14.05 today",
            "PIN notice. Open since 14:05 - 16:10",
            "PIN notice. Open since 14h05",
        ])

    def test_a_due_value_that_is_a_year_and_month_is_not_a_reason(self):
        self.assert_left(["PIN notice. Renewal due=2031-06 soon"])

    def test_a_short_hex_id_after_a_hash_is_not_a_reason(self):
        self.assert_left(["PIN notice. Issue #5e0c7d1 fixed"])

    def test_a_long_mail_id_glued_to_a_letter_is_not_a_reason(self):
        self.assert_left(["PIN notice. Mail r4417283901234567891 queued"])  # 19 digits that fail the Luhn check

    def test_pieces_of_an_uppercase_sortable_id_are_not_a_reason(self):
        self.assert_left(["PIN notice. Job 01HZX3K9QW7M2T5V8B4N6R1D0F done"])

    def test_a_revision_number_after_a_letter_is_not_a_reason(self):
        self.assert_left(["PIN notice. Rollout r1 shipped"])

    def test_a_count_after_a_plain_word_is_not_a_reason(self):
        self.assert_left(["PIN notice. Retries cap 6 per hour"])

    def test_a_gate_number_is_not_a_reason(self):
        self.assert_left(["PIN notice. Gate-14 opened"])

    def test_a_form_number_is_not_a_reason(self):
        self.assert_left(["PIN notice. Form FTB 568 filed"])

    def test_a_four_digit_number_with_no_cue_is_not_a_reason(self):
        self.assert_left(["PIN reminder. The gate is 4821"])

    def test_a_date_with_slashes_and_no_cue_is_not_a_reason(self):
        self.assert_left([
            "PIN notice. Renewal expires (12/31) soon",
            "PIN notice. It came 04/17 by mail",
            "PIN notice. Set 4/7 ok",
            "PIN notice. Set 04/17/2031 ok",
            "PIN notice. Set 2031/04/17 ok",
            "PIN notice. Set 04/17/2031 09:41 ok",
        ])

    # -- the cue rule's controls --

    CUES = ("pin", "otp", "code", "passcode", "passwd", "password", "pw", "pass", "account", "acct", "routing",
            "card", "cvv", "ssn", "member", "policy", "confirmation", "token", "secret", "key", "login", "wifi",
            "ssid")

    def test_a_number_right_after_each_cue_is_still_a_reason(self):
        self.assert_found([f"PIN note. The {cue} 48213" for cue in self.CUES], gone="48213")
        self.assert_found([f"PIN note. Set {cue.upper()}: 48213" for cue in self.CUES], gone="48213")

    def test_a_cue_then_is_or_number_is_still_a_reason(self):
        self.assert_found([
            "PIN note: the account no. 48213",
            "PIN note: card number 48213",
            "PIN note: the wifi password is 48213",
        ], gone="48213")

    def test_a_cue_at_the_end_of_a_setting_name_is_still_a_reason(self):
        self.assert_found(["PIN note. Set FAKE_DB_PASSWORD=48213"], gone="48213")

    def test_a_date_with_slashes_right_after_a_cue_is_still_a_reason(self):
        self.assert_found(["the PIN 04/17 opens it", "PIN note: code 2031/04/17"])

    def test_a_cued_pin_beside_a_slash_date_refiles_the_row_in_full(self):
        # the PIN is a reason; the row is re-filed with the write's whole redaction, the date with it
        hit = self.assert_found(["Your PIN is 4821, the notice came 04/17"], gone="4821")
        self.assertNotIn("04/17", hit[3])

    def test_a_cue_inside_a_longer_word_is_no_cue(self):
        self.assert_left(["PIN note. The barcode 48213", "PIN note. A keynote 48213"])

    def test_a_grouped_number_with_no_cue_is_still_a_reason(self):
        self.assert_found(["PIN note. It is 4821 7734 for the side door", "PIN note. It is 482-773-9012 on file"])

    def test_a_number_grouped_with_slashes_and_no_cue_is_still_a_reason(self):
        self.assert_found(["PIN note. It is 1234/5678/9012 on file", "PIN note. It is 4821/7734 here"])

    def test_a_slash_date_with_no_cue_is_not_grouped(self):
        # its day and month are two digits: no group of three or four, so the grouped rule leaves it a date
        self.assert_left(["PIN notice. Set 04/17/2031 ok", "PIN notice. Set 2031/04/17 ok", "PIN notice. Set 2031.04.17 ok"])

    def test_a_number_that_passes_luhn_with_no_cue_is_still_a_reason(self):
        self.assert_found(["PIN note. It is 1234567812345670 on file"], gone="1234567812345670")

    def test_a_number_that_fails_luhn_with_no_cue_is_not_a_reason(self):
        self.assert_left(["PIN note. It is 1234567812345671 on file"])

    def test_the_luhn_check_reads_13_to_19_digits(self):
        self.assert_found(["PIN note. Mail r4417283901234567898 queued"], gone="4417283901234567898")  # 19, passes
        self.assert_left(["PIN note. It is 123456781236 on file"])  # 12 digits that pass the check: no card number

    # -- more ways a cue is written --

    def test_a_json_pair_or_a_quoted_assignment_after_a_cue_is_still_a_reason(self):
        self.assert_found([
            'PIN note {"pin": "4821"}', 'PIN note {"card_pin":"4821"}', 'PIN note {"pin": 4821}',
            "PIN note pin='4821' set", 'PIN note PIN = "4821" set',
        ], gone="4821")

    def test_a_raw_line_break_escape_after_a_cue_is_still_a_reason(self):
        self.assert_found(["PIN note pin:\\n4821 ok", "PIN note PIN\\\\n4821 ok"], gone="4821")

    def test_a_plural_possessive_compound_or_camel_case_cue_is_still_a_reason(self):
        self.assert_found([
            "PIN note. The PINs: 4821", "PIN note. The card's 4821", "PIN note. The door-pin 4821",
            "PIN note. The doorPin 4821", "PIN note. The doorPin: 4821", "PIN note. Set wifi_password=48214821",
        ])

    def test_a_number_grouped_with_dots_and_no_cue_is_still_a_reason(self):
        self.assert_found(["PIN note. It is 1234.5678.9012 on file"], gone="1234.5678.9012")

    def test_every_number_in_a_list_after_a_cue_is_a_reason(self):
        self.assert_found(["PIN note pins 4821, 7734 and 5521"], gone="5521")
        self.assert_found(["PIN note pin 4821 or 7734", "PIN note the pins 4821; 7734"], gone="7734")
        # the first number of a list is a reason on its own, so the row is re-filed either way; read the later ones
        nar = psec.not_a_refile_reason
        self.assertFalse(nar("code", "5521", before="PIN note pins 4821, 7734 and ", after=""))
        self.assertFalse(nar("code", "7734", before="PIN note pin 4821 or ", after=" set"))

    def test_a_cue_up_to_four_words_before_is_still_a_reason(self):
        self.assert_found(["PIN note. The PIN for the gate is 4821", "PIN note. The pin is number 4821"], gone="4821")

    def test_a_cue_up_to_three_words_after_is_still_a_reason(self):
        self.assert_found(["PIN note. Use 4821 as the pin", "PIN note. Use 4821 (card pin) there"], gone="4821")

    def test_a_cue_farther_away_is_no_cue(self):
        self.assert_left([
            "PIN note. The pin went out to the team 2031-06",  # five words between the cue and the number
            "PIN notice. The gate 4821 was sent as PIN",  # the cue the fourth word after
        ])

    def test_a_sentence_end_closes_the_window(self):
        self.assert_left([
            "PIN slip. 9. next",
            "PIN values. #12 next",
            "The gate is 4821. PIN reminder sent",
            "PIN notice!\nThe gate is 4821",
            "PIN notice\n\nThe gate is 4821",
        ])
        self.assert_found(["PIN note: the account no. 48213"], gone="48213")  # "no." ends no sentence
        self.assert_found(["PIN note. The acct. 48213 is set"], gone="48213")  # nor does a cue's period

    def test_a_one_digit_flag_value_is_no_reason(self):
        self.assert_left(["PIN flag SECRET_NOTE_OK=1 set", "PIN check with FAKE_STRICT_MODE=1 set"])
        self.assert_found(["PIN note FAKE_DOOR_PIN=4821 set"], gone="4821")
        self.assert_found(["PIN note. Set FAKE_DOOR_PIN=7 there"])  # a one-digit value whose name ends in a cue
        self.assert_found(["PIN note FAKE_LIMIT=4821 set"], gone="4821")  # more than one digit: no flag

    def test_a_semicolon_ends_the_cue_window(self):
        self.assert_left([
            "PIN note. No tap since 12-24; a key, PIN or app password",  # the cue after, past a ';'
            "PIN note. The pin was reset; it came 12-24 by mail",  # the cue before, past a ';'
        ])
        self.assert_found(["PIN note. Set PIN: 48213"], gone="48213")  # a ':' ends nothing

    def test_a_cue_label_names_only_the_token_right_after_it(self):
        self.assert_left([
            "PIN note. Set key=gv:license-renew-2027 there",  # a number glued into the name the label names
            "PIN note. Set key: gv:license-renew-2027 there",
            'PIN note. Set {"key": "gv:license-renew-2027"} there',  # a JSON pair's name
            'PIN note. Set {\\"key\\": \\"gv:2027-renew\\"} there',  # escaped JSON, the number after a ':'
        ])
        self.assert_found([
            "PIN note. Set FAKE_DB_PASSWORD=48213", "PIN note. The PINs: 4821", "PIN note. Set pin=4821",
            "PIN note. Set key=2027-renew there",  # the number starts the token: the label's value
            "PIN note. The pin: the gate 4821",  # a standalone number: the window of words still holds
        ])

    def test_a_grouped_number_after_a_code_label_is_still_a_reason(self):
        self.assert_found(["PIN note. code: 4821-7734"], gone="4821-7734")

    def test_a_question_mark_ends_no_cue_window(self):
        self.assert_found(["What's the PIN? 4821"], gone="4821")

    def test_a_cue_as_the_first_part_of_a_camelcase_name(self):
        self.assert_found([
            "PIN note. Set accountNumber 48213377", "PIN note. Set cardNumber 48213377",
            "PIN note. Set routingNumber 48213377", "PIN note. Set pinCode 4821",
            "PIN note. Set accountId 48213377",  # the first part alone: "id" is no cue and no "number"
        ])

    def test_a_cue_run_together_with_another(self):
        self.assert_found(["PIN note. The pincode 4821 works", "PIN note. The accountnumber 48213377 works"])
        self.assert_left(["PIN note. The passport expires 2027"])  # a cue, then no cue: no cue

    def test_social_security_alone_is_no_cue(self):
        self.assert_left(["PIN note. The social security office opened 2027-01-05"])

    def test_the_ssn_cue_written_out(self):
        self.assert_found([
            "PIN note. My social security number 123-45-6789 is on file",
            "PIN note. My social security no. 123-45-6789 is on file",
        ], gone="123-45-6789")

    def test_an_html_entity_semicolon_ends_no_cue_window(self):
        self.assert_found([
            "PIN&nbsp;4821", "the PIN is &quot;4821&quot;", "the PIN is &#39;4821&#39;",
            "4821&#x27; is my PIN",  # the cue after, past an entity's ';'
        ], gone="4821")

    def test_the_ssn_cue_as_a_label_or_with_a_hash(self):
        self.assert_found([
            "PIN note. My social security: 123-45-6789 is on file",
            "PIN note. My SS# 123-45-6789 is on file", "PIN note. My SSN# 123-45-6789 is on file",
            "PIN note. My SS # 123-45-6789 is on file", "PIN note. My SSN # 123-45-6789 is on file",
        ], gone="123-45-6789")

    def test_account_no_run_together_or_spaced(self):
        self.assert_found([
            "PIN note. The acctno 48213377 works", "PIN note. The accountno 48213377 works",
            "PIN note. The acct no 48213377 works", "PIN note. The account no 48213377 works",
        ], gone="48213377")

    def test_a_cue_word_then_an_exclamation_mark_ends_no_window(self):
        self.assert_found(["PIN! 4821"], gone="4821")

    def test_no_then_an_exclamation_mark_still_ends_the_window(self):
        # only "no." is an abbreviation; "no!" is an answer and ends its sentence
        self.assert_left(["Is that the PIN? no! 4821 is the room"])
        self.assert_found(["Is that the PIN? no. 4821 is the room"], gone="4821")

    def test_the_window_crosses_one_end_after_a_pointer(self):
        self.assert_found([
            "Your PIN is shown below.\n\n**4821**", "Your PIN:\n\n4821",
            "Your PIN is shown below. 4821",  # the one sentence end after a pointer, with no blank line
        ], gone="4821")
        self.assert_left(["The PIN was reset.\n\nRoom 4821"])  # no pointer: the blank line ends the window
        # one blank line only (the redactor takes no number this far, so the judge is asked directly)
        self.assertTrue(psec.not_a_refile_reason("code", "4821", before="Your PIN is shown below.\n\nSee it.\n\n"))
        self.assertTrue(psec.not_a_refile_reason("code", "4821", before="PIN below.\n\nSee below:\n\n"))  # two pointers

    def test_a_label_of_a_value_cue_names_a_value_whatever_its_token(self):
        self.assert_found(["PIN note. Set pin: gate-4821", "PIN note. Set passcode=door-4821"], gone="4821")
        self.assert_found(["PIN note. Set pin=x-4821", "PIN note. Set key=x-4821"], gone="4821")  # one letter: no name
        self.assert_left(["PIN note. Set account: CHK-12345678", "PIN note. Set wifi=home-83726451"])

    def test_a_key_shape_after_a_key_label_is_still_a_reason(self):
        self.assert_found([f"PIN note. Set key={fake_key()} there"], gone=fake_key())

    def test_a_grouped_number_inside_a_labelled_name_is_still_a_reason(self):
        self.assert_found(["PIN note. Set key=gv:1234-5678-9012 there"], gone="1234-5678-9012")

    def test_not_a_reason_without_its_context_is_a_reason(self):
        # a caller that passes no context gets the safe answer: no cue can be seen, so the span is kept a reason
        nar = psec.not_a_refile_reason
        self.assertFalse(nar("code", "4821") or nar("code", "14"))
        self.assertTrue(nar("code", "4821", before="the gate is ", after=""))
        self.assertFalse(nar("code", "4821", before="the PIN ", after=""))
        self.assertFalse(nar("code", "AB12CD", before="the gate is ", after=""))  # letters: not a number, a reason


if __name__ == "__main__":
    unittest.main()
