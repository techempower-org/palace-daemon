"""A ``dry_run`` preview on every other mutating HTTP route (palace-daemon #329, Flow 1ab8da94).

#418 gave ``DELETE /memory/{id}``, ``/repair`` and ``/mine`` a ``?dry_run=true`` preview. These are the rest of the
routes that change something: ``POST /memory``, ``PATCH /memory/{id}``, ``POST /silent-save``, ``/flush``,
``/reload``, ``/backup``, ``/admin/refresh-rooms``, ``/graph/structural-stats``, ``/backfill-age`` and
``/backfill-age/indexes``. Each preview answers 200 with what the call would do. Each test asserts both halves: the
payload, and that the mutating step never ran (no write tool dispatched, no file written or removed, no cache
touched, no subprocess, no DDL). A control per route proves the same stubs see the mutation without ``dry_run``, so a
preview that silently mutated fails here, not passes. The flag has #418's grammar (exactly ``true`` or ``false``,
once; anything else a 422, after the auth check).

Run with::

    python -m unittest tests.test_dry_run_write_routes -v
"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
import backfill_routes  # noqa: E402
import rooms  # noqa: E402


def _envelope(payload: dict) -> dict:
    """Shape _unwrap expects: result.content[0].text is a JSON string."""
    return {"result": {"content": [{"text": json.dumps(payload)}]}}


class _FakeCol:
    """An already-open collection holding ``ids``; records every read."""

    def __init__(self, ids=("drawer_fake_1",)):
        self.ids = set(ids)
        self.reads = []

    def get(self, ids=None, include=None, **kw):
        self.reads.append(list(ids or []))
        return {"ids": [i for i in (ids or []) if i in self.ids]}


class _Base(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {"PALACE_API_KEY": ""}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        self.client = TestClient(main.app)
        self.calls = []

        async def _capture(request_dict, *a, **k):
            name = request_dict["params"]["name"]
            self.calls.append(name)
            if name in ("mempalace_add_drawer", "mempalace_update_drawer", "mempalace_diary_write"):
                return _envelope({"success": True, "drawer_id": "drawer_fake_1", "entry_id": "diary_fake_1"})
            return _envelope({"status": "ok"})

        for p in (patch.object(main, "_call", side_effect=_capture),
                  patch.object(main, "_held_wings", return_value=set()),
                  patch("novelty.compute_novelty_for_write", new=AsyncMock(return_value={}))):
            p.start()
            self.addCleanup(p.stop)
        self.col = _FakeCol()
        q = patch.object(main, "_open_collection_or_none", lambda: self.col)
        q.start()
        self.addCleanup(q.stop)


class TestStoreMemoryDryRun(_Base):
    def test_a_preview_files_nothing_and_says_where_it_would(self):
        r = self.client.post("/memory?dry_run=true", json={"content": "text built for the test", "wing": "Some_Wing",
                                                           "room": "decisions"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "held": False,
                                    "would_add": {"wing": "some_wing", "room": "decisions", "chars": 23}})
        self.assertEqual(self.calls, [], "a preview dispatched a tool")

    def test_a_preview_says_a_hold_would_refuse_it(self):
        held = MagicMock(message="wing some_wing is held")
        with patch.object(main, "_write_hold", new=AsyncMock(return_value=held)):
            r = self.client.post("/memory?dry_run=true", json={"content": "x", "wing": "some_wing",
                                                               "room": "decisions"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["held"])
        self.assertEqual(self.calls, [])

    def test_a_preview_still_refuses_a_bad_room(self):
        r = self.client.post("/memory?dry_run=true", json={"content": "x", "wing": "w", "room": "no-such-room"})
        self.assertEqual(r.status_code, 400)

    def test_control_without_dry_run_files(self):
        r = self.client.post("/memory", json={"content": "x", "wing": "w", "room": "decisions"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("mempalace_add_drawer", self.calls)


class TestUpdateMemoryDryRun(_Base):
    def test_a_preview_updates_nothing_and_names_the_fields(self):
        r = self.client.patch("/memory/drawer_fake_1?dry_run=true", json={"room": "decisions", "content": "new"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "held": False, "would_update": {
            "drawer_id": "drawer_fake_1", "found": True, "fields": ["content", "room"]}})
        self.assertEqual(self.calls, [])

    def test_a_preview_of_a_missing_drawer_says_not_found(self):
        r = self.client.patch("/memory/drawer_absent?dry_run=true", json={"wing": "w"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIs(r.json()["would_update"]["found"], False)

    def test_a_preview_on_a_cold_daemon_reads_nothing(self):
        with patch.object(main, "_open_collection_or_none", lambda: None):
            r = self.client.patch("/memory/drawer_fake_1?dry_run=true", json={"wing": "w"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["would_update"]["found"])
        self.assertIs(r.json()["collection_open"], False)

    def test_a_preview_still_refuses_an_empty_body_and_a_bad_room(self):
        self.assertEqual(self.client.patch("/memory/d?dry_run=true", json={}).status_code, 400)
        self.assertEqual(self.client.patch("/memory/d?dry_run=true", json={"room": "no-such-room"}).status_code, 400)

    def test_control_without_dry_run_updates(self):
        r = self.client.patch("/memory/drawer_fake_1", json={"wing": "w"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("mempalace_update_drawer", self.calls)


class TestSilentSaveDryRun(_Base):
    def setUp(self):
        super().setUp()
        self.enqueue = AsyncMock()
        self.write = AsyncMock(return_value={"success": True, "entry_id": "diary_fake_1"})
        for p in (patch.object(main, "_enqueue_pending_write", new=self.enqueue),
                  patch.object(main, "_do_silent_save_write", new=self.write)):
            p.start()
            self.addCleanup(p.stop)

    def test_a_preview_writes_and_queues_nothing(self):
        r = self.client.post("/silent-save?dry_run=true", json={"entry": "AUTO-SAVE text", "wing": "Some_Wing"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["would"], "write")
        self.assertEqual(r.json()["wing"], "some_wing")
        self.write.assert_not_awaited()
        self.enqueue.assert_not_awaited()

    def test_a_preview_during_a_rebuild_says_it_would_queue(self):
        with patch.dict(main._repair_state, {"in_progress": True, "mode": "rebuild"}):
            r = self.client.post("/silent-save?dry_run=true", json={"entry": "x", "wing": "w"})
        self.assertEqual(r.json()["would"], "queue")
        self.enqueue.assert_not_awaited()

    def test_a_preview_says_a_hold_would_refuse_it(self):
        with patch.object(main, "_write_hold", new=AsyncMock(return_value=MagicMock(message="held"))):
            r = self.client.post("/silent-save?dry_run=true", json={"entry": "x", "wing": "w"})
        self.assertEqual(r.json()["would"], "held")
        self.write.assert_not_awaited()

    def test_control_without_dry_run_writes(self):
        r = self.client.post("/silent-save", json={"entry": "x", "wing": "w"})
        self.assertEqual(r.status_code, 200, r.text)
        self.write.assert_awaited_once()


class TestFlushDryRun(_Base):
    def _ack(self, home, data):
        d = os.path.join(home, ".mempalace", "hook_state")
        os.makedirs(d)
        path = os.path.join(d, "last_checkpoint")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(data))
        return path

    def test_a_preview_reads_the_acknowledgement_and_keeps_it(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            path = self._ack(home, {"msgs": 12, "ts": "2026-12-28T08:00:00"})
            r = self.client.post("/flush?dry_run=true")
            self.assertTrue(os.path.exists(path), "a preview consumed the acknowledgement")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "would_acknowledge": {
            "pending": True, "count": 12, "timestamp": "2026-12-28T08:00:00"}})
        self.assertEqual(self.calls, [])

    def test_a_preview_with_nothing_pending(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            r = self.client.post("/flush?dry_run=true")
        self.assertEqual(r.json()["would_acknowledge"], {"pending": False, "count": 0, "timestamp": None})

    def test_a_symlinked_acknowledgement_is_not_followed(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            target = os.path.join(home, "elsewhere.json")
            with open(target, "w", encoding="utf-8") as f:
                f.write(json.dumps({"msgs": 99}))
            d = os.path.join(home, ".mempalace", "hook_state")
            os.makedirs(d)
            os.symlink(target, os.path.join(d, "last_checkpoint"))
            r = self.client.post("/flush?dry_run=true")
        self.assertEqual(r.json()["would_acknowledge"]["count"], None, "a symlink was read")
        self.assertIs(r.json()["would_acknowledge"]["unreadable"], True)

    def test_control_without_dry_run_acknowledges(self):
        r = self.client.post("/flush")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.calls, ["mempalace_memories_filed_away"])


class TestReloadDryRun(_Base):
    def test_a_preview_keeps_the_caches(self):
        client_sentinel, col_sentinel = object(), object()
        with patch.object(main._mp, "_client_cache", client_sentinel), \
                patch.object(main._mp, "_collection_cache", col_sentinel):
            r = self.client.post("/reload?dry_run=true")
            self.assertIs(main._mp._client_cache, client_sentinel)
            self.assertIs(main._mp._collection_cache, col_sentinel)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "would_clear": {"client_cache": True, "collection_cache": True}})

    def test_control_without_dry_run_clears(self):
        with patch.object(main._mp, "_client_cache", object()), patch.object(main._mp, "_collection_cache", object()):
            self.client.post("/reload")
            self.assertIsNone(main._mp._client_cache)


class TestBackupDryRun(_Base):
    def test_a_preview_writes_no_backup_and_makes_no_directory(self):
        with tempfile.TemporaryDirectory() as root:
            palace = os.path.join(root, "palace")
            os.makedirs(palace)
            open(os.path.join(palace, "chroma.sqlite3"), "wb").close()
            with patch.object(main._mp, "_config", MagicMock(palace_path=palace)), \
                    patch("sqlite3.connect", side_effect=AssertionError("a preview opened sqlite")):
                r = self.client.post("/backup?dry_run=true")
            self.assertEqual(sorted(os.listdir(root)), ["palace"], "a preview created the backup directory")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "would_backup": {"source_exists": True}})
        self.assertNotIn(root, r.text, "a preview names a server path")

    def test_a_preview_without_a_source_says_so(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(main._mp, "_config", MagicMock(palace_path=os.path.join(root, "palace"))):
            r = self.client.post("/backup?dry_run=true")
            self.assertEqual(os.listdir(root), [])
        self.assertIs(r.json()["would_backup"]["source_exists"], False)

    def test_control_without_dry_run_backs_up(self):
        with tempfile.TemporaryDirectory() as root:
            palace = os.path.join(root, "palace")
            os.makedirs(palace)
            open(os.path.join(palace, "chroma.sqlite3"), "wb").close()
            with patch.object(main._mp, "_config", MagicMock(palace_path=palace)):
                self.client.post("/backup")
            self.assertIn("palace.backup", os.listdir(root))


class TestRefreshRoomsDryRun(_Base):
    def test_a_preview_reads_the_rooms_and_keeps_the_cache(self):
        cached = {"decisions", "planning", "old-room"}
        fresh = {"decisions", "planning", "new-room"}
        with patch.object(rooms, "_canonical_rooms_cache", cached), \
                patch.object(rooms, "read_canonical_rooms", return_value=fresh, create=True):
            r = self.client.post("/admin/refresh-rooms?dry_run=true")
            self.assertIs(rooms._canonical_rooms_cache, cached, "a preview touched the rooms cache")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "would_refresh": {
            "rooms": ["decisions", "new-room", "planning"], "count": 3, "added": ["new-room"],
            "removed": ["old-room"]}})

    def test_control_without_dry_run_refreshes(self):
        with patch.object(rooms, "_canonical_rooms_cache", {"old-room"}), \
                patch.object(main._mp, "_config", MagicMock(backend="chroma")):
            r = self.client.post("/admin/refresh-rooms")
            self.assertNotIn("old-room", rooms._canonical_rooms_cache)
        self.assertTrue(r.json()["refreshed"])

    def test_the_uncached_read_and_the_cached_one_agree(self):
        with patch.object(rooms, "_canonical_rooms_cache", None), \
                patch.object(main._mp, "_config", MagicMock(backend="chroma")):
            self.assertEqual(rooms.read_canonical_rooms(), rooms.canonical_rooms())


class TestStructuralStatsDryRun(_Base):
    def test_a_preview_computes_nothing_and_keeps_the_cache(self):
        before = {"cached": "stats"}
        with patch.object(main, "_STRUCTURAL_STATS_CACHE", before), \
                patch.object(main, "_read_structural_stats", side_effect=AssertionError("a preview computed")), \
                patch.object(main, "_bench_lock_active", return_value=(False, "")):
            r = self.client.post("/graph/structural-stats?dry_run=true&with_modularity=false")
            self.assertIs(main._STRUCTURAL_STATS_CACHE, before)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "would_compute": {
            "with_modularity": False, "cached": True, "refused_by_bench_lock": False}})

    def test_a_preview_says_a_bench_lock_would_refuse_it(self):
        with patch.object(main, "_bench_lock_active", return_value=(True, "bench")), \
                patch.object(main, "_read_structural_stats", side_effect=AssertionError("a preview computed")):
            r = self.client.post("/graph/structural-stats?dry_run=true")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIs(r.json()["would_compute"]["refused_by_bench_lock"], True)

    def test_control_without_dry_run_computes(self):
        with patch.object(main, "_STRUCTURAL_STATS_CACHE", None), \
                patch.object(main, "_read_structural_stats", return_value={"x": 1}) as read, \
                patch.object(main, "_bench_lock_active", return_value=(False, "")):
            self.client.post("/graph/structural-stats")
            read.assert_called_once()


class TestBackfillAgeDryRun(_Base):
    def _patches(self):
        return (patch.object(main._mp, "_config", MagicMock(backend="postgres")),
                patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": "postgres://u:secret-built-for-the-test@h/d"}),
                patch("asyncio.create_subprocess_exec", side_effect=AssertionError("a preview spawned")),
                patch.object(backfill_routes, "_backfill_takes_env_dsn",
                             new=AsyncMock(side_effect=AssertionError("a preview probed"))))

    def test_a_preview_starts_nothing(self):
        state = dict(backfill_routes._backfill_state)
        p = self._patches()
        with p[0], p[1], p[2], p[3]:
            r = self.client.post("/backfill-age?dry_run=true", json={"wing": "w", "skip_entities": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "would_start": True, "already_running": False,
                                    "dsn_available": True, "flags": ["--wing", "w", "--skip-entities"]})
        self.assertEqual(backfill_routes._backfill_state, state, "a preview marked a backfill running")
        self.assertNotIn("secret-built-for-the-test", r.text)

    def test_a_preview_still_needs_postgres(self):
        with patch.object(main._mp, "_config", MagicMock(backend="chroma")):
            self.assertEqual(self.client.post("/backfill-age?dry_run=true").status_code, 503)

    def test_control_without_dry_run_starts(self):
        p = self._patches()
        started = AsyncMock(return_value=False)  # the probe says no: the real route refuses with a 503 after it
        with p[0], p[1], patch.object(backfill_routes, "_backfill_takes_env_dsn", new=started):
            r = self.client.post("/backfill-age")
        started.assert_awaited_once()
        self.assertEqual(r.status_code, 503)


def _index_conn(existing):
    conn = MagicMock()
    executed = []

    def make_cursor():
        cur = MagicMock()
        cur.fetchall.return_value = [(n,) for n in existing]
        cur.execute.side_effect = lambda sql, *a, **k: executed.append(sql)
        ctx = MagicMock()
        ctx.__enter__.return_value = cur
        ctx.__exit__.return_value = False
        return ctx

    conn.cursor.side_effect = make_cursor
    conn._executed = executed
    return conn


class TestBackfillIndexesDryRun(_Base):
    def _post(self, conn, path):
        with patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": "postgres://fake"}), \
                patch.object(main._mp, "_config", MagicMock(backend="postgres")), \
                patch("psycopg2.connect", return_value=conn):
            return self.client.post(path)

    def test_a_preview_reads_the_catalog_and_builds_nothing(self):
        conn = _index_conn(["idx_mentions_start_id"])
        r = self._post(conn, "/backfill-age/indexes?dry_run=true")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"dry_run": True, "already_present": ["idx_mentions_start_id"], "would_create": [
            "idx_mentions_end_id", "idx_relation_start_id", "idx_relation_end_id"]})
        self.assertEqual([s for s in conn._executed if "CREATE" in str(s).upper()], [], "a preview ran DDL")
        conn.close.assert_called()

    def test_control_without_dry_run_builds(self):
        conn = _index_conn([])
        self._post(conn, "/backfill-age/indexes")
        self.assertTrue([s for s in conn._executed if "CREATE INDEX" in str(s)])


class TestStrictGrammar(_Base):
    """#418's flag grammar on every new route: anything but one ``true``/``false`` is a 422 that runs nothing."""

    ROUTES = (("post", "/memory", {"content": "x", "wing": "w", "room": "decisions"}),
              ("patch", "/memory/drawer_fake_1", {"wing": "w"}),
              ("post", "/silent-save", {"entry": "x", "wing": "w"}),
              ("post", "/flush", None), ("post", "/reload", None), ("post", "/backup", None),
              ("post", "/admin/refresh-rooms", None), ("post", "/graph/structural-stats", None),
              ("post", "/backfill-age", None), ("post", "/backfill-age/indexes", None))

    def test_every_route_refuses_every_other_spelling(self):
        for method, path, body in self.ROUTES:
            for bad in ("1", "yes", "True", "", "true&dry_run=true"):
                with self.subTest(path=path, bad=bad):
                    kw = {"json": body} if body is not None else {}
                    r = getattr(self.client, method)(f"{path}?dry_run={bad}", **kw)
                    self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(self.calls, [])

    def test_a_malformed_flag_without_a_key_is_401_first(self):
        with patch.dict(os.environ, {"PALACE_API_KEY": "k-built-for-the-test"}):
            for method, path, body in self.ROUTES:
                with self.subTest(path=path):
                    kw = {"json": body} if body is not None else {}
                    r = getattr(self.client, method)(f"{path}?dry_run=yes", **kw)
                    self.assertEqual(r.status_code, 401, r.text)



