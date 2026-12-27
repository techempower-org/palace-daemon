"""CHECK palace-secret-drawers judges a drawer's metadata with the write path's own rules (Flow 0346b107).

A write goes through ``mempalace.redact.redact_metadatas``, which keeps digests and ids it knows by their key (a
64-hex ``source_key``, a bundle's comma-joined ``content_hash``, ``*_hash``) and skips the broad shapes on identity
fields. The check ran the full ``redact()`` on each string, so a drawer just as a write stored it read as raw text
that "a writer skipped redaction" on.

The real redactor, with HOME an empty directory (never this host's config or vault); every value is a fake built
here, and the database is a fake.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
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
        rows = [("fake", now, doc, m, False) for m in metas]

        class Cur:
            def __init__(self, rows):
                self.rows = rows

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                pass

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


if __name__ == "__main__":
    unittest.main()
