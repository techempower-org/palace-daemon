"""CHECK palace-secret-drawers judges a repeated metadata string once per run (Flow da26f153).

Judging metadata as a write does (#478) cost more than the drawers' own text: the same twenty keys and mostly the
same values, for every drawer. On a real 24 h window (192,742 drawers) the check ran past 1800 s; its unit stops it
at 15 min.

The real redactor, with HOME an empty directory (never this host's config or vault); every value is made up here.
"""

from __future__ import annotations

import collections
import datetime as dt
import hashlib
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

_spec = importlib.util.spec_from_file_location("check_secret_drawers", CHECKS / "secret_drawers.py")
sd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sd)

FAKE_KEY = "AK" + "IA" + "FAKE2345FAKE6789"
ROOMS = ("sessions", "decisions", "code", "problems", "general")
NAMES = [f"Fake{a}{b}" for a in "abcdef" for b in "uvwxyz"]


def digest(*what) -> str:
    return hashlib.sha256(repr(what).encode()).hexdigest()


def window(n: int, per_file: int = 40):
    """``n`` made-up drawers with the fields the miners store: most values repeat in a file or everywhere, the
    entities vary, and every fourth file has a filed_at of its own per drawer (the project miner)."""
    for i in range(n):
        f, c = divmod(i, per_file)
        own = c if f % 4 == 0 else 0
        filed = f"2026-12-27T{10 + f % 8:02d}:{f % 60:02d}:{own:02d}.{f:06d}+00:00"
        project = f"fake{f % 30}"
        source = f"/home/fakeuser/.claude/projects/-home-fakeuser-Projects-{project}/{digest(f)[:8]}-fake.jsonl"
        meta = {
            "wing": project, "room": ROOMS[c % 5], "hall": "hall_events", "source_file": source,
            "source_key": digest("key", f), "chunk_index": c, "added_by": "fake-miner", "filed_at": filed,
            "entities": ";".join(NAMES[(i * k) % 36] for k in (1, 5, 7)), "authored_at": f"2026-12-27T09:{f % 60:02d}:00Z",
            "ingest_mode": "convos", "extract_mode": "exchange", "normalize_version": 7, "id_recipe": "v3",
            "chunk_total": per_file, "convo_chunker_version": 4, "source_mtime": 1798000000.5 + f,
            "source_dir_ino": str(100000 + f % 30), "novelty_tag": "novel",
        }  # fmt: skip
        if c == 0:
            meta["content_hash"] = digest("content", f)
        yield project, filed, f"drawer {i}: the check reads one line and says what it found", meta


