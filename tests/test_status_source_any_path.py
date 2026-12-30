"""GET /status/source?any_path=true: a session's drawers under every source path (Flow 104ffdd8).

Copies of one session lie under differently encoded project dirs, and the drain files a share copy under its share
path. The path index finds one path at a time, so the daemon walks its distinct values, keeps the transcripts' paths
for ten minutes, and adds each path it mines itself. Claims:
  - every path with the session's file name that holds drawers is answered with its count, and no other;
  - one walk serves many sessions, a path mined since is found without another, and a mine never waits for a walk;
  - a walk that fails is a 503 (true of every session), a plain /status/source never walks;
  - no request waits for another's walk, so a walk never holds up a plain /status/source.
"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import instruments  # noqa: E402

HOME = "/h/.claude/projects/-h-raven/aaaa.jsonl"
OTHER = "/h/.claude/projects/-other-raven/aaaa.jsonl"
SHARE = "/srv/fleet/transcripts/lane-a/-h-raven/aaaa.jsonl"


class _Palace:
    """drawers per source path, behind a DB-API connection; counts the walks."""

    def __init__(self, drawers):
        self.drawers = drawers
        self.walks = 0
        self.fail = None
        self.during = lambda: None

    def connect(self):
        return self

    cursor = connect

    def execute(self, sql, params=None):
        self.rows = []
        if "RECURSIVE" in sql:
            self.walks += 1
            if self.fail:
                raise self.fail
            rows = [(p,) for p, n in sorted(self.drawers.items()) if n and p.endswith(".jsonl")]
            self.during()  # may ask this palace something itself
            self.rows = rows
        elif params:
            self.rows = [("2026-12-23T07:00:00",)] * self.drawers.get(params[0], 0)

    def fetchall(self):
        return self.rows

    def rollback(self):
        pass

    close = rollback


class TestSessionPaths(unittest.TestCase):
    def setUp(self):
        instruments.forget_sources()
        self.addCleanup(instruments.forget_sources)

    def test_every_path_with_the_sessions_file_name_is_counted_and_no_other(self):
        db = _Palace({HOME: 3, OTHER: 4, SHARE: 5, "/h/.claude/projects/-h-raven/bbbb.jsonl": 6,
                      "/h/xaaaa.jsonl": 7, "/h/aaaa.jsonl/notes.md": 8})
        self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3, OTHER: 4, SHARE: 5})

    def test_a_session_with_no_drawers_is_an_empty_answer(self):
        self.assertEqual(instruments.session_paths(HOME, _Palace({}).connect), {})

    def test_one_walk_serves_every_session_until_it_is_old(self):
        db = _Palace({HOME: 3, "/h/bbbb.jsonl": 2})
        instruments.session_paths(HOME, db.connect)
        self.assertEqual(instruments.session_paths("/x/bbbb.jsonl", db.connect), {"/h/bbbb.jsonl": 2})
        self.assertEqual(db.walks, 1)
        with patch.object(instruments, "_SOURCE_CACHE_TTL_S", 0):
            instruments.session_paths(HOME, db.connect)
        self.assertEqual(db.walks, 2)

    def test_a_path_mined_since_the_walk_is_found_without_another(self):
        db = _Palace({HOME: 3})
        instruments.session_paths(HOME, db.connect)
        db.drawers.update({SHARE: 5, "/h/bbbb.jsonl": 6})
        instruments.invalidate_source(SHARE)  # what the daemon calls after each mine
        instruments.invalidate_source("/h/bbbb.jsonl")
        self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3, SHARE: 5})
        self.assertEqual(db.walks, 1)

    def test_a_path_whose_mine_filed_nothing_is_not_answered(self):
        instruments.invalidate_source(SHARE)
        self.assertEqual(instruments.session_paths(HOME, _Palace({HOME: 3}).connect), {HOME: 3})

    def test_a_path_mined_during_the_walk_is_found(self):
        db = _Palace({HOME: 3})

        def mine():
            db.drawers[SHARE] = 5
            instruments.invalidate_source(SHARE)

        db.during = mine
        self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3, SHARE: 5})

    def test_a_mine_does_not_wait_for_a_walk(self):
        db = _Palace({HOME: 3})
        done = threading.Event()

        def mine():
            t = threading.Thread(target=lambda: (instruments.invalidate_source(SHARE), done.set()), daemon=True)
            t.start()
            t.join(5)

        db.during = mine
        instruments.session_paths(HOME, db.connect)
        self.assertTrue(done.is_set())

    def in_a_thread(self, call):
        """What ``call`` returned or raised within 2 s, as a list; empty when it is still waiting then."""
        out = []

        def run():
            try:
                out.append(call())
            except Exception as exc:  # noqa: BLE001 -- the test looks at it
                out.append(exc)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(2)
        return list(out)

    def test_a_second_lookup_during_a_walk_is_refused_at_once(self):
        db = _Palace({HOME: 3})
        got = []

        def ask():
            db.during = lambda: None
            got.extend(self.in_a_thread(lambda: instruments.session_paths(HOME, db.connect)))

        db.during = ask
        self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3})
        self.assertEqual([type(x) for x in got], [instruments.SessionLookupUnavailable])
        self.assertEqual(db.walks, 1)
        self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3})

    def test_a_fresh_walk_is_answered_from_whoever_holds_the_lock(self):
        db = _Palace({HOME: 3})
        instruments.session_paths(HOME, db.connect)
        with instruments._WALK_LOCK:
            got = self.in_a_thread(lambda: instruments.session_paths(HOME, db.connect))
        self.assertEqual(got, [{HOME: 3}])

    def test_a_walk_that_ended_just_before_the_lock_was_free_is_used(self):
        db = _Palace({HOME: 3})

        class Lock:
            def acquire(self, blocking=True):
                instruments._WALK = (instruments.time.monotonic(), {"aaaa.jsonl": [HOME]})
                return True

            def release(self):
                pass

        with patch.object(instruments, "_WALK_LOCK", Lock()):
            self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3})
        self.assertEqual(db.walks, 0)

    def test_the_paths_mined_since_are_forgotten_once_every_walk_in_use_has_seen_them(self):
        with patch.object(instruments.time, "monotonic", return_value=1000.0):
            instruments.invalidate_source("/h/old.jsonl")
            instruments.invalidate_source("/h/a-directory")
        with patch.object(instruments.time, "monotonic", return_value=1001.0 + instruments._SOURCE_CACHE_TTL_S):
            instruments.invalidate_source(SHARE)
            instruments.invalidate_source("/h/b-directory")  # never noted: only a transcript is looked up
        self.assertEqual(list(instruments._MINED_SINCE), [SHARE])

    def test_a_prune_after_the_walk_is_taken_keeps_a_path_mined_since_that_walk(self):
        """The walk and the paths mined since it come from one moment. A walk taken just before it ages out is still
        used after a later mine prunes the paths noted before that walk aged out; a path mined after the walk began,
        which the walk lacks, must still be answered."""
        now = [1000.0]
        db = _Palace({HOME: 3})
        with patch.object(instruments.time, "monotonic", side_effect=lambda: now[0]):
            instruments.session_paths(HOME, db.connect)  # the walk, at 1000: no SHARE in it
            now[0] = 1001.0
            db.drawers[SHARE] = 5
            instruments.invalidate_source(SHARE)  # a mine that ended after the walk began
            now[0] = 999.0 + instruments._SOURCE_CACHE_TTL_S  # the walk is still fresh
            taken = instruments._walked_paths

            def taken_then_pruned(connect):
                got = taken(connect)
                now[0] = 1002.0 + instruments._SOURCE_CACHE_TTL_S  # a stall: the walk has aged out meanwhile
                instruments.invalidate_source("/h/other.jsonl")  # another mine ends, pruning SHARE's note
                return got

            with patch.object(instruments, "_walked_paths", taken_then_pruned):
                self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3, SHARE: 5})
        self.assertEqual(db.walks, 1)

    def test_a_count_that_fails_after_a_cached_walk_is_the_lookup_failing(self):
        db = _Palace({HOME: 3, OTHER: 4})
        instruments.session_paths(HOME, db.connect)  # the walk is cached now
        with instruments._SOURCE_LOCK:
            instruments._SOURCE_CACHE.clear()  # the counts must reach the backend again; the walk stays

        def down():
            raise ConnectionError("server closed the connection unexpectedly")

        with self.assertRaises(instruments.SessionLookupUnavailable):
            instruments.session_paths(HOME, down)
        self.assertEqual(db.walks, 1)

    def test_any_driver_error_in_a_count_after_a_cached_walk_is_the_lookup_failing(self):
        db = _Palace({HOME: 3, OTHER: 4})
        instruments.session_paths(HOME, db.connect)
        with instruments._SOURCE_LOCK:
            instruments._SOURCE_CACHE.clear()

        def timed_out():
            raise RuntimeError("canceling statement due to statement timeout")

        with self.assertRaises(instruments.SessionLookupUnavailable):
            instruments.session_paths(HOME, timed_out)

    def test_a_failed_walk_is_its_own_error_and_is_tried_again(self):
        db = _Palace({HOME: 3})
        db.fail = RuntimeError("canceling statement due to statement timeout")
        with self.assertRaises(instruments.SessionLookupUnavailable):
            instruments.session_paths(HOME, db.connect)
        db.fail = None
        self.assertEqual(instruments.session_paths(HOME, db.connect), {HOME: 3})


class TestAnyPathRoute(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        import main

        instruments.forget_sources()
        self.addCleanup(instruments.forget_sources)
        self.path = os.path.join(instruments.SOURCE_ROOT, "-h-raven", "aaaa.jsonl")
        self.db = _Palace({self.path: 2, SHARE: 5})
        for p in (patch.dict(os.environ, {"PALACE_API_KEY": "k"}), patch.object(main, "_postgres_dsn", lambda: "dsn"),
                  patch("psycopg2.connect", lambda *a, **k: self.db)):
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(main.app)

    def get(self, **params):
        return self.client.get("/status/source", params={"path": self.path, **params}, headers={"X-API-Key": "k"})

    def test_any_path_adds_the_count_of_each_path(self):
        r = self.get(any_path="true")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["drawers"], 2)
        self.assertEqual(r.json()["session_paths"], {self.path: 2, SHARE: 5})

    def test_exclude_leaves_out_the_path_as_sent_and_as_the_path_map_stores_it(self):
        mapped = "/daemon/share/lane-a/-h-raven/aaaa.jsonl"
        self.db.drawers.update({mapped: 4, "/srv/fleet/transcripts/lane-b/-h-raven/aaaa.jsonl": 6})
        with patch.dict(os.environ, {"PALACE_DAEMON_PATH_MAP": "/srv/fleet/transcripts/=/daemon/share/"}):
            r = self.get(any_path="true", exclude=SHARE)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            r.json()["session_paths"],
            {self.path: 2, "/srv/fleet/transcripts/lane-b/-h-raven/aaaa.jsonl": 6},
        )

    def test_without_exclude_every_path_is_answered(self):
        self.db.drawers["/daemon/share/lane-a/-h-raven/aaaa.jsonl"] = 4
        r = self.get(any_path="true")
        self.assertEqual(
            r.json()["session_paths"], {self.path: 2, SHARE: 5, "/daemon/share/lane-a/-h-raven/aaaa.jsonl": 4}
        )

    def test_without_exclude_a_path_map_filters_nothing(self):
        self.db.drawers["/daemon/share/lane-a/-h-raven/aaaa.jsonl"] = 4
        with patch.dict(os.environ, {"PALACE_DAEMON_PATH_MAP": "/srv/fleet/transcripts/=/daemon/share/"}):
            r = self.get(any_path="true")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            r.json()["session_paths"], {self.path: 2, SHARE: 5, "/daemon/share/lane-a/-h-raven/aaaa.jsonl": 4}
        )

    def test_without_it_nothing_is_walked(self):
        r = self.get()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("session_paths", r.json())
        self.assertEqual(self.db.walks, 0)

    def test_a_plain_request_is_answered_while_lookups_ask_during_a_walk(self):
        # The daemon reads sources on two threads: one walks, and a lookup that waited for it would hold the other.
        got = {}

        def ask():
            self.db.during = lambda: None

            def get(name, **params):
                got[name] = self.get(**params).status_code

            for name, params in (("lookup", {"any_path": "true"}), ("plain", {})):
                t = threading.Thread(target=get, args=(name,), kwargs=params, daemon=True)
                t.start()
                t.join(3)
            seen.update(got)

        seen = {}
        self.db.during = ask
        self.assertEqual(self.get(any_path="true").status_code, 200)
        self.assertEqual(seen, {"lookup": 503, "plain": 200})

    def test_a_count_that_fails_after_a_cached_walk_is_a_503_too(self):
        self.assertEqual(self.get(any_path="true").status_code, 200)  # caches the walk and the home path's count
        with instruments._SOURCE_LOCK:
            instruments._SOURCE_CACHE.pop(SHARE)  # another path's count must reach the backend again

        def down(*a, **k):
            raise ConnectionError("server closed the connection unexpectedly")

        with patch("psycopg2.connect", down):
            r = self.get(any_path="true")
        self.assertEqual(r.status_code, 503, r.text)
        self.assertNotIn("server closed", r.text)

    def test_a_failed_walk_is_a_503_that_carries_no_driver_text(self):
        self.db.fail = RuntimeError("secret-dsn-text")
        r = self.get(any_path="true")
        self.assertEqual(r.status_code, 503)
        self.assertNotIn("secret-dsn-text", r.text)


if __name__ == "__main__":
    unittest.main()
