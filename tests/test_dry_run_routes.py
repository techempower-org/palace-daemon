"""A ``dry_run`` preview on the destructive HTTP routes (palace-daemon #329).

``DELETE /memory/{id}`` and ``POST /repair`` (prune, rebuild, light) take
``?dry_run=true``: the answer is 200 with what the call would do, and nothing
changes. Each test asserts both halves: the preview payload, and that the
mutating call never ran (no ``mempalace_delete_drawer`` dispatch, no
``prune_corrupt`` / ``rebuild_index``, the client caches untouched, no repair
marked in progress). A control per route proves the same stubs do see the
mutation when ``dry_run`` is absent, so a preview that silently mutated would
fail here, not pass.

Run with::

    python -m unittest tests.test_dry_run_routes -v
"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
from search_models import MineBody  # noqa: E402


def _envelope(payload: dict) -> dict:
    """Shape _unwrap expects: result.content[0].text is a JSON string."""
    return {"result": {"content": [{"text": json.dumps(payload)}]}}


_DRAWER = {"drawer_id": "drawer_fake_1", "wing": "w", "room": "r", "content": "sample text built for the test"}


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
            if name == "mempalace_get_drawer":
                return _envelope(_DRAWER)
            if name == "mempalace_delete_drawer":
                return _envelope({"success": True, "drawer_id": _DRAWER["drawer_id"]})
            return _envelope({})

        p = patch.object(main, "_call", side_effect=_capture)
        p.start()
        self.addCleanup(p.stop)


class TestDeleteDryRun(_Base):
    def test_dry_run_previews_and_never_deletes(self):
        r = self.client.delete("/memory/drawer_fake_1", params={"dry_run": "true"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIs(body["dry_run"], True)
        self.assertEqual(body["would_delete"], _DRAWER)
        self.assertIn("mempalace_get_drawer", self.calls)
        self.assertNotIn("mempalace_delete_drawer", self.calls)

    def test_control_without_dry_run_deletes(self):
        r = self.client.delete("/memory/drawer_fake_1")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("mempalace_delete_drawer", self.calls)
        self.assertNotIn("dry_run", r.json())


class _FakeCollection:
    def count(self):
        return 7


class TestRepairDryRun(_Base):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="dryrun-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.mutations = []

        def _scan(palace_path):
            with open(os.path.join(palace_path, "corrupt_ids.txt"), "w", encoding="utf-8") as f:
                f.write("id_a\nid_b\n\nid_c\n")

        def _prune(palace_path=None, confirm=False):
            self.mutations.append("prune")

        def _rebuild(palace_path):
            self.mutations.append("rebuild")

        fake_repair = types.SimpleNamespace(scan_palace=_scan, prune_corrupt=_prune, rebuild_index=_rebuild)
        for target, attr, value in (
            (main, "_mp_repair", fake_repair),
            (main._mp, "_config", types.SimpleNamespace(palace_path=self.tmp, backend="postgres")),
            (main._mp, "_client_cache", "sentinel-client"),
            (main._mp, "_collection_cache", "sentinel-collection"),
            (main._mp, "_get_collection", lambda *a, **k: _FakeCollection()),
        ):
            p = patch.object(target, attr, value, create=True)
            p.start()
            self.addCleanup(p.stop)

        async def _noop():
            return None

        p = patch.object(main, "_warn_if_hnsw_threads_unset", _noop)
        p.start()
        self.addCleanup(p.stop)

    def _caches_untouched(self):
        self.assertEqual(main._mp._client_cache, "sentinel-client")
        self.assertEqual(main._mp._collection_cache, "sentinel-collection")

    def test_prune_dry_run_counts_and_never_prunes(self):
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "prune"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIs(body["dry_run"], True)
        self.assertEqual(body["mode"], "prune")
        self.assertEqual(body["would_prune"], 3)
        self.assertEqual(self.mutations, [])
        self._caches_untouched()
        self.assertFalse(main._repair_state["in_progress"])

    def test_rebuild_dry_run_counts_and_never_rebuilds(self):
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "rebuild"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIs(body["dry_run"], True)
        self.assertEqual(body["mode"], "rebuild")
        self.assertEqual(body["would_rebuild_drawers"], 7)
        self.assertEqual(self.mutations, [])
        self._caches_untouched()
        self.assertFalse(main._repair_state["in_progress"])

    def test_rebuild_dry_run_with_no_collection_counts_zero(self):
        with patch.object(main._mp, "_get_collection", lambda *a, **k: None):
            r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "rebuild"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["would_rebuild_drawers"], 0)
        self.assertEqual(self.mutations, [])

    def test_light_dry_run_keeps_caches(self):
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "light"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIs(body["dry_run"], True)
        self.assertEqual(body["would_clear_caches"], True)
        self._caches_untouched()

    def test_control_prune_without_dry_run_prunes(self):
        r = self.client.post("/repair", json={"mode": "prune"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.mutations, ["prune"])

    def test_control_rebuild_without_dry_run_rebuilds(self):
        r = self.client.post("/repair", json={"mode": "rebuild"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.mutations, ["rebuild"])

    def test_dry_run_still_validates_mode(self):
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "nuke"})
        self.assertEqual(r.status_code, 400)


class _FakeProc:
    returncode = 0

    async def communicate(self):
        return b"DRY RUN: 2 files would be mined\n", b""


class TestMineDryRun(unittest.IsolatedAsyncioTestCase):
    """``POST /mine?dry_run=true`` runs ``mempalace mine --dry-run``, blocking, and never queues."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        with open(os.path.join(self.dir, "notes.md"), "w", encoding="utf-8") as fh:
            fh.write("# sample built for the test\n")
        self.argv = []

        async def _spawn(cmd, *a, **k):
            self.argv.append(list(cmd))
            return _FakeProc()

        self.enq = AsyncMock()
        self._patches = [
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_check_auth", side_effect=lambda *_a, **_k: None),
            patch.object(main, "_automine_disabled", return_value=(False, "")),
            patch.object(main, "_bench_lock_active", return_value=(False, "")),
            patch.object(main, "_spawn_mine", side_effect=_spawn),
            patch.object(main, "_enqueue_pending_mine", new=self.enq),
            patch.object(main, "_kick_mine_drain", return_value=None),
            patch.object(main._mp, "_config", types.SimpleNamespace(backend="postgres", palace_path=self.dir)),
        ]
        for p in self._patches:
            p.start()
        self._orig_repair = dict(main._repair_state)
        main._repair_state["in_progress"] = False

    def tearDown(self):
        for p in self._patches:
            p.stop()
        main._repair_state.clear()
        main._repair_state.update(self._orig_repair)
        self.tmp.cleanup()

    async def _mine(self, dry_run, **overrides):
        fields = {"dir": self.dir, "mode": "projects", "wing": "w"}
        fields.update(overrides)
        req = MagicMock()
        req.json = AsyncMock(return_value=fields)
        req.app.state.active_mines = set()
        if dry_run is None:
            return await main.mine(req, MineBody(**fields), x_api_key=None)
        return await main.mine(req, MineBody(**fields), dry_run=dry_run, x_api_key=None)

    async def test_dry_run_passes_the_flag_and_marks_the_answer(self):
        result = await self._mine(True)
        self.assertEqual(len(self.argv), 1)
        self.assertEqual(self.argv[0][-1], "--dry-run")
        self.assertIs(result["dry_run"], True)
        self.enq.assert_not_called()

    async def test_dry_run_during_a_rebuild_previews_instead_of_queueing(self):
        main._repair_state.update({"in_progress": True, "mode": "rebuild"})
        result = await self._mine(True)
        self.enq.assert_not_called()
        self.assertEqual(self.argv[0][-1], "--dry-run")
        self.assertIs(result["dry_run"], True)

    async def test_background_dry_run_is_refused_and_queues_nothing(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as cm:
            await self._mine(True, background=True)
        self.assertEqual(cm.exception.status_code, 400)
        self.enq.assert_not_called()
        self.assertEqual(self.argv, [])

    async def test_dry_run_ignores_the_disk_floor(self):
        with patch.object(main, "_mine_disk_floor_problem", return_value="disk below floor"):
            result = await self._mine(True)
        self.assertNotIn("skipped", result)
        self.assertEqual(self.argv[0][-1], "--dry-run")

    async def test_control_plain_mine_has_no_flag(self):
        with patch.object(main, "_mine_disk_floor_problem", return_value=None):
            result = await self._mine(None)
        self.assertEqual(len(self.argv), 1)
        self.assertNotIn("--dry-run", self.argv[0])
        self.assertNotIn("dry_run", result)

    async def test_control_rebuild_queues_a_plain_mine(self):
        main._repair_state.update({"in_progress": True, "mode": "rebuild"})
        result = await self._mine(None)
        self.enq.assert_called_once()
        self.assertTrue(result.get("queued"))


if __name__ == "__main__":
    unittest.main()
