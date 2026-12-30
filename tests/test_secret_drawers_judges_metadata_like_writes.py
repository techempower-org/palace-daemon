"""CHECK palace-secret-drawers judges a drawer's metadata with the write path's own rules (Flow 0346b107).

A write goes through ``mempalace.redact.redact_metadatas``, which keeps digests and ids it knows by their key (a
64-hex ``source_key``, a bundle's comma-joined ``content_hash``, ``*_hash``) and skips the broad shapes on identity
fields. The check ran the full ``redact()`` on each string, so a drawer just as a write stored it read as raw text
that "a writer skipped redaction" on.

The real redactor, with HOME an empty directory (never this host's config or vault); every value is a fake built
here, and the database is a fake.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

_spec = importlib.util.spec_from_file_location("check_secret_drawers", CHECKS / "secret_drawers.py")
sd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sd)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


FAKE_KEY = "AK" + "IA" + "FAKE2345FAKE6789"
# Made at run time, in the shape the broad token rule takes: letters of both cases and digits.
TOKEN = base64.b64encode(hashlib.sha256(b"a made-up value").digest()).decode().translate({43: "x", 47: "y", 61: None})[:32]
PATH = "/home/fakeuser/.claude/projects/-home-fakeuser-Projects-Fake7Palace2Notes/0a1b2c3d-fake.jsonl"
KEPT = {
    "source_key": digest("path"),
    "content_hash": digest("one"),
    "bundle_hash": digest("one") + "," + digest("two"),
    "source_file": PATH,
    "source_path": PATH,
    "drawer_id": "drawer_fake_sessions_" + digest("drawer")[:32],
    "nested": {"file_sha256": digest("file")},
}


class LikeWrites(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMPALACE_", "XDG_", "PALACE_"))}
        p = mock.patch.dict(os.environ, {**env, "HOME": home.name}, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def check(self, *metas, doc="a plain line"):
        """The CHECK line body() writes over drawers with this metadata, filed now."""
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        rows = [("fake", now, doc, m, False, f"d{i:05d}") for i, m in enumerate(metas)]

        class Cur:
            def __init__(self, rows):
                self.rows = rows

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                pass  # the count's cursor has another name and gets no rows

            def __iter__(self):
                return iter(self.rows)

        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        conn.execute.return_value.fetchall.return_value = []
        conn.cursor.side_effect = lambda name: Cur(rows if name == "secret_drawers_mempalace_drawers" else [])
        psycopg = mock.MagicMock()
        psycopg.connect.return_value = conn
        lines = []
        with (
            mock.patch.dict(sys.modules, {"psycopg": psycopg}),
            mock.patch.object(sd, "read_var", lambda *a: "x"),
            mock.patch.object(sd, "daemon_redact_sha", lambda: None),
            mock.patch.object(sd, "daemon_start", lambda: None),
            mock.patch.object(sd, "checks_dir", lambda: self.home),
            mock.patch.object(sd, "emit", lambda _n, text: lines.append(text)),
        ):
            sd.body()
        (text,) = lines
        self.assertNotIn(FAKE_KEY, text)
        return text

    @staticmethod
    def stored(meta):
        from mempalace.redact import redact_metadatas

        return redact_metadatas([meta])[0]

    def test_a_drawer_with_a_source_key_as_a_write_stores_it_is_ok(self):
        meta = {"room": "sessions", "source_key": KEPT["source_key"]}
        self.assertEqual(self.stored(meta), meta)  # the write keeps it: the premise
        self.assertTrue(self.check(meta).startswith("CHECK palace-secret-drawers ok"))

    def test_every_digest_and_path_a_write_keeps_is_ok(self):
        for key, value in KEPT.items():
            with self.subTest(key=key):
                self.assertEqual(self.stored({key: value}), {key: value})
                self.assertIn(" ok ", self.check({key: value}))
                self.assertIn(" ok ", self.check(json.dumps({key: value})))  # metadata sent as text

    def test_a_secret_in_another_field_still_fails(self):
        for meta in ({"aaak_source": f"key {FAKE_KEY}"}, {"entities": ["x", FAKE_KEY]}, {"n": {"file_sha256": FAKE_KEY}}):
            with self.subTest(meta=list(meta)):
                text = self.check({**KEPT, **meta})
                self.assertTrue(text.startswith("CHECK palace-secret-drawers fail"), text)
                self.assertIn("1 raw", text)
                self.assertIn(".aws", text)

    def test_a_secret_in_a_key_still_fails(self):
        text = self.check({**KEPT, "more": {FAKE_KEY: "clean"}})
        self.assertIn("1 raw", text)
        self.assertIn("other_metadata.aws", text)

    def test_a_secret_in_an_identity_field_fails(self):
        # a write takes a provider key out of a path too, so one found there was never redacted
        for key in ("source_file", "source_key", "drawer_id"):
            with self.subTest(key=key):
                self.assertIn("1 raw", self.check({key: f"/home/fakeuser/{FAKE_KEY}.md"}))

    def test_a_long_hex_run_under_a_key_a_write_does_not_know_still_fails(self):
        for meta in ({"note": KEPT["source_key"]}, {"nested": {"source_key": KEPT["source_key"]}},
                     {"content_hash": [KEPT["source_key"]]}, {"source_key": KEPT["source_key"] + "00"}):
            with self.subTest(meta=meta):
                self.assertNotEqual(self.stored(meta), meta)
                self.assertIn("other_metadata.hex", self.check(meta))

    # Oracle r1 M1: a write keeps any whole hex value under an id-like key, a webhook id or a key id among them.

    def test_an_id_under_a_key_that_names_a_credential_fails(self):
        long, short = digest("a fake credential"), digest("a fake credential")[:32]
        for meta in (
            {"webhook_id": long},
            {"ha_webhook_id": long},
            {"HA_WEBHOOK_id": long},
            {"ha": {"webhook_id": long}},
            {"list": [{"deep": {"webhook_id": long}}]},
            {"api_key_id": short},
            {"api-key_id": short},
            {"apikey_id": short},
            {"client_secret_id": long},
            {"token_ids": long},
            {"password_id": long},
            {"passwd_id": long},
            {"auth_id": long},
            {"authorization_id": long},
            # the names mempalace#835 added, camelCase among them
            {"passphrase_id": long},
            {"credential_id": long},
            {"bearer_id": long},
            {"private_key_id": long},
            {"access_key_id": long},
            {"authOrigin_id": long},
            {"tokenIssued_id": long},
            {"secretArn_id": long},
        ):
            for sent in (meta, json.dumps(meta)):
                with self.subTest(meta=meta, sent=type(sent).__name__):
                    text = self.check(sent)  # a write before mempalace#835 keeps it: only the check can tell
                    self.assertTrue(text.startswith("CHECK palace-secret-drawers fail"), text)
                    self.assertIn("1 raw", text)
                    self.assertIn("other_metadata.hex", text)
                    self.assertNotIn(short, text)

    def test_an_id_inside_a_key_that_names_a_credential_fails(self):
        """mempalace#835's rule: an id at any depth inside one, a digest only directly inside."""
        h = digest("a fake credential")
        for meta in (
            {"webhook": {"id": h}},
            {"webhooks": {"living_room": {"id": h}}},
            {"webhook": [{"id": h}]},
            {"webhooks": [[{"living_room": [{"device_ids": h}]}]]},
            {"ha": {"webhooks": {"a": {"b": {"ID": h}}}}},
            {"api_key": {"sha256": h}},
            {"api_keys": [{"sha256": h}]},
        ):
            for sent in (meta, json.dumps(meta)):
                with self.subTest(meta=meta, sent=type(sent).__name__):
                    text = self.check(sent)
                    self.assertTrue(text.startswith("CHECK palace-secret-drawers fail"), text)
                    self.assertIn("1 raw", text)
                    self.assertIn("other_metadata.hex", text)
                    self.assertNotIn(h, text)

    def test_a_deeper_digest_and_an_id_outside_a_credential_stay_ok(self):
        h = digest("some content")
        for meta in (
            {"webhook": {"event": {"content_hash": h}}},
            {"webhooks": [{"event": [{"body_sha256": h, "etag": h}]}]},
            {"webhook": {"id": h[:40]}},  # a git sha under any key, as in a write
            {"ha": {"webhook": {"name": "door"}, "id": h, "room": {"id": h}}},  # beside it, not inside
            {"items": [{"webhook": {"name": "door"}}, {"id": h}]},
            {"recipe": {"inner_hash": h, "id": h}},
        ):
            for sent in (meta, json.dumps(meta)):
                with self.subTest(meta=meta, sent=type(sent).__name__):
                    self.assertEqual(self.stored(meta), meta)
                    self.assertIn(" ok ", self.check(sent))

    def test_the_names_are_the_redactors_own_when_it_has_them(self):
        import mempalace.redact as redactor

        h = digest("a fake credential")
        with mock.patch.object(redactor, "_CREDENTIAL_KEY", re.compile("zebra"), create=True):
            for meta in ({"zebra_id": h}, {"zebra": {"a": {"id": h}}}):
                with self.subTest(meta=meta):
                    self.assertIn("1 raw", self.check(meta))
            for meta in ({"webhook_id": h}, {"webhook": {"id": h}}):
                with self.subTest(meta=meta):
                    self.assertIn(" ok ", self.check(meta))

    def test_the_names_are_this_files_own_when_the_redactor_has_none(self):
        self.assertIs(sd.credential_key(types.SimpleNamespace()), sd._CREDENTIAL_KEY)
        self.assertIs(sd.credential_key(types.SimpleNamespace(_CREDENTIAL_KEY="webhook")), sd._CREDENTIAL_KEY)
        theirs = re.compile("zebra")
        self.assertIs(sd.credential_key(types.SimpleNamespace(_CREDENTIAL_KEY=theirs)), theirs)

    def test_a_token_under_a_key_that_names_a_credential_fails(self):
        for meta in ({"webhook_token": TOKEN}, {"ha": {"auth": TOKEN}}, {"api_key": FAKE_KEY}):
            with self.subTest(meta=list(meta)):
                text = self.check(meta)
                self.assertTrue(text.startswith("CHECK palace-secret-drawers fail"), text)
                self.assertNotIn(TOKEN, text)

    def test_a_digest_of_a_credential_is_not_one(self):
        """The key says what the value is, so a write's judgement stands: kept before mempalace#835, redacted after it
        (a git sha's 40 characters are kept by both)."""
        for key in ("secret_hash", "token_sha256", "webhook_digest", "auth_checksum", "api_key_fingerprint"):
            for value in (digest("a fake credential"), digest("a fake credential")[:40]):
                for meta in ({key: value}, {"nested": {key: value}}):
                    with self.subTest(meta=meta):
                        kept = self.stored(meta) == meta
                        self.assertTrue(kept or len(value) == 64)
                        self.assertIn(" ok " if kept else " fail ", self.check(meta))
        # A hash-named key vouches for a digest and nothing else.
        self.assertIn("1 raw", self.check({"secret_hash": FAKE_KEY}))
        self.assertIn(" fail ", self.check({"secret_hash": TOKEN}))

    def test_ids_that_name_no_credential_stay_ok(self):
        for meta in (
            {"id": TOKEN},
            {"ids": TOKEN},
            {"drawer_id": TOKEN},
            {"session_id": digest("session")},
            {"author_id": digest("author")},
            {"co_author_ids": digest("author")},
            {"secretary_id": digest("secretary")},
            {"tokenization_id": digest("tokenization")},
            {"tokenizer_id": digest("tokenizer")},
            {"TOKENIZER_ID": digest("tokenizer")},
            {"n": {"SECRETARY_ID": digest("secretary"), "AUTHOR_ID": digest("author")}},
            {"n": {"request_id": digest("request")}},
            {"tokens": "1234", "author": "someone", "secretary": "someone else"},
        ):
            with self.subTest(meta=meta):
                self.assertEqual(self.stored(meta), meta)
                self.assertIn(" ok ", self.check(meta))


if __name__ == "__main__":
    unittest.main()
