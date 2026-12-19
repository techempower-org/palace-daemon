"""``?dry_run=true`` on the routes that mutate and can preview (#329): DELETE /memory/{id}, POST /repair, POST /mine.

Each answers 200 with what it would do and writes nothing: no delete call, no repair begun (no in-progress state,
nothing queued), no scan / prune / rebuild / cache clear, no real mine (mempalace's own ``--dry-run``, the child told it
is not daemon-strict). Every destructive call is a recording stand-in, so "changes nothing" is checked as "the call
that would change it never ran"; a control without the flag shows each one does run.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

import main


def _envelope(payload):
    return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}


class _Base(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {"PALACE_API_KEY": ""}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        self.client = TestClient(main.app)
        self._repair = dict(main._repair_state)
        main._repair_state.update(in_progress=False, mode=None, started_at=None)
        self.addCleanup(lambda: (main._repair_state.clear(), main._repair_state.update(self._repair)))


class TestDeleteDryRun(_Base):
    def setUp(self):
        super().setUp()
        self.tools = []

        async def fake_call(request_dict, *a, **k):
            name = request_dict["params"]["name"]
            self.tools.append(name)
            if name == "mempalace_get_drawer":
                return _envelope({"drawer_id": "d-1", "wing": "w", "content": "hello"})
            return _envelope({"success": True, "deleted": "d-1"})

        p = patch.object(main, "_call", new=AsyncMock(side_effect=fake_call))
        p.start()
        self.addCleanup(p.stop)

    def test_a_dry_run_reads_the_drawer_and_deletes_nothing(self):
        r = self.client.delete("/memory/d-1?dry_run=true")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["would_delete"]["drawer_id"], "d-1")
        self.assertEqual(self.tools, ["mempalace_get_drawer"])

    def test_without_the_flag_it_deletes(self):
        r = self.client.delete("/memory/d-1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.tools, ["mempalace_delete_drawer"])


class TestRepairDryRun(_Base):
    def setUp(self):
        super().setUp()
        self.palace = tempfile.TemporaryDirectory()
        self.addCleanup(self.palace.cleanup)
        self.calls = []
        fake_repair = MagicMock()

        def scan(path):
            self.calls.append("scan")
            with open(os.path.join(path, "corrupt_ids.txt"), "w", encoding="utf-8") as f:
                f.write("id-a\nid-b\n")

        fake_repair.scan_palace.side_effect = scan
        fake_repair.prune_corrupt.side_effect = lambda **k: self.calls.append("prune")
        fake_repair.rebuild_index.side_effect = lambda *a: self.calls.append("rebuild")
        collection = MagicMock()
        collection.count.return_value = 42
        cfg = MagicMock(palace_path=self.palace.name, backend="postgres")
        for p in (patch.object(main, "_mp_repair", fake_repair), patch.object(main._mp, "_config", cfg),
                  patch.object(main._mp, "_get_collection", return_value=collection),
                  patch.object(main, "_warn_if_hnsw_threads_unset", new=AsyncMock()),
                  patch.object(main, "_drain_pending_writes", new=AsyncMock(return_value=0)),
                  patch.object(main, "_drain_pending_mines", new=AsyncMock(return_value=0))):
            p.start()
            self.addCleanup(p.stop)
        self.cached = object()
        main._mp._client_cache = self.cached

    def _post(self, mode, dry=True):
        return self.client.post("/repair" + ("?dry_run=true" if dry else ""), json={"mode": mode})

    def test_prune_previews_the_listed_ids_and_writes_nothing(self):
        """prune deletes exactly the ids corrupt_ids.txt lists, so the preview counts them. It must not scan (a scan
        rewrites the file): the file's bytes and mtime are unchanged, and nothing is pruned."""
        f = os.path.join(self.palace.name, "corrupt_ids.txt")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("x-1\nx-2\nx-3\n")
        os.utime(f, (1_700_000_000, 1_700_000_000))
        before = (open(f, "rb").read(), os.stat(f).st_mtime_ns)
        r = self._post("prune")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["would_prune"], 3)
        self.assertIn("corrupt_file_mtime", body)
        self.assertEqual((open(f, "rb").read(), os.stat(f).st_mtime_ns), before)
        self.assertEqual(self.calls, [])
        self.assertFalse(main._repair_state["in_progress"])
        self.assertIs(main._mp._client_cache, self.cached)

    def test_prune_preview_without_a_list_creates_none(self):
        body = self._post("prune").json()
        self.assertEqual(body["would_prune"], 0)
        self.assertIn("run mode=scan first", body["would"])
        self.assertEqual(os.listdir(self.palace.name), [])
        self.assertEqual(self.calls, [])

    def test_rebuild_reports_what_it_would_hold_and_rebuilds_nothing(self):
        body = self._post("rebuild").json()
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["drawer_count"], 42)
        self.assertIn("every slot", body["would"])
        self.assertEqual(self.calls, [])
        self.assertFalse(main._repair_state["in_progress"])

    def test_light_clears_no_cache(self):
        body = self._post("light").json()
        self.assertTrue(body["dry_run"])
        self.assertIs(main._mp._client_cache, self.cached)

    def test_a_dry_run_during_a_repair_says_the_real_call_would_be_refused(self):
        main._repair_state.update(in_progress=True, mode="rebuild")
        body = self._post("light").json()
        self.assertIn("409", body["note"])
        self.assertTrue(main._repair_state["in_progress"])  # untouched

    def test_without_the_flag_prune_prunes(self):
        r = self._post("prune", dry=False)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls, ["prune"])