class Window(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMPALACE_", "XDG_", "PALACE_"))}
        p = mock.patch.dict(os.environ, {**env, "HOME": home.name}, clear=True)
        p.start()
        self.addCleanup(p.stop)
        from mempalace import redact as redactor

        self.redactor = redactor
        self.asked = collections.Counter()

    def redact(self, text, **kw):
        self.asked[text] += 1
        return self.redactor.redact(text, **kw)

    def redact_metadatas(self, metas):
        self.asked[repr(metas)] += 1
        return self.redactor.redact_metadatas(metas)

    def scan(self, rows):
        return sd.scan_window(
            iter(rows), self.redact, None, redact_metadatas=self.redact_metadatas, names=sd.credential_key(self.redactor)
        )

    def metas(self, *metas):
        """The raw hits over drawers with this metadata."""
        stamp = dt.datetime.now(dt.timezone.utc).isoformat()
        return dict(self.scan([("fake", stamp, "", m) for m in metas])[0])

    def test_a_repeated_key_or_value_is_judged_once(self):
        rows = list(window(400))
        raw, older, _unhashed, n = self.scan(rows)
        self.assertEqual((dict(raw), dict(older), n), ({}, {}, 400))
        docs = {doc for _w, _s, doc, _m in rows}
        again = {text: k for text, k in self.asked.items() if k > 1 and text not in docs}
        self.assertEqual(again, {})
        self.assertIn("source_file", self.asked)  # the keys are judged, not skipped
        self.assertIn(repr([{"room": "sessions"}]), self.asked)

    def test_every_drawer_that_holds_a_secret_is_counted(self):
        self.assertEqual(self.metas(*[{"note": FAKE_KEY}] * 3), {("fake", "other_metadata.aws"): 3})
        self.assertEqual(self.metas(*[{FAKE_KEY: "clean"}] * 3), {("fake", "other_metadata.aws"): 3})

    def test_every_drawer_whose_text_holds_a_secret_is_counted(self):
        stamp = dt.datetime.now(dt.timezone.utc).isoformat()
        rows = [("fake", stamp, f"key {FAKE_KEY}", {"room": "code"})] * 3
        self.assertEqual(dict(self.scan(rows)[0]), {("fake", "aws"): 3})

    def test_the_same_value_is_judged_again_at_another_place(self):
        """What a value may hold depends on its key, on whether that is a top-level one, and on the keys above it."""
        h = digest("a fake credential")
        hit = {("fake", "other_metadata.hex"): 1}
        for clean, dirty in (
            ({"source_key": h}, {"note": h}),  # the key
            ({"source_key": h}, {"n": {"source_key": h}}),  # a top-level one
            ({"n": {"id": h}}, {"webhook": {"id": h}}),  # directly inside a credential
            ({"n": {"m": {"id": h}}}, {"webhook": {"m": {"id": h}}}),  # an id at any depth inside one
            ({"source_key": h}, {"list": [h]}),  # no key of its own
        ):
            for metas in ((clean, dirty), (dirty, clean)):
                with self.subTest(metas=metas):
                    self.assertEqual(self.metas(*metas), hit)

    def test_nothing_is_kept_from_one_run_to_the_next(self):
        self.metas({"note": "plain"})
        self.metas({"note": "plain"})
        self.assertEqual(self.asked[repr([{"note": "plain"}])], 2)  # the rules may have changed in between

    LONG = "plain words of a whole diary entry, copied onto each of its chunks. " * 40

    def test_a_long_clean_value_is_judged_once(self):
        """A split diary entry's whole text is in every chunk's ``aaak_source``: 35% of a 12 min run (12-27)."""
        self.assertGreater(len(self.LONG), sd._KEEP_CHARS)
        self.assertEqual(self.metas(*[{"aaak_source": self.LONG, "chunk_index": i} for i in range(30)]), {})
        self.assertEqual(self.asked[repr([{"aaak_source": self.LONG}])], 1)

    def test_a_long_value_with_one_character_changed_is_judged_again(self):
        other = self.LONG[:-1] + "!"
        self.assertEqual(self.metas({"aaak_source": self.LONG}, {"aaak_source": other}), {})
        self.assertEqual(self.asked[repr([{"aaak_source": other}])], 1)
        dirty = self.LONG + FAKE_KEY
        self.assertEqual(self.metas({"aaak_source": self.LONG}, {"aaak_source": dirty}), {("fake", "aaak_source.aws"): 1})

    def test_a_long_value_is_judged_again_at_another_place(self):
        """A bundle's joined digests: a write keeps them under ``content_hash`` and nowhere else."""
        h = ",".join(digest("bundle", i) for i in range(12))
        self.assertGreater(len(h), sd._KEEP_CHARS)
        self.assertEqual(self.metas({"content_hash": h}), {})
        hit = self.metas({"content_hash": h}, {"note": h})
        self.assertEqual(hit, self.metas({"note": h}))
        self.assertTrue(hit)

    def test_no_long_text_is_held(self):
        """Only the digest of a long value is kept: 65,536 of them at 24,000 characters would be 1.5 GB."""
        judge = sd._judge_once(self.redact, self.redact_metadatas, sd.credential_key(self.redactor))
        text = "".join([self.LONG, "end"])  # an object of its own, not a constant the module holds
        before = sys.getrefcount(text)
        self.assertEqual(judge(text, ("aaak_source", True, False, False)), text)
        self.asked.clear()
        self.assertEqual(sys.getrefcount(text), before)

    def test_what_is_kept_of_long_values_is_bounded(self):
        with mock.patch.object(sd, "_KEEP_ENTRIES", 4):
            self.metas(*[{"note": f"{i} {self.LONG}"} for i in (*range(20), 19, 0)])
        self.assertEqual(self.asked[repr([{"note": f"19 {self.LONG}"}])], 1)
        self.assertEqual(self.asked[repr([{"note": f"0 {self.LONG}"}])], 2)  # pushed out by the ones after it

    def test_a_long_value_with_a_hit_is_judged_each_time_and_counted(self):
        long = "plain words " * 200 + FAKE_KEY
        self.assertEqual(self.metas({"aaak_source": long}, {"aaak_source": long}), {("fake", "aaak_source.aws"): 2})
        self.assertEqual(self.asked[repr([{"aaak_source": long}])], 2)

    def test_what_is_kept_is_bounded(self):
        with mock.patch.object(sd, "_KEEP_ENTRIES", 4):
            self.metas(*[{"note": f"plain {i}"} for i in (*range(20), 0)])
        self.assertEqual(self.asked[repr([{"note": "plain 0"}])], 2)  # pushed out by the ones after it

    def test_short_and_long_values_share_one_bound(self):
        mixed = [{"note": v} for i in range(3) for v in (f"plain {i}", f"{i} {self.LONG}")]
        with mock.patch.object(sd, "_KEEP_ENTRIES", 5):  # four values and the key "note", judged as a string too
            self.metas(*mixed, *mixed[2:], *mixed[:2])  # all six, the last four again, then the two pushed out
        self.assertEqual([self.asked[repr([m])] for m in mixed], [2, 2, 1, 1, 1, 1])

    def test_a_value_used_again_stays(self):
        for tail in ("", self.LONG):
            with self.subTest(long=bool(tail)), mock.patch.object(sd, "_KEEP_ENTRIES", 4):
                used, seen = {"note": f"used {tail}"}, []
                for i in range(12):
                    seen += [used, {"note": f"other {i} {tail}"}]
                self.metas(*seen)
                self.assertEqual(self.asked[repr([used])], 1)

    def test_no_long_key_is_held(self):
        """A value's place holds its key: a long one is kept as a digest too, whatever the value's length."""
        for text in ("plain", self.LONG):
            with self.subTest(long=text is self.LONG):
                judge = sd._judge_once(self.redact, self.redact_metadatas, sd.credential_key(self.redactor))
                key = "".join(["a long name ", self.LONG])
                before = sys.getrefcount(key)
                for _ in range(2):
                    self.assertEqual(judge(text, (key, True, False, False)), text)
                self.assertEqual(self.asked[repr([{key: text}])], 1)
                self.asked.clear()
                self.assertEqual(sys.getrefcount(key), before)

    def test_a_long_key_is_told_from_another(self):
        """The whole place is in the digest: two long keys, and the same one inside a credential."""
        h, name = digest("a fake credential"), "a long name " * 60
        ok, dirty = {name + "event_id": h}, {name + "note": h}
        for metas in ((ok, dirty), (dirty, ok), ({"n": ok}, {"webhook": ok})):
            with self.subTest(keys=[list(m) for m in metas]):
                self.assertEqual(self.metas(*metas), {("fake", "other_metadata.hex"): 1})

    DRAWERS = 50_000
    BUDGET_S = 90.0

    def test_fifty_thousand_drawers_are_judged_in_the_budget(self):
        """Measured on a lane host (gpu0, 2026-12-27, 1 process): 29 s for these 50,000 drawers, 0.58 ms each. Before
        the change 5,280 were judged in 60 s, 11.4 ms each.

        The budget is 90 s, three times the measurement, so a loaded or slower host does not fail it. For the real
        window it stands for: 192,742 drawers at the budget's 1.8 ms are 347 s, and their own text, short here and
        1.2 ms at 800 characters, adds 231 s: 578 s, under the 12 min the whole run may take. With texts of 800
        characters the measured cost is 1.4 ms a drawer (11.7 before), 271 s for that window (2251 before)."""
        from mempalace.redact import redact, redact_metadatas

        read = 0

        def rows():
            nonlocal read
            for row in window(self.DRAWERS):
                if time.monotonic() - start > self.BUDGET_S:
                    return  # over already: do not run on for minutes to say so
                read += 1
                yield row

        start = time.monotonic()
        raw, older, _unhashed, n = sd.scan_window(
            rows(), redact, None, redact_metadatas=redact_metadatas, names=sd.credential_key(self.redactor)
        )
        took = time.monotonic() - start
        self.assertEqual(read, self.DRAWERS, f"only {read} drawers judged in {took:.0f} s")
        self.assertLess(took, self.BUDGET_S)
        self.assertEqual((dict(raw), dict(older), n), ({}, {}, self.DRAWERS))


if __name__ == "__main__":
    unittest.main()
