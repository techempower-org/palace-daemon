"""--refile judges a row's metadata with the write path's own function (Flow 0346b107).

2026-12-27 02:23, the first live run of CHECK palace-refile-zero: every drawer written since 12-25 read "would
change", because the refile ran the full ``redact()`` on every metadata string while a write goes through
``mempalace.redact.redact_metadatas``, which keeps a drawer's 64-hex ``source_key`` and skips the broad shapes on
identity fields. ``--refile --commit`` would have overwritten every ``source_key``.

The real redactor, with HOME an empty directory (never this host's config or vault); every value is a fake built
here. A fake connection: nothing below can reach a database.
"""

from __future__ import annotations

import collections
import hashlib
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

FILED = "2026-12-26T01:00:00-08:00"
SOURCE = "/home/fakeuser/.claude/projects/-home-fakeuser-Projects-Fake7Palace2Notes/0a1b2c3d-fake.jsonl"
SOURCE_KEY = hashlib.sha256(SOURCE.encode()).hexdigest()
DRAWER_ID = "drawer_fake_sessions_" + hashlib.sha256(b"fake drawer").hexdigest()[:32]


def fake_key(tail: str = "FAKE2345FAKE6789") -> str:
    return "AK" + "IA" + tail


def stored(**meta) -> dict:
    """Metadata as a write stores it: through the write path's own redactor."""
    from mempalace.redact import redact_metadatas

    base = {
        "wing": "fake",
        "room": "sessions",
        "filed_at": FILED,
        "source_file": SOURCE,
        "source_key": SOURCE_KEY,
        "drawer_id": DRAWER_ID,
        "content_hash": hashlib.sha256(b"fake text").hexdigest(),
        "chunk_index": 0,
    }
    return redact_metadatas([{**base, **meta}])[0]


def row(did, meta, doc="a plain line about nothing"):
    return (did, "fake", doc, meta, "a", "b", "c")


class Conn:
    """The window, slice and split-chunk queries over one table's rows; a write is a failure."""

    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        assert sql.lstrip().upper().startswith("SELECT"), sql
        rows = self.rows
        if "mod(get_byte" in sql:
            last, n, k, limit = params
            rows = sorted(r for r in rows if r[0] > last and psec.slice_of(r[0], n) == k)[:limit]
        elif "parent_drawer_id' = ANY" in sql:
            rows = [r for r in rows if r[3].get("parent_drawer_id") in params[0]]
        res = mock.MagicMock()
        res.fetchall.return_value = list(rows)
        return res


class LikeWrites(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMPALACE_", "XDG_"))}
        for p in (
            mock.patch.dict(os.environ, {**env, "HOME": home.name}, clear=True),
            mock.patch.object(psec, "TABLES", ("mempalace_drawers",)),
        ):
            p.start()
            self.addCleanup(p.stop)

    def judge(self, rows):
        refused = collections.Counter()
        return psec.judge_refile("mempalace_drawers", rows, psec.full_redactor(), refused), refused

    # -- what a write stored is not found --

    def test_a_row_as_a_write_stores_it_is_not_found(self):
        meta = stored()
        self.assertEqual(meta["source_key"], SOURCE_KEY)  # the write keeps it: the premise
        self.assertEqual(self.judge([row("d1", meta)]), ([], collections.Counter()))

    def test_a_split_as_a_write_stores_it_is_not_found(self):
        rows = [
            row(f"p_c{i}", stored(parent_drawer_id="p", split_total=2, chunk_index=i)) for i in range(2)
        ]
        self.assertEqual(self.judge(rows), ([], collections.Counter()))

    def test_the_window_and_the_slice_read_zero_over_stored_rows(self):
        conn = Conn([row(f"d{i}", stored()) for i in range(20)])
        args = mock.MagicMock(since="2026-12-25T20:44:00-08:00", until=None, wing=None, room=None)
        found, read = psec.refile_scope(conn, args, collections.Counter(), {})
        self.assertEqual((found, read), ([], 20))
        progress = {}
        self.assertEqual(psec.refile_slice(conn, 0, 1, collections.Counter(), progress), {})
        self.assertEqual(progress["rows"], 20)

    def test_a_row_refiled_for_its_text_keeps_its_identity(self):
        meta = stored()
        (hit,), _refused = self.judge([row("d1", meta, doc=f"the key {fake_key()} was here")])
        self.assertNotIn(fake_key(), hit[3])
        self.assertEqual(hit[4], meta)  # what --commit would write: source_key, ids and hashes as stored

    # -- positive controls: a secret is still found --

    def test_a_secret_in_a_metadata_value_is_still_found(self):
        meta = {**stored(), "aaak_source": f"the key {fake_key()} was here"}  # as an older redactor left it
        (hit,), _refused = self.judge([row("d1", meta)])
        self.assertNotIn(fake_key(), repr(hit[4]))
        self.assertEqual(sum(hit[5].values()), 1)
        self.assertEqual(hit[4]["source_key"], SOURCE_KEY)

    def test_a_secret_in_a_chunks_metadata_is_still_found(self):
        rows = [row(f"p_c{i}", stored(parent_drawer_id="p", split_total=2, chunk_index=i)) for i in range(2)]
        rows[1][3]["nested"] = {"list": [f"key {fake_key()}"]}
        found, _refused = self.judge(rows)
        self.assertEqual([h[1] for h in found], ["p_c1"])
        self.assertNotIn(fake_key(), repr(found[0][4]))

    def test_a_long_hex_run_that_is_not_the_source_key_is_still_found(self):
        for extra in ({"note": SOURCE_KEY}, {"source_key": SOURCE_KEY + "00"}, {"nested": {"source_key": SOURCE_KEY}}):
            with self.subTest(extra=list(extra)):
                found, _refused = self.judge([row("d1", {**stored(), **extra})])
                self.assertEqual(len(found), 1)

    def test_a_secret_in_a_metadata_key_is_still_found(self):
        # a write leaves keys alone; the refile and the nightly scan are what take a secret out of one
        found, _refused = self.judge([row("d1", {**stored(), "nested": {fake_key(): 1}})])
        self.assertEqual(len(found), 1)
        self.assertNotIn(fake_key(), repr(found[0][4]))

    def test_a_secret_in_source_file_is_refused_as_a_link_not_passed_over(self):
        meta = {**stored(), "source_file": f"/home/fakeuser/{fake_key()}.md"}
        self.assertEqual(self.judge([row("d1", meta)]), ([], collections.Counter({"link": 1})))


if __name__ == "__main__":
    unittest.main()
