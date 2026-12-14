"""CHECK palace-mine-lag (scripts/checks/mine_lag.py), judged from fictional transcripts and a fake database."""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))
_spec = importlib.util.spec_from_file_location("check_mine_lag", CHECKS / "mine_lag.py")
ml = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ml)

SHAPE = r"^CHECK palace-mine-lag (ok|warn|fail) · .+ · .+$"
NOW = dt.datetime(2026, 12, 14, 13, 0)


def _write(path: Path, first_ts: str | None = "2026-12-14T08:00:00Z", size: int = 200, age_h: float = 1.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "summary"})]
    if first_ts:
        lines.append(json.dumps({"type": "user", "timestamp": first_ts}))
    text = "\n".join(lines) + "\n"
    path.write_text(text + "x" * max(0, size - len(text)))
    t = time.time() - age_h * 3600
    os.utime(path, (t, t))
    return str(path)


class Recent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_session_files_one_level_deep_in_the_window(self):
        keep = _write(self.root / "-p-a" / "s1.jsonl")
        _write(self.root / "-p-a" / "old.jsonl", age_h=30)
        _write(self.root / "-p-a" / "tiny.jsonl", size=10)
        _write(self.root / "-p-a" / "s1" / "subagents" / "agent-x.jsonl")  # deeper: a subagent, not a session
        _write(self.root / "-p-a" / "notes.txt")
        (self.root / "-p-b").mkdir()
        os.symlink(keep, self.root / "-p-b" / "link.jsonl")  # a symlink is not followed
        os.symlink(self.root / "-p-a", self.root / "-p-linkdir")  # nor a symlinked project dir
        got = ml.recent_transcripts(self.root, time.time(), 24)
        self.assertEqual(set(got), {keep})
        self.assertEqual(got[keep], os.path.getsize(keep))

    def test_window_is_honoured(self):
        p = _write(self.root / "-p-a" / "s.jsonl", age_h=30)
        self.assertEqual(ml.recent_transcripts(self.root, time.time(), 24), {})
        self.assertEqual(set(ml.recent_transcripts(self.root, time.time(), 48)), {p})

    def test_missing_root_raises_never_zero(self):
        with self.assertRaises(OSError):
            ml.recent_transcripts(self.root / "absent", time.time(), 24)

    def test_first_timestamp_skips_lines_without_one_and_parses_offsets(self):
        p = _write(self.root / "-p" / "s.jsonl", first_ts="2026-12-14T08:00:00Z")
        want = dt.datetime(2026, 12, 14, 8, 0, tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None)
        self.assertEqual(ml.first_timestamp(p), want)
        q = _write(self.root / "-p" / "none.jsonl", first_ts=None)
        self.assertIsNone(ml.first_timestamp(q))
        self.assertIsNone(ml.first_timestamp(str(self.root / "-p" / "absent.jsonl")))


class Parse(unittest.TestCase):
    def test_naive_is_local_and_aware_is_converted(self):
        self.assertEqual(ml.local_naive("2026-12-14T08:00:00.123456"), dt.datetime(2026, 12, 14, 8, 0, 0, 123456))
        aware = ml.local_naive("2026-12-14T16:00:00+00:00")
        self.assertEqual(aware, dt.datetime(2026, 12, 14, 16, tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None))
        self.assertIsNone(ml.local_naive("not a time"))

    def test_newest_takes_the_later_of_the_two_forms(self):
        later_aware = (NOW + dt.timedelta(hours=1)).astimezone(dt.timezone.utc).isoformat()

        class Conn:
            def execute(self, sql, params):
                self.params = params
                return types.SimpleNamespace(fetchall=lambda: [
                    ("/a.jsonl", "2026-12-14T12:00:00", later_aware),
                    ("/b.jsonl", "2026-12-10T12:00:00", None),
                    ("/c.jsonl", None, None),
                ])

        conn = Conn()
        got = ml.newest_drawers(conn, ["/a.jsonl", "/b.jsonl", "/c.jsonl"])
        self.assertEqual(got["/a.jsonl"], NOW + dt.timedelta(hours=1))
        self.assertEqual(got["/b.jsonl"], dt.datetime(2026, 12, 10, 12))
        self.assertNotIn("/c.jsonl", got)
        self.assertEqual(conn.params["paths"], ["/a.jsonl", "/b.jsonl", "/c.jsonl"])