class TestRoutesWithoutAPreviewRefuseTheFlag(_Base):
    """nebula N1 on 0918f326 (comment 8163860091): ``POST /mcp?dry_run=true`` dispatched a real add-drawer write, the
    flag silently ignored, so a caller asking for a preview wrote for real. The 7 POST routes with no preview refuse
    a ``dry_run`` parameter in any spelling (422, after auth) and run nothing: /mcp writes and cannot honour it with
    zero writes; the other 6 write nothing in the palace, and answering their usual result to a preview request
    would still be ignoring the flag."""

    ADD = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "mempalace_add_drawer",
                      "arguments": {"wing": "w", "room": "decisions", "content": "text built for the test"}}}
    ROUTES = (("/mcp", ADD), ("/cypher", {"query": "MATCH (n) RETURN n LIMIT 1"}), ("/embed", {"texts": ["x"]}),
              ("/viz/session", None), ("/search/hybrid", {"query": "x"}), ("/search/keyword", {"query": "x"}),
              ("/search/age-fused", {"query": "x"}))

    def _post(self, path, body, query):
        kw = {"json": body} if body is not None else {}
        return self.client.post(f"{path}?{query}", **kw)

    def test_mcp_with_dry_run_writes_nothing(self):
        r = self._post("/mcp", self.ADD, "dry_run=true")
        self.assertEqual(r.status_code, 422, r.text)
        self.assertIn("no dry_run preview", r.json()["detail"])
        self.assertEqual(self.calls, [], "POST /mcp?dry_run=true dispatched the write")

    def test_control_mcp_without_the_flag_dispatches_the_write(self):
        r = self.client.post("/mcp", json=self.ADD)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.calls, ["mempalace_add_drawer"])

    def test_every_route_without_a_preview_refuses_the_flag_in_any_spelling(self):
        for path, body in self.ROUTES:
            for query in ("dry_run=true", "dry_run=false", "dry_run=", "dry_run", "dry_run=1", "x=1&dry_run=true"):
                with self.subTest(path=path, query=query):
                    r = self._post(path, body, query)
                    self.assertEqual(r.status_code, 422, r.text)
                    detail = r.json().get("detail")
                    self.assertIsInstance(detail, str, "a body-validation 422, not the route's refusal")
                    self.assertIn("no dry_run preview", detail)
        self.assertEqual(self.calls, [])

    def test_a_flag_without_a_key_is_401_first(self):
        with patch.dict(os.environ, {"PALACE_API_KEY": "k-built-for-the-test"}):
            for path, body in self.ROUTES:
                with self.subTest(path=path):
                    self.assertEqual(self._post(path, body, "dry_run=true").status_code, 401)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