class TestMineDryRun(_Base):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.spawns = []

        async def fake_spawn(cmd, extra_env=None):
            self.spawns.append((list(cmd), dict(extra_env or {})))
            proc = MagicMock()
            proc.communicate = AsyncMock(return_value=(b"would file 3 drawers from 2 files", b""))
            proc.returncode = 0
            return proc

        self.invalidate = MagicMock()
        self.enqueue = AsyncMock()
        for p in (patch.object(main, "_spawn_mine", new=fake_spawn),
                  patch.object(main, "_translate_client_path", side_effect=lambda q: q),
                  patch.object(main, "_mineable_path_problem", return_value=None),
                  patch.object(main, "_mine_disk_floor_problem", return_value="disk below the floor"),
                  patch.object(main, "_enqueue_pending_mine", new=self.enqueue),
                  patch.object(main, "_kick_mine_drain", MagicMock()),
                  patch.object(main._STATUS_SNAPSHOT, "invalidate", self.invalidate),
                  patch.object(main._mp, "_config", MagicMock(backend="postgres")),
                  patch.dict(os.environ, {"PALACE_DISABLE_AUTOMINE": ""}, clear=False)):
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(main, "_bench_lock_active", return_value=(False, ""))
        p.start()
        self.addCleanup(p.stop)

    def _post(self, dry=True, **body):
        return self.client.post("/mine" + ("?dry_run=true" if dry else ""),
                                json={"dir": self.dir.name, "wing": "general", "mode": "projects", **body})

    def test_a_dry_run_runs_mempalace_with_dry_run_and_not_strict(self):
        r = self._post(background=True)  # background is ignored: a dry run answers with its output
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["dry_run"])
        self.assertIn("would file 3 drawers", body["stdout"])
        self.assertEqual(len(self.spawns), 1)
        cmd, env = self.spawns[0]
        self.assertEqual(cmd[-1], "--dry-run")
        self.assertEqual(env.get("PALACE_DAEMON_STRICT"), "0")
        self.enqueue.assert_not_called()
        self.invalidate.assert_not_called()  # nothing changed: the caches stay

    def test_a_dry_run_during_a_rebuild_is_skipped(self):
        main._repair_state.update(in_progress=True, mode="rebuild")
        body = self._post().json()
        self.assertTrue(body["skipped"] and body["dry_run"])
        self.assertEqual(self.spawns, [])
        self.enqueue.assert_not_called()

    def test_without_the_flag_a_background_mine_is_queued_and_no_dry_run_is_passed(self):
        r = self._post(dry=False, background=True)
        self.assertEqual(r.status_code, 202)
        self.enqueue.assert_called_once()
        self.assertEqual(self.spawns, [])


if __name__ == "__main__":
    unittest.main()