class Assess(unittest.TestCase):
    P = "/h/.claude/projects/-home-jp-Projects-raven/135bb02c-98cb-45a2-87e8-77ef384bc01e.jsonl"
    Q = "/h/.claude/projects/-home-jp-Projects-dreamteam/88cd5146-535b.jsonl"
    N = "/h/.claude/projects/-home-jp/new-session.jsonl"

    def a(self, recent, newest, first=None):
        return ml.assess(recent, newest, first or {}, NOW, 24, 2)

    def test_a_stale_transcript_is_named_with_age_and_size(self):
        state, fact = self.a({self.P: 266 * 2**20, self.Q: 10}, {self.P: NOW - dt.timedelta(days=16.1),
                                                                   self.Q: NOW - dt.timedelta(hours=3)})
        self.assertEqual(state, "warn")
        self.assertIn("1 lagging over 2 d: -home-jp-Projects-raven/135bb02c (16.1 d, 266 MiB)", fact)
        self.assertIn("1 mined within 2 d", fact)

    def test_boundary_is_strictly_over_lag_days(self):
        self.assertEqual(self.a({self.P: 1}, {self.P: NOW - dt.timedelta(days=2)})[0], "ok")
        self.assertEqual(self.a({self.P: 1}, {self.P: NOW - dt.timedelta(days=2, seconds=1)})[0], "warn")

    def test_never_mined_lags_only_once_its_session_is_older_than_lag_days(self):
        recent = {self.N: 500, self.Q: 10}
        fresh = {self.Q: NOW}
        young = self.a(recent, fresh, {self.N: NOW - dt.timedelta(hours=5)})
        self.assertEqual(young[0], "ok")
        self.assertIn("1 new and not mined yet", young[1])
        old = self.a(recent, fresh, {self.N: NOW - dt.timedelta(days=3)})
        self.assertEqual(old[0], "warn")
        self.assertIn("-home-jp/new-sess (no drawer, started 3.0 d ago", old[1])

    def test_no_drawer_and_no_timestamp_is_unknown_not_lagging(self):
        state, fact = self.a({self.N: 500, self.Q: 10}, {self.Q: NOW}, {self.N: None})
        self.assertEqual(state, "ok")
        self.assertIn("1 with no drawer and no timestamp", fact)

    def test_nothing_written_is_blind(self):
        self.assertEqual(self.a({}, {}), ("warn", "0 session transcripts written in the last 24 h (blind?)"))

    def test_no_fresh_drawer_anywhere_is_blind_even_with_nothing_lagging(self):
        state, fact = self.a({self.N: 500}, {}, {self.N: NOW - dt.timedelta(hours=1)})
        self.assertEqual(state, "warn")
        self.assertIn("blind?", fact)

    def test_names_are_capped_and_the_rest_counted(self):
        recent = {f"/r/-p{i}/s{i:08d}.jsonl": 1 for i in range(9)}
        newest = {p: NOW - dt.timedelta(days=5) for p in recent}
        state, fact = self.a(recent, newest)
        self.assertEqual(state, "warn")
        self.assertIn("9 lagging", fact)
        self.assertIn("+3 more", fact)
        self.assertEqual(fact.count(" d, 0 MiB)"), ml.NAMED_MAX)

    def test_odd_path_characters_are_labelled(self):
        p = "/r/-p;rm -rf/s$(x).jsonl"
        _, fact = self.a({p: 1}, {p: NOW - dt.timedelta(days=9)})
        self.assertIn("-p?rm?-rf/s??x? (9.0 d", fact)
        self.assertNotIn("$(", fact)
        self.assertNotIn("rm -rf", fact)


class Body(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "projects"
        self.out = Path(self.tmp.name) / "checks"
        self.env_file = Path(self.tmp.name) / "env"
        self.env_file.write_text("MEMPALACE_POSTGRES_DSN=postgresql://fake@127.0.0.1:1/none\n")
        self.patches = [
            mock.patch.dict(os.environ, {"PALACE_MINE_LAG_ROOT": str(self.root), "PALACE_CHECKS_DIR": str(self.out)}),
            mock.patch.object(ml, "ENV_FILE", self.env_file),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _run(self, rows=None, raise_exc=None):
        captured = {}

        class Conn:
            read_only = False

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params):
                captured["paths"] = params["paths"]
                return types.SimpleNamespace(fetchall=lambda: rows or [])

        def connect(dsn, **kw):
            if raise_exc:
                raise raise_exc
            return Conn()

        fake = types.SimpleNamespace(connect=connect)
        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"psycopg": fake}), contextlib.redirect_stdout(buf):
            self.assertEqual(ml.run(ml.NAME, ml.body), 0)
        text = buf.getvalue().strip()
        self.assertRegex(text, SHAPE)
        self.assertEqual((self.out / "palace-mine-lag.line").read_text().strip(), text)
        return text, captured

    def test_end_to_end_warn_names_the_stale_transcript(self):
        stale = _write(self.root / "-home-jp-Projects-raven" / "135bb02c-aaaa.jsonl")
        fresh = _write(self.root / "-home-jp-Projects-dreamteam" / "88cd5146-bbbb.jsonl")
        old = (dt.datetime.now() - dt.timedelta(days=16)).isoformat()
        new = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat()
        text, cap = self._run(rows=[(stale, old, None), (fresh, new, None)])
        self.assertIn("CHECK palace-mine-lag warn", text)
        self.assertIn("-home-jp-Projects-raven/135bb02c (16.0 d", text)
        self.assertEqual(set(cap["paths"]), {stale, fresh})

    def test_end_to_end_ok(self):
        p = _write(self.root / "-p" / "s.jsonl")
        text, _ = self._run(rows=[(p, dt.datetime.now().isoformat(), None)])
        self.assertIn("CHECK palace-mine-lag ok · 1 session transcripts", text)

    def test_database_failure_is_a_fail_line_never_ok(self):
        _write(self.root / "-p" / "s.jsonl")
        text, _ = self._run(raise_exc=ConnectionError("refused"))
        self.assertIn("CHECK palace-mine-lag fail · the palace database could not be read (ConnectionError)", text)
        self.assertNotIn("refused", text)

    def test_unlistable_root_is_a_fail_line(self):
        text, _ = self._run()  # root never created
        self.assertIn("fail · the transcript root", text)

    def test_missing_dsn_is_a_fail_line(self):
        self.env_file.write_text("OTHER=1\n")
        self.root.mkdir()
        text, _ = self._run()
        self.assertIn("fail · no MEMPALACE_POSTGRES_DSN", text)

    def test_invalid_settings_are_a_fail_line(self):
        with mock.patch.dict(os.environ, {"PALACE_MINE_LAG_DAYS": "0"}):
            text, _ = self._run()
        self.assertIn("fail · invalid PALACE_MINE_LAG_* settings", text)


if __name__ == "__main__":
    unittest.main()
