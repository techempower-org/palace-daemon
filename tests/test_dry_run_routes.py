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
import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import stat
import sys
import tempfile
import types
import threading
import time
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


_CKPT_MODULE = "mempalace.jsonl_checkpoint"


@contextlib.contextmanager
def _checkpoint_module(value):
    """``sys.modules`` holds ``value`` as the miner's checkpoint module for the block, and the old entry after.
    None makes its import fail (as on a mempalace release without it, Flow b2dc41c2)."""
    missing = object()
    old = sys.modules.get(_CKPT_MODULE, missing)
    sys.modules[_CKPT_MODULE] = value
    try:
        yield
    finally:
        if old is missing:
            sys.modules.pop(_CKPT_MODULE, None)
        else:
            sys.modules[_CKPT_MODULE] = old


def _fake_checkpoint_module(**attrs):
    mod = types.ModuleType(_CKPT_MODULE)
    for k, v in attrs.items():
        setattr(mod, k, v)
    return mod


_DRAWER = {"drawer_id": "drawer_fake_1", "wing": "w", "room": "r", "content": "sample text built for the test"}


class _FakeDrawerCol:
    """An already-open collection, as the backends answer ``get``: the rows it holds, and every read it saw."""

    def __init__(self, ids=("drawer_fake_1",), group=None, fail=None):
        self.ids, self.group, self.fail, self.gets = set(ids), group, fail, []

    def get(self, ids=None, where=None, include=None, **kw):
        self.gets.append({"ids": ids, "where": where, "include": include})
        if self.fail is not None:
            raise self.fail
        if ids is not None:
            hit = [i for i in ids if i in self.ids]
            return {"ids": hit, "documents": ["sample text built for the test"] * len(hit),
                    "metadatas": [{"wing": "w"}] * len(hit)}
        if where is not None and self.group:
            return {"ids": [f"{self.group}_c0"], "documents": ["chunk built for the test"],
                    "metadatas": [{"parent_drawer_id": self.group, "chunk_index": 0, "wing": "w"}]}
        return {"ids": [], "documents": [], "metadatas": []}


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
        self.col = _FakeDrawerCol()
        q = patch.object(main, "_open_collection_or_none", lambda: self.col)
        q.start()
        self.addCleanup(q.stop)


class TestDeleteDryRun(_Base):
    def test_a_preview_on_a_cold_daemon_reads_nothing(self):
        """Review round 4: with no open collection the drawer read would open one; the preview never does."""
        with patch.object(main, "_open_collection_or_none", lambda: None):
            r = self.client.delete("/memory/drawer_fake_1", params={"dry_run": "true"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            r.json(),
            {"dry_run": True, "would_delete": {"drawer_id": "drawer_fake_1", "found": None}, "collection_open": False},
        )
        self.assertEqual(self.calls, [], "nothing was read, nothing deleted")

    def test_dry_run_previews_and_never_deletes(self):
        r = self.client.delete("/memory/drawer_fake_1", params={"dry_run": "true"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIs(body["dry_run"], True)
        # review round 2: the id and found only; no text, metadata, wing, room or length
        self.assertEqual(body["would_delete"], {"drawer_id": "drawer_fake_1", "found": True})
        self.assertNotIn(_DRAWER["content"], r.text, "a preview never returns the drawer's text")
        self.assertNotIn("metadata", r.text)
        for key in ("wing", "room", "chars"):
            self.assertNotIn(key, body["would_delete"])
        # review round 5: read from the open collection, no tool dispatched at all
        self.assertEqual(self.calls, [], "a preview dispatches no tool")
        self.assertTrue(self.col.gets, "the preview did not read the open collection")

    def test_dry_run_of_a_missing_drawer_says_not_found(self):
        r = self.client.delete("/memory/drawer_gone", params={"dry_run": "true"})
        self.assertEqual(r.json()["would_delete"], {"drawer_id": "drawer_gone", "found": False})
        self.assertEqual(self.calls, [])

    def test_a_preview_reads_the_collection_it_captured_and_never_the_getter(self):
        """Review round 5: the cache is read once; if a reload or repair clears it before the read, the read
        still goes to the captured collection, and mempalace's getter (which would open one) is never called."""
        seen = []

        def _once():
            seen.append(1)
            return self.col if len(seen) == 1 else None

        opened = []
        with patch.object(main, "_open_collection_or_none", _once), \
                patch.object(main._mp, "_get_collection", side_effect=lambda *a, **k: opened.append(a)):
            r = self.client.delete("/memory/drawer_fake_1", params={"dry_run": "true"})
        self.assertEqual(r.json()["would_delete"], {"drawer_id": "drawer_fake_1", "found": True})
        self.assertEqual((len(seen), opened, self.calls), (1, [], []))
        self.assertEqual(self.col.gets[0]["ids"], ["drawer_fake_1"])

    def test_a_logical_drawer_is_found_as_the_delete_tool_finds_it(self):
        """A logical drawer id has no row of its own, only its chunk group: mempalace's resolver finds it."""
        self.col = _FakeDrawerCol(ids=(), group="drawer_logical_1")
        r = self.client.delete("/memory/drawer_logical_1", params={"dry_run": "true"})
        self.assertEqual(r.json()["would_delete"], {"drawer_id": "drawer_logical_1", "found": True})
        self.assertNotIn("chunk built for the test", r.text)

    def test_without_the_resolver_a_direct_read_without_documents(self):
        """An installed mempalace without the resolver: one id read, documents not asked for."""
        with patch.object(main._mp, "_collection_logical_drawer_record", None, create=True):
            self.assertTrue(main._drawer_found_in(self.col, "drawer_fake_1"))
            self.assertFalse(main._drawer_found_in(self.col, "drawer_gone"))
        self.assertEqual(self.col.gets[-1], {"ids": ["drawer_gone"], "where": None, "include": []})

    def test_a_failed_read_is_said_not_guessed(self):
        self.col = _FakeDrawerCol(fail=RuntimeError("fake failure built for the test"))
        r = self.client.delete("/memory/drawer_fake_1", params={"dry_run": "true"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            r.json(),
            {"dry_run": True, "would_delete": {"drawer_id": "drawer_fake_1", "found": None}, "read_failed": True},
        )
        self.assertNotIn("fake failure built for the test", r.text)
        self.assertEqual(self.calls, [])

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
            self.mutations.append("scan")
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
            (main, "_open_collection_or_none", lambda: _FakeCollection()),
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

    def _tree(self):
        """Every entry under the palace dir: (path, mode, size, mtime_ns, content hash), by lstat; only regular
        files are read (a FIFO would block the snapshot itself, a link is not followed). A preview must leave
        it equal."""
        out = {}
        for dirpath, dirs, files in os.walk(self.tmp):
            for name in dirs + files:  # a new empty directory counts too (review round 4)
                fp = os.path.join(dirpath, name)
                st = os.lstat(fp)
                data = b""
                if stat.S_ISREG(st.st_mode):
                    with open(fp, "rb") as f:
                        data = f.read()
                out[os.path.relpath(fp, self.tmp)] = (st.st_mode, st.st_size, st.st_mtime_ns, hash(data))
        return out

    def test_prune_dry_run_counts_and_never_prunes(self):
        with open(os.path.join(self.tmp, "corrupt_ids.txt"), "w", encoding="utf-8") as f:
            f.write("id_a\nid_b\n\nid_c\n")
        before = self._tree()
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "prune"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIs(body["dry_run"], True)
        self.assertEqual(body["mode"], "prune")
        self.assertEqual(body["would_prune"], 3)
        self.assertEqual(body["scan_file"], "present")
        self.assertNotIn(self.tmp, r.text, "no server path in a preview")
        self.assertEqual(self.mutations, [], "no scan, no prune")
        self.assertEqual(self._tree(), before, "the palace dir is byte-for-byte unchanged")
        self._caches_untouched()
        self.assertFalse(main._repair_state["in_progress"])

    def test_prune_dry_run_without_a_scan_file_creates_none(self):
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "prune"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["would_prune"], r.json()["scan_file"]), (0, "absent"))
        self.assertEqual(self._tree(), {}, "no file appears")
        self.assertEqual(self.mutations, [])

    def test_scan_dry_run_runs_no_scan_and_writes_nothing(self):
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "scan"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIs(r.json()["would_scan"], True)
        self.assertEqual(self.mutations, [])
        self.assertEqual(self._tree(), {})

    def test_a_symlinked_scan_file_is_not_followed(self):
        """Review round 2: a defined answer (200, ``not_a_regular_file``, 0), the target unread, nothing changed."""
        target = os.path.join(self.tmp, "elsewhere.txt")
        with open(target, "w", encoding="utf-8") as f:
            f.write("x\n")
        os.symlink(target, os.path.join(self.tmp, "corrupt_ids.txt"))
        before = self._tree()
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "prune"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["would_prune"], r.json()["scan_file"]), (0, "not_a_regular_file"))
        self.assertEqual(self._tree(), before)
        self.assertEqual(self.mutations, [])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs mkfifo")
    def test_a_fifo_scan_file_is_never_read(self):
        """Review round 2: a FIFO named corrupt_ids.txt would block a read forever; it is answered, not read."""
        os.mkfifo(os.path.join(self.tmp, "corrupt_ids.txt"))
        before = self._tree()
        done = []

        def call():
            done.append(self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "prune"}))

        t = threading.Thread(target=call, daemon=True)
        t.start()
        t.join(20)
        self.assertFalse(t.is_alive(), "the preview blocked on the FIFO")
        self.assertEqual(done[0].status_code, 200, done[0].text)
        self.assertEqual((done[0].json()["would_prune"], done[0].json()["scan_file"]), (0, "not_a_regular_file"))
        self.assertEqual(self._tree(), before)

    def test_an_unreadable_scan_file_is_said_so(self):
        with patch.object(main.os, "open", side_effect=PermissionError("denied")):
            state, count = main._count_listed_corrupt(os.path.join(self.tmp, "nowhere-but-stat.txt"))
        self.assertEqual((state, count), ("absent", 0))
        path = os.path.join(self.tmp, "corrupt_ids.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("id_a\n")
        with patch.object(main.os, "open", side_effect=PermissionError("denied")):
            self.assertEqual(main._count_listed_corrupt(path), ("unreadable", 0))

    def test_rebuild_dry_run_counts_and_never_rebuilds(self):
        r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "rebuild"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIs(body["dry_run"], True)
        self.assertEqual(body["mode"], "rebuild")
        self.assertEqual(body["would_rebuild_drawers"], 7)
        self.assertIs(body["collection_open"], True)
        self.assertEqual(self.mutations, [])
        self._caches_untouched()
        self.assertFalse(main._repair_state["in_progress"])

    def test_rebuild_dry_run_on_a_cold_daemon_never_opens_the_collection(self):
        """Review round 3: opening may initialize storage; a preview on a cold daemon answers without a count."""

        opened = []

        def _must_not_open(*a, **k):
            opened.append(1)  # recorded first: a caller that swallows the raise is still caught (xreview r5 on #453)
            raise AssertionError("a preview opened the collection")

        with patch.object(main, "_open_collection_or_none", lambda: None), \
                patch.object(main._mp, "_get_collection", _must_not_open):
            r = self.client.post("/repair", params={"dry_run": "true"}, json={"mode": "rebuild"})
        self.assertEqual(opened, [], "a preview tried to open the collection")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["would_rebuild_drawers"], r.json()["collection_open"]), (None, False))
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


class TestOpenCollection(unittest.TestCase):
    def test_the_open_collection_is_read_from_the_session_cache_only(self):
        """Review round 3: the rebuild preview's source never opens a collection, it reads the cache."""
        session = types.SimpleNamespace(_collection_cache=None)
        with patch.dict(sys.modules, {"mempalace.mcp_server._session": session}):
            self.assertIsNone(main._open_collection_or_none())
            session._collection_cache = "the-open-one"
            self.assertEqual(main._open_collection_or_none(), "the-open-one")


class TestStrictGrammar(_Base):
    """``dry_run`` is exactly ``true`` or ``false``, once (review round 1); anything else is a 422 that runs nothing."""

    BAD = (["1"], ["yes"], ["on"], ["TRUE"], ["True"], [""], ["true", "true"], ["true", "false"], ["0"])

    def test_delete_refuses_every_other_spelling(self):
        for vals in self.BAD:
            with self.subTest(vals=vals):
                self.calls.clear()
                r = self.client.delete("/memory/drawer_fake_1", params=[("dry_run", v) for v in vals])
                self.assertEqual(r.status_code, 422, r.text)
                self.assertEqual(self.calls, [], "nothing is read or deleted")

    def test_repair_refuses_every_other_spelling(self):
        for vals in self.BAD:
            with self.subTest(vals=vals):
                with patch.object(main, "_mp_repair") as rep_mod:
                    r = self.client.post("/repair", params=[("dry_run", v) for v in vals], json={"mode": "prune"})
                self.assertEqual(r.status_code, 422, r.text)
                rep_mod.prune_corrupt.assert_not_called()

    def test_mine_refuses_every_other_spelling(self):
        for vals in self.BAD:
            with self.subTest(vals=vals):
                with patch.object(main, "_spawn_mine") as spawn:
                    r = self.client.post("/mine", params=[("dry_run", v) for v in vals], json={"dir": "/nowhere"})
                self.assertEqual(r.status_code, 422, r.text)
                spawn.assert_not_called()

    def test_a_malformed_flag_without_a_key_is_401_first(self):
        """Review round 2: the 422 comes after the auth check, so a caller without a key learns nothing."""
        with patch.dict(os.environ, {"PALACE_API_KEY": "fake-key-built-for-the-test"}):
            for method, path, kw in (
                ("delete", "/memory/drawer_fake_1", {}),
                ("post", "/repair", {"json": {"mode": "prune"}}),
                ("post", "/mine", {"json": {"dir": "/nowhere"}}),
            ):
                with self.subTest(path=path):
                    r = getattr(self.client, method)(path, params={"dry_run": "yes"}, **kw)
                    self.assertEqual(r.status_code, 401, r.text)
                    r = getattr(self.client, method)(
                        path, params={"dry_run": "yes"}, headers={"x-api-key": "fake-key-built-for-the-test"}, **kw
                    )
                    self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(self.calls, [], "nothing is read or deleted")

    def test_the_flag_is_the_last_parameter(self):
        """Review round 2: an old positional call (x_api_key after the route's own arguments) keeps its meaning."""
        import inspect

        for fn in (main.delete_memory, main.repair, main.mine):
            with self.subTest(fn=fn.__name__):
                names = list(inspect.signature(fn).parameters)
                self.assertEqual(names[-2:], ["x_api_key", "dry_run"])

    def test_explicit_false_is_the_real_delete(self):
        r = self.client.delete("/memory/drawer_fake_1", params={"dry_run": "false"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("mempalace_delete_drawer", self.calls)
        self.assertNotIn("dry_run", r.json())


class _FakeProc:
    returncode = 0

    async def communicate(self):
        return b"DRY RUN: 2 files would be mined\n", b""


class _HangingProc:
    """A mine child that runs until killed (or told to finish): records the kill, the reap, and whether the
    preview's store still existed when the child was reaped."""

    def __init__(self):
        self.returncode = None
        self.killed = self.reaped = False
        self.store = None
        self.store_at_reap = None
        self._done = asyncio.Event()

    def kill(self):  # as asyncio's Process: the signal is sent, the returncode comes with the reap
        self.killed = True
        self._exit = -signal.SIGKILL
        self._done.set()

    def finish(self):
        self._exit = 0
        self._done.set()

    async def wait(self):
        await self._done.wait()
        self.returncode = self._exit
        self.reaped = True
        self.store_at_reap = bool(self.store) and os.path.isdir(self.store)
        return self.returncode

    async def communicate(self):
        await self.wait()
        return b"", b""


class TestMineDryRun(unittest.IsolatedAsyncioTestCase):
    """``POST /mine?dry_run=true`` runs ``mempalace mine --dry-run``, blocking, and never queues."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        with open(os.path.join(self.dir, "notes.md"), "w", encoding="utf-8") as fh:
            fh.write("# sample built for the test\n")
        self.argv = []

        self.spawn_env = []

        async def _spawn(cmd, extra_env=None, *a, **k):
            self.argv.append(list(cmd))
            self.spawn_env.append(dict(extra_env or {}))
            store = (extra_env or {}).get("MEMPALACE_MINE_CHECKPOINT_DIR")
            self.store_seen = (store, os.path.isdir(store) if store else None,
                               stat.S_IMODE(os.stat(store).st_mode) if store else None)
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
            patch.object(main, "_mine_disk_floor_problem", return_value=None),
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

    async def _mine(self, dry_run, *, only=False, **overrides):
        # only=True: the body is exactly the overrides plus dir (a source mine takes no mode or wing)
        fields = {"dir": self.dir} if only else {"dir": self.dir, "mode": "projects", "wing": "w"}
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

    async def test_a_preview_uses_a_throwaway_checkpoint_store_removed_after(self):
        """Review round 4: enforced, not only tested: the miner's store for a preview is a fresh private
        directory, present while it runs and gone afterwards; a plain mine gets none."""
        await self._mine(True)
        store, existed, mode = self.store_seen
        self.assertTrue(store and existed, "the preview had no throwaway store")
        self.assertEqual(mode, 0o700, "the throwaway store is private")
        self.assertFalse(os.path.exists(store), "the throwaway store was left behind")
        await self._mine(None)
        self.assertNotIn("MEMPALACE_MINE_CHECKPOINT_DIR", self.spawn_env[-1])

    async def _cancel_while_running(self, dry_run):
        """Start a mine whose child never finishes on its own, cancel the request once the child runs, and
        return the fake child (review round 5)."""
        started = asyncio.Event()
        child = _HangingProc()

        async def _spawn(cmd, extra_env=None, *a, **k):
            child.store = (extra_env or {}).get("MEMPALACE_MINE_CHECKPOINT_DIR")
            started.set()
            return child

        with patch.object(main, "_spawn_mine", side_effect=_spawn):
            task = asyncio.ensure_future(self._mine(dry_run))
            await asyncio.wait_for(started.wait(), 10)
            await asyncio.sleep(0)
            task.cancel()
            # bounded: a preview whose cleanup waits on a child it never killed must fail here, not hang the suite
            # (xreview r5 on #453)
            done, _ = await asyncio.wait({task}, timeout=10)
            if task not in done:
                child.finish()  # release the cleanup so the task ends before the test reports
                released, _ = await asyncio.wait({task}, timeout=10)
                if task not in released:
                    # still running after the release: cancel it again and say so, rather than leave it behind
                    # (xreview r6 on #453)
                    task.cancel()
                    self.fail("the cancelled request did not finish in 10 s, nor in 10 s more once its child was "
                              "released: its cleanup is stuck on something other than the child")
                self.fail("the cancelled request did not finish in 10 s: its child was waited for, never killed")
            with self.assertRaises(asyncio.CancelledError):
                task.result()
        return child

    async def test_a_cancelled_preview_kills_and_reaps_its_child_before_the_store_goes(self):
        child = await self._cancel_while_running(True)
        self.assertTrue(child.killed, "the preview's child outlived its request")
        self.assertTrue(child.reaped, "the child was killed but not waited for")
        self.assertTrue(child.store_at_reap, "the store went before the child was gone")
        self.assertFalse(os.path.exists(child.store), "the throwaway store was left behind")

    async def test_control_a_cancelled_plain_mine_keeps_its_old_handling(self):
        """The kill is the preview's alone: a plain mine's cancellation is handled as before (shutdown's set)."""
        child = await self._cancel_while_running(None)
        self.assertFalse(child.killed)
        child.finish()

    async def test_a_store_that_cannot_be_removed_is_said(self):
        stores = []
        real_rmtree = main.shutil.rmtree

        def _fail(path, *a, **k):
            stores.append(path)
            raise PermissionError("fake failure built for the test")

        with patch.object(main.shutil, "rmtree", side_effect=_fail):
            result = await self._mine(True)
        self.assertIs(result["scratch_store_removed"], False)
        self.assertEqual(len(stores), 1)
        real_rmtree(stores[0])
        result = await self._mine(True)
        self.assertNotIn("scratch_store_removed", result, "a removed store adds nothing to the answer")

    async def test_a_chroma_preview_never_drops_or_reopens_the_client(self):
        """Review round 4: the reopen after a mine creates the collection when missing; a preview skips it."""
        dropped, opened = [], []
        with patch.object(main._mp, "_config", types.SimpleNamespace(backend="chroma", palace_path=self.dir)), \
                patch.object(main, "_drop_chroma_client", side_effect=lambda *a, **k: dropped.append(1)), \
                patch.object(main._mp, "_get_collection", side_effect=lambda *a, **k: opened.append(a)):
            result = await self._mine(True)
        self.assertTrue(result.get("dry_run"))
        self.assertEqual((dropped, opened), ([], []))

    async def test_a_preview_keeps_the_disk_floor(self):
        """Review round 3: the floor is not waived on the no-write claim."""
        with patch.object(main, "_mine_disk_floor_problem", return_value="disk below floor"):
            result = await self._mine(True)
        self.assertTrue(result.get("skipped"))
        self.assertEqual(self.argv, [])

    async def test_a_source_mine_refuses_a_preview(self):
        from fastapi import HTTPException

        # CodeRabbit on 49af4c27: a body a source mine accepts (dir and source only), so the refusal is the
        # preview's own, not the source mine's field check
        with self.assertRaises(HTTPException) as cm:
            await self._mine(True, only=True, source="livekit-calls")
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(cm.exception.detail, "'dry_run' is for file mines only: drop 'source'")
        self.assertEqual(self.argv, [])

    async def test_control_the_same_source_body_without_the_flag_mines(self):
        result = await self._mine(None, only=True, source="livekit-calls")
        self.assertEqual(len(self.argv), 1, result)
        self.assertNotIn("--dry-run", self.argv[0])
        self.assertIn("livekit-calls", self.argv[0])

    async def test_control_plain_mine_has_no_flag(self):
        with patch.object(main, "_mine_disk_floor_problem", return_value=None):
            result = await self._mine(None)
        self.assertEqual(len(self.argv), 1)
        self.assertNotIn("--dry-run", self.argv[0])
        self.assertNotIn("dry_run", result)

    async def _refused_preview(self, module):
        """A preview with ``module`` as the miner's checkpoint module: the 409 it raises, after asserting that nothing
        ran and no throwaway store was made."""
        from fastapi import HTTPException

        stores = []
        real_mkdtemp = tempfile.mkdtemp

        def _spy(*a, **k):
            stores.append(k.get("prefix"))
            return real_mkdtemp(*a, **k)

        with _checkpoint_module(module), patch.object(main.tempfile, "mkdtemp", side_effect=_spy), \
                self.assertRaises(HTTPException) as cm:
            await self._mine(True)
        self.assertEqual(self.argv, [], "a refused preview still started the miner")
        self.assertNotIn("mine-preview-ckpt-", stores, "a refused preview still made a throwaway store")
        self.assertEqual(cm.exception.status_code, 409)
        return cm.exception

    async def test_a_preview_whose_miner_has_no_checkpoint_module_is_refused(self):
        """Flow b2dc41c2: the throwaway store is only an environment variable, read by the fork's
        mempalace.jsonl_checkpoint alone (no PyPI release has the module, docs/mine-preview-wheel-matrix.md). With
        no such module there is nothing to confine the preview's checkpoints, so it is refused, plainly."""
        exc = await self._refused_preview(None)
        self.assertIn("mempalace.jsonl_checkpoint", exc.detail)
        self.assertIn("nothing was run", exc.detail)

    async def test_a_checkpoint_module_without_the_store_function_is_refused(self):
        """The variable is read by ``checkpoint_dir()``: a module of that name without it confines nothing."""
        await self._refused_preview(_fake_checkpoint_module())

    async def test_control_with_the_checkpoint_module_the_preview_runs(self):
        with _checkpoint_module(_fake_checkpoint_module(checkpoint_dir=lambda: "")):
            result = await self._mine(True)
        self.assertEqual(self.argv[-1][-1], "--dry-run")
        self.assertIs(result["dry_run"], True)

    async def test_control_a_plain_mine_with_no_checkpoint_module_still_mines(self):
        """The refusal is the preview's alone: a real mine keeps no throwaway store and needs none."""
        with _checkpoint_module(None):
            result = await self._mine(None)
        self.assertEqual(len(self.argv), 1, result)
        self.assertNotIn("--dry-run", self.argv[0])

    async def test_control_rebuild_queues_a_plain_mine(self):
        main._repair_state.update({"in_progress": True, "mode": "rebuild"})
        result = await self._mine(None)
        self.enq.assert_called_once()
        self.assertTrue(result.get("queued"))



_MP_BIN = os.path.join(os.path.dirname(sys.executable), "mempalace")
# Review round 2: in CI the class may not skip itself away (the workflow installs the fork's CLI beside this
# python); a missing CLI there is a failure. Elsewhere (a laptop without the CLI) it skips, said.
_MP_REQUIRED = bool(os.environ.get("CI"))


def _shared_ancestor(path):
    """The nearest directory at or above ``path`` that the miner's checkpoint store may not sit below, or None.

    The miner keeps its store only below directories owned by root or this user that no one else can write to
    (group- or other-writable is allowed only with the sticky bit, as on /tmp); otherwise it saves nothing."""
    p = os.path.abspath(path)
    while True:
        st = os.stat(p)
        if st.st_uid not in (0, os.geteuid()) or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent


class TestSharedAncestor(unittest.TestCase):
    """The check that decides whether the old-checkpoint-store preview test can seed a store on this temp root."""

    # a fake tree, so the expected answers do not depend on the machine's own temp root (review round 1)
    _ME = os.geteuid()
    _OTHER = _ME + 4242
    _TREE = {
        "/": (0, 0o755),
        "/tmp": (0, 0o1777),            # root-owned, writable by all, sticky
        "/tmp/h": (_ME, 0o700),
        "/home": (0, 0o755),
        "/home/me": (_ME, 0o750),
        "/home/me/h": (_ME, 0o700),
        "/home/me/srv": (_ME, 0o775),   # this user's, but group-writable without the sticky bit
        "/home/me/srv/h": (_ME, 0o700),
        "/opt": (_OTHER, 0o755),        # another user's
        "/opt/h": (_ME, 0o700),
        "/pub": (0, 0o757),             # other-writable, not sticky
        "/pub/h": (_ME, 0o700),
    }

    def _fake(self, path):
        with patch("os.stat", lambda p: types.SimpleNamespace(st_uid=self._TREE[p][0],
                                                              st_mode=stat.S_IFDIR | self._TREE[p][1])):
            return _shared_ancestor(path)

    def test_a_private_chain_has_none(self):
        self.assertIsNone(self._fake("/home/me/h"))

    def test_a_root_owned_sticky_tmp_is_allowed(self):
        self.assertIsNone(self._fake("/tmp/h"))

    def test_the_nearest_unsafe_ancestor_is_named(self):
        self.assertEqual(self._fake("/home/me/srv/h"), "/home/me/srv")
        self.assertEqual(self._fake("/opt/h"), "/opt")
        self.assertEqual(self._fake("/pub/h"), "/pub")

    def test_a_group_writable_parent_is_named(self):
        with tempfile.TemporaryDirectory() as root:
            shared = os.path.join(root, "shared")
            inner = os.path.join(shared, "home")
            os.makedirs(inner)
            os.chmod(inner, 0o700)
            os.chmod(shared, 0o775)
            self.assertEqual(_shared_ancestor(inner), shared)


_AUDIT_DIR = os.path.join(_HERE, "_write_audit")
# the write-class syscalls the strace check watches (opens are judged by their flags)
_STRACE_CALLS = ("open,openat,openat2,creat,unlink,unlinkat,rename,renameat,renameat2,mkdir,mkdirat,rmdir,truncate,"
                 "ftruncate,chmod,fchmod,fchmodat,fchmodat2,chown,lchown,fchown,fchownat,symlink,symlinkat,link,linkat,"
                 "mknod,mknodat,utimensat,utimes,futimesat,setxattr,lsetxattr,fsetxattr,removexattr,lremovexattr,"
                 "fremovexattr,fallocate,copy_file_range")


# strace as the probe finds it on this process's PATH, run by that absolute path: the previews run with
# PATH=/usr/bin:/bin, where an strace in /usr/local/bin or a user directory is not found (CodeRabbit on #453)
def _find_tool(name, path=None):
    """``name`` as ``shutil.which`` finds it on ``path`` (default this process's PATH), made absolute, or None.
    which keeps a relative or empty PATH entry (tools/strace, a bare "true"), which no longer resolves once
    _run moves cwd or the child's PATH holds nothing."""
    found = shutil.which(name, path=path)
    return os.path.abspath(found) if found else None


def _find_strace(path=None):
    """strace as ``_find_tool`` finds it, or None."""
    return _find_tool("strace", path)


_STRACE = _find_strace()


def _true_cmd():
    """``true`` as the command a traced run starts, for a child whose PATH holds nothing."""
    return [_find_tool("true")]


def _strace_cmd(log_path, cmd):
    """``cmd`` under ``strace -f`` writing the write-class calls to ``log_path``, strace named by absolute path."""
    return [_STRACE, "-f", "-qq", "-o", log_path, "-e", f"trace={_STRACE_CALLS}"] + list(cmd)


def _strace_usable():
    if not _STRACE:
        return False
    try:
        # the whole invocation the tests use, filter included: an older strace rejects a syscall name it does not
        # know (xreview r2 on #453), and then the tests must take the audit-only path, not fail
        return subprocess.run(_strace_cmd(os.devnull, ["true"]), capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


_HAVE_STRACE = _strace_usable()
_WRITE_OPEN = re.compile(r"O_WRONLY|O_RDWR|O_CREAT|O_TRUNC|O_APPEND")


def _audit_events(log_path):
    """The write-class events the sitecustomize hook logged: [(event, detail)]."""
    if not os.path.exists(log_path):
        return []  # callers that need proof the hook ran use _require_hook_ran
    with open(log_path, encoding="utf-8", errors="replace") as fh:
        return [(parts[0], " ".join(parts[1:])) for parts in (ln.rstrip("\n").split("\t") for ln in fh) if parts[0]]


def _strace_events(log_path):
    """The write-class calls an ``strace -f`` log shows: [(call, detail line)], opens only when for write."""
    out = []
    with open(log_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = re.match(r"^(?:\d+\s+)?(\w+)\(", line)
            if not m:
                continue
            call = m.group(1)
            if call in ("open", "openat", "openat2") and not _WRITE_OPEN.search(line):
                continue
            out.append((call, line.strip()))
    return out


_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _strace_exempt(call, detail, audit_log):
    """True only for the instrument's own opens: an open-family call whose path argument is exactly the audit log,
    exactly its failure flag (``<log>.failed``) or exactly /dev/null. A substring test would also hide a write to a
    path that merely contains one of them (xreview r2)."""
    if call not in ("open", "openat", "openat2"):
        return False
    quoted = _QUOTED.findall(detail)
    return bool(quoted) and quoted[0] in (audit_log, audit_log + ".failed", os.devnull)


def _read_until(proc, marker, seconds, seen):
    """Read ``proc.stdout`` lines into ``seen`` until one holds ``marker``, with a deadline: a child that stalls before
    printing it is not waited for forever (xreview r3 on #453). True if the marker line arrived."""
    box = {}

    def _reader():
        for line in proc.stdout:
            seen.append(line)
            if marker in line:
                box["hit"] = True
                return

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(seconds)
    return bool(box.get("hit"))


def _drain(proc, seconds):
    """The rest of ``proc.stdout`` after a kill, bounded; None when it did not reach EOF in time, so a held pipe is
    never read as an empty rest (xreview r4 on #453)."""
    box = {}
    t = threading.Thread(target=lambda: box.update(rest=proc.stdout.read()), daemon=True)
    t.start()
    t.join(seconds)
    return box.get("rest")


# The convos preview's own header (mempalace convo_miner): printed before any file. "DRY RUN" alone also matches a
# file's "[DRY RUN] name" line, so a barrier on it could stop after a finished transcript (xreview r4 on #453).
_PREVIEW_HEADER = "DRY RUN -- nothing will be filed"


@unittest.skipUnless(os.access(_MP_BIN, os.X_OK) or _MP_REQUIRED, "needs the mempalace CLI beside this python")
class TestRealDryRunMineWritesNothing(unittest.TestCase):
    """The command /mine builds for a preview, run for real (review round 1: a flag is not a proof).

    A temporary HOME holds the palace and every config, cache and state path the CLI could default to; the project
    and transcripts are fake files built here. Every file under both trees must be byte-for-byte unchanged, and no
    file may appear, for each file mode the daemon mines.
    """

    def _tree(self, root):
        out = {}
        for dirpath, dirs, files in os.walk(root):
            for name in dirs + files:
                fp = os.path.join(dirpath, name)
                st = os.lstat(fp)
                data = b""
                if stat.S_ISREG(st.st_mode):
                    try:
                        with open(fp, "rb") as f:
                            data = f.read()
                    except PermissionError:  # a fixture made unreadable on purpose: its stat still counts
                        data = b"<unreadable>"
                out[os.path.relpath(fp, root)] = (st.st_mode, st.st_size, st.st_mtime_ns, hash(data))
        return out

    def setUp(self):
        self.assertTrue(os.access(_MP_BIN, os.X_OK), f"CI must have the mempalace CLI at {_MP_BIN}")

    def _instrument(self, env, logs):
        """Pin the run's environment for the write trace (Flow 2890e52f): no bytecode written beside the code, and
        the audit hook (tests/_write_audit/sitecustomize.py) loaded and logging outside HOME and the work tree."""
        env.update(PYTHONPATH=_AUDIT_DIR, PYTHONDONTWRITEBYTECODE="1",
                   MINE_WRITE_AUDIT_LOG=os.path.join(logs, "audit.log"))
        return os.path.join(logs, "audit.log")

    def _assert_no_writes(self, mode, audit_log, strace_log=None):
        """The before/after snapshots see the final state only: a file made and removed, or a write outside HOME
        and the work tree, leaves no trace in them. The trace sees each write as it happens: no Python-level write
        event, and (where strace works) no write-class syscall of any process of the preview."""
        events = _audit_events(audit_log)
        # a log with no "installed" line means the hook never ran in the miner (an isolated interpreter, -S, a
        # different startup): an empty log would then prove nothing (xreview r1 on #453)
        self.assertTrue([e for e in events if e[0] == "installed"], f"{mode}: the audit hook never ran in the miner")
        # the hook marks <log>.failed when a log line was not written whole: the log is then incomplete, and an
        # absence of write events in it proves nothing (CodeRabbit on #453)
        failed = audit_log + ".failed"
        self.assertFalse(os.path.exists(failed) and os.path.getsize(failed) > 0,
                         f"{mode}: the audit log lost lines (a write to it failed or was short), so it is incomplete")
        writes = [e for e in events if e[0] not in ("spawn", "installed")]
        self.assertEqual(writes, [], f"{mode}: the preview wrote (python audit): {writes[:5]}")
        if strace_log is None:
            sys.stderr.write(f"[{mode}: strace unusable here, so this preview was watched by the audit hook only]\n")
        if strace_log is not None:
            # not the instrument's own log, and not /dev/null (a child's discarded output)
            calls = [c for c in _strace_events(strace_log) if not _strace_exempt(c[0], c[1], audit_log)]
            self.assertEqual(calls, [], f"{mode}: the preview made a write-class syscall: {calls[:5]}")

    def _run(self, mode, make, mined, *, no_tunnels=True, seed=None, src_name="src", expect_ok=True):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as work, \
                tempfile.TemporaryDirectory() as logs:
            src = os.path.join(work, src_name)
            if make is not None:
                os.makedirs(src)
                make(src)
            env = {
                "HOME": home,
                "PATH": "/usr/bin:/bin",
                "MEMPALACE_BACKEND": "chroma",
                # where the miner's checkpoint store lives, set rather than defaulted, so a seed and the preview
                # agree on it (and it is inside HOME, which is snapshotted)
                "MEMPALACE_MINE_CHECKPOINT_DIR": os.path.join(home, ".mempalace", "mine_checkpoints"),
            }
            if seed is not None:
                seed(src, home, env)  # the seed is a real, saving read: not part of the traced preview
            audit_log = self._instrument(env, logs)
            before = (self._tree(home), self._tree(work))
            # the command /mine builds for a preview, from the route's own builder (review round 3)
            cmd = main._mine_command(
                _MP_BIN, src, source=None, mode=mode, wing="w", extract=None, limit=None,
                no_tunnels=no_tunnels, dry_run=True,
            )
            self.assertEqual(cmd[-1], "--dry-run")
            strace_log = os.path.join(logs, "strace.log") if _HAVE_STRACE else None
            traced = _strace_cmd(strace_log, cmd) if strace_log else cmd
            r = subprocess.run(traced, capture_output=True, text=True, env=env, timeout=600, cwd=work)
            after = (self._tree(home), self._tree(work))
            self._assert_no_writes(mode, audit_log, strace_log)
            if not expect_ok:
                # the witness that the miner reached the missing-directory handling (xreview r3 on #453): it
                # named the nonexistent source on stderr and finished a dry run that processed no file. An import
                # error, a rejected argument or a startup crash shows neither.
                self.assertIn(src, r.stderr, f"{mode}: the miner never mentioned the missing source: {r.stderr[-300:]}")
                self.assertIn("DRY RUN", r.stdout, f"{mode}: no dry-run banner: {r.stdout[-300:]}")
                self.assertIn("Files processed: 0", r.stdout, f"{mode}: it did not finish a dry run of nothing")
                self.assertEqual(after, before, f"{mode}: a preview of a missing directory changed a file")
                return
            after = (self._tree(home), self._tree(work))
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            # the miner really took the fixture: an exit 0 that mined nothing would prove nothing (review round 2)
            self.assertIn(f"[DRY RUN] {mined}", r.stdout, f"{mode}: the miner did not report the fixture")
            self.assertEqual(after[1], before[1], f"{mode}: the project tree changed")
            self.assertEqual(after[0], before[0], f"{mode}: HOME changed: {sorted(set(after[0]) ^ set(before[0]))[:5]}")
            return r.stdout

    def test_projects(self):
        def make(src):
            with open(os.path.join(src, "notes.md"), "w", encoding="utf-8") as f:
                f.write("# notes built for the test\n\n" + "a line of text\n" * 40)

        self._run("projects", make, "notes.md")

    def _convo(self, src):
        rows = []
        for i in range(4):
            rows.append({"type": "user", "timestamp": f"2026-12-21T10:0{i}:00Z",
                         "message": {"role": "user", "content": f"question {i} built for the test"}})
            rows.append({"type": "assistant", "timestamp": f"2026-12-21T10:0{i}:30Z",
                         "message": {"role": "assistant", "content": [{"type": "text", "text": f"answer {i} " * 30}]}})
        with open(os.path.join(src, "session.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")

    def test_convos(self):
        self._run("convos", self._convo, "session.jsonl")

    def test_session(self):
        self._run("session", self._convo, "session.jsonl")

    def test_with_tunnels_on(self):
        """Review round 3: /mine omits --no-tunnels when tunnels are on for the target."""
        for mode, make, mined in (
            ("projects", self._notes, "notes.md"),
            ("convos", self._convo, "session.jsonl"),
            ("session", self._convo, "session.jsonl"),
        ):
            with self.subTest(mode=mode):
                self._run(mode, make, mined, no_tunnels=False)

    def _notes(self, src):
        with open(os.path.join(src, "notes.md"), "w", encoding="utf-8") as f:
            f.write("# notes built for the test\n\n" + "a line of text\n" * 40)

    def _big_convo(self, src):
        """A transcript past the checkpoint store's size threshold (4 MiB), so a real read saves a checkpoint."""
        rows = []
        i = 0
        size = 0
        while size < 4_400_000:
            u = {"type": "user", "timestamp": f"2026-12-21T10:{i % 60:02d}:00Z",
                 "message": {"role": "user", "content": f"question {i} built for the test"}}
            a = {"type": "assistant", "timestamp": f"2026-12-21T10:{i % 60:02d}:30Z",
                 "message": {"role": "assistant", "content": [{"type": "text", "text": f"answer {i} " * 200}]}}
            for row in (u, a):
                line = json.dumps(row)
                rows.append(line)
                size += len(line) + 1
            i += 1
        with open(os.path.join(src, "session.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(rows) + "\n")

    def _seed_old_checkpoint(self, src, home, env):
        """A real (saving) read creates the checkpoint store under HOME; its files are then aged past the
        prune age, so a preview that pruned would delete them (review round 3: existing state).

        The miner refuses a store with an ancestor another user could rename it out of, and then saves nothing,
        so on such a temp root there is no existing state to keep: the test is skipped and names the directory."""
        shared = _shared_ancestor(home)
        if shared is not None:
            self.skipTest(f"the miner refuses a checkpoint store below {shared} (group- or other-writable, not sticky)")
        code = (
            "import sys; from mempalace import jsonl_checkpoint as jc; "
            "sys.exit(0 if jc.read_claude_code_jsonl(sys.argv[1]) is not None else 3)"
        )
        r = subprocess.run([sys.executable, "-c", code, os.path.join(src, "session.jsonl")],
                           capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        store = env["MEMPALACE_MINE_CHECKPOINT_DIR"]
        self.assertTrue(os.path.isdir(store), f"the read made no checkpoint store: {r.stderr[-400:]}")
        names = os.listdir(store)
        self.assertTrue(any(n.endswith(".ckpt") for n in names), f"no checkpoint was saved: {sorted(names)}")
        for n in names:
            os.utime(os.path.join(store, n), (1_000_000_000, 1_000_000_000), follow_symlinks=False)

    def test_convos_with_an_old_checkpoint_store(self):
        self._run("convos", self._big_convo, "session.jsonl", seed=self._seed_old_checkpoint)

    @unittest.skipIf(os.geteuid() == 0, "root reads a 000 file")
    def test_a_convos_preview_with_an_unreadable_transcript_changes_nothing(self):
        """Review round 4: one transcript the miner can read and one it cannot (mode 000). The miner leaves the
        unreadable one out at its listing (round 5: asserted, not assumed: it counts one file of the two and
        reports only the readable one); nothing under HOME or the work tree changes."""

        def make(src):
            self._convo(src)
            bad = os.path.join(src, "locked.jsonl")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("{}\n")
            os.chmod(bad, 0)

        out = self._run("convos", make, "session.jsonl")
        self.assertRegex(out, r"Files:\s+1\b", "the miner did not leave the unreadable transcript out")
        self.assertNotIn("locked.jsonl", out)

    def test_a_preview_killed_mid_run_changes_nothing(self):
        """Review round 4: a preview's process is killed mid-run (as shutdown or a cancelled request does);
        nothing under HOME or the work tree changes. Round 5: the kill lands after the miner has listed the
        transcript and printed its preview header (an unbuffered stdout barrier: it proves the run was past listing
        and before completion, not that the transcript read had begun), it is the kill that ends the process, and the
        transcript's own line was never printed. The header wait is bounded (120 s)."""
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as work, \
                tempfile.TemporaryDirectory() as logs:
            src = os.path.join(work, "src")
            os.makedirs(src)
            self._big_convo(src)
            env = {
                "HOME": home,
                "PATH": "/usr/bin:/bin",
                "MEMPALACE_BACKEND": "chroma",
                "MEMPALACE_MINE_CHECKPOINT_DIR": os.path.join(home, ".mempalace", "mine_checkpoints"),
                "PYTHONUNBUFFERED": "1",
            }
            audit_log = self._instrument(env, logs)
            before = (self._tree(home), self._tree(work))
            cmd = main._mine_command(
                _MP_BIN, src, source=None, mode="convos", wing="w", extract=None, limit=None,
                no_tunnels=True, dry_run=True,
            )
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, cwd=work,
                                    text=True)
            seen = []
            try:
                got = _read_until(proc, _PREVIEW_HEADER, 120, seen)  # the barrier: after the listing and header
                proc.kill()
                rest = _drain(proc, 60) if got else None
                proc.wait(timeout=60)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=60)
            self.assertTrue(seen and _PREVIEW_HEADER in seen[-1], f"the miner never printed its preview header: {seen[-3:]}")
            self.assertTrue(got)
            self.assertEqual(proc.returncode, -signal.SIGKILL, "the miner had already ended: the kill proved nothing")
            self.assertIsNotNone(rest, "the output after the kill never reached EOF: its absence proves nothing")
            self.assertNotIn("[DRY RUN] session.jsonl", "".join(seen) + rest, "the transcript was finished before the kill")
            self.assertEqual((self._tree(home), self._tree(work)), before, "a killed preview changed a file")
            self._assert_no_writes("convos (killed)", audit_log)

    def test_a_preview_of_a_missing_directory_changes_nothing(self):
        """A preview of a directory that is not there: nothing under HOME or the work tree changes."""
        self._run("projects", None, None, src_name="not-there", expect_ok=False)


@unittest.skipUnless(os.access(_MP_BIN, os.X_OK) or _MP_REQUIRED, "needs the mempalace CLI beside this python")
class TestMinerHonoursTheCheckpointDirVariable(unittest.TestCase):
    """The preview's store confinement is an environment variable, and an environment variable is not filesystem
    confinement (palace-daemon#418 WARN, Flow b2dc41c2): it holds only for a miner that reads it. This pins the
    contract against the installed miner, in a child with a throwaway HOME and the variable set: the miner's store
    path is the variable's, never one under HOME. docs/MINE-PREVIEW-AUDIT.md has the release matrix: no PyPI
    release from the requirements.txt floor up reads the variable, so a daemon on one has no confinement here."""

    def test_the_store_path_is_the_variable_not_a_default_under_home(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as store:
            code = "from mempalace import jsonl_checkpoint as jc; print(jc.checkpoint_dir())"
            env = {"HOME": home, "PATH": "/usr/bin:/bin", "MEMPALACE_MINE_CHECKPOINT_DIR": store}
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            self.assertEqual(r.stdout.strip(), store)
            env.pop("MEMPALACE_MINE_CHECKPOINT_DIR")  # control: unset, it is the default under HOME
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.stdout.strip(), os.path.join(home, ".mempalace", "mine_checkpoints"))


_WRITE_THEN_REMOVE = (
    "import os, sys\n"
    "inside, outside = sys.argv[1], sys.argv[2]\n"
    "for p in (inside, outside):\n"
    "    with open(p, 'w') as f:\n"
    "        f.write('x')\n"
    "    os.remove(p)\n"
    "fd = os.open(os.path.dirname(inside), os.O_RDONLY)\n"  # a read-only open, then a metadata write through it
    "os.fchmod(fd, 0o700)\n"
    "os.close(fd)\n"
)


class TestWriteTraceSeesWhatSnapshotsMiss(unittest.TestCase):
    """The positive control for the write trace (Flow 2890e52f; a zero from an instrument that cannot see is not
    evidence): a process that writes a file and removes it, inside HOME and outside HOME and the work tree, leaves
    the before/after snapshots identical, and the trace records both writes and both removals."""

    def _run_control(self, traced):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as outside, \
                tempfile.TemporaryDirectory() as logs:
            env = {"HOME": home, "PATH": "/usr/bin:/bin"}
            audit_log = TestRealDryRunMineWritesNothing._instrument(None, env, logs)
            snap = TestRealDryRunMineWritesNothing._tree
            before = (snap(None, home), snap(None, outside))
            inside_file, outside_file = os.path.join(home, "made.txt"), os.path.join(outside, "made.txt")
            cmd = [sys.executable, "-c", _WRITE_THEN_REMOVE, inside_file, outside_file]
            strace_log = None
            if traced:
                strace_log = os.path.join(logs, "strace.log")
                cmd = _strace_cmd(strace_log, cmd)
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            self.assertEqual((snap(None, home), snap(None, outside)), before, "the control left a file behind")
            return (inside_file, outside_file, _audit_events(audit_log),
                    _strace_events(strace_log) if strace_log else None)

    def test_a_child_that_never_prints_the_marker_does_not_hang_the_reader(self):
        """xreview r3 on #453: the bounded reader gives up on a silent child, and the caller then kills it."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.PIPE,
                                text=True)
        try:
            t0 = time.monotonic()
            self.assertFalse(_read_until(proc, _PREVIEW_HEADER, 1, []))
            self.assertLess(time.monotonic() - t0, 10)
        finally:
            proc.kill()
            proc.wait(timeout=30)

    def test_a_drain_that_never_reaches_eof_is_no_evidence(self):
        """xreview r4 on #453: a pipe still held open gives None, never an empty rest an absence check would pass on."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.PIPE,
                                text=True)
        try:
            self.assertIsNone(_drain(proc, 1))
        finally:
            proc.kill()
            proc.wait(timeout=30)

    def test_the_barrier_is_the_preview_header_not_a_file_line(self):
        """xreview r4 on #453: a finished file's own preview line must not pass for the header."""
        self.assertNotIn(_PREVIEW_HEADER, "    [DRY RUN] session.jsonl -> room:general (3 drawers)")
        self.assertNotIn(_PREVIEW_HEADER, "    [DRY RUN] session.jsonl -> 3 memories (decision)")
        self.assertIn(_PREVIEW_HEADER, "  DRY RUN -- nothing will be filed\n")

    def test_only_the_exact_instrument_paths_are_exempt_from_the_strace_check(self):
        """xreview r2 on #453: a write to a path that merely contains the audit-log path or /dev/null is a write."""
        log = "/work/logs/audit.log"
        ok = 'openat(AT_FDCWD, "%s", O_WRONLY|O_CREAT|O_APPEND, 0666) = 3'
        self.assertTrue(_strace_exempt("openat", ok % log, log))
        self.assertTrue(_strace_exempt("openat", ok % "/dev/null", log))
        for path in ("/tmp/work/dev/null-canary", "/dev/null/../etc/x", "/x" + log, log + ".bak", "/dev/nullx"):
            self.assertFalse(_strace_exempt("openat", ok % path, log), path)
        # only opens are exempt: an unlink of the very same path is not
        self.assertFalse(_strace_exempt("unlinkat", 'unlinkat(AT_FDCWD, "/dev/null", 0) = 0', log))
        # a path that is not first (a rename onto the log) is not an open of it
        self.assertFalse(_strace_exempt("rename", 'rename("/a", "%s") = 0' % log, log))

    @unittest.skipUnless(_HAVE_STRACE, "strace is not usable here")
    def test_a_native_write_to_a_lookalike_path_is_seen(self):
        """The control with a non-Python child: touch a file whose name contains /dev/null, and see it in the trace."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "dev"))
            target = os.path.join(d, "dev", "null-canary")
            strace_log = os.path.join(d, "strace.log")
            r = subprocess.run(_strace_cmd(strace_log, ["touch", target]), capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            seen = [c for c in _strace_events(strace_log) if not _strace_exempt(c[0], c[1], os.path.join(d, "audit.log"))]
            self.assertTrue(any(target in detail for _, detail in seen), f"the lookalike write was hidden: {seen[:3]}")

    def test_a_run_whose_hook_never_loaded_is_not_a_pass(self):
        """xreview r1 on #453: a missing or marker-less log is no evidence of no writes. An isolated interpreter
        (-I ignores PYTHONPATH) never loads the hook; the same assertion the real previews use must refuse it."""
        with tempfile.TemporaryDirectory() as logs:
            env = {"HOME": logs, "PATH": "/usr/bin:/bin"}
            audit_log = TestRealDryRunMineWritesNothing._instrument(None, env, logs)
            r = subprocess.run([sys.executable, "-I", "-c", "pass"], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            with self.assertRaises(AssertionError) as cm:
                TestRealDryRunMineWritesNothing._assert_no_writes(self, "isolated", audit_log)
            self.assertIn("never ran", str(cm.exception))

    def test_a_run_whose_audit_log_write_failed_is_not_a_pass(self):
        """CodeRabbit on #453 (5054802207): a log that stops taking lines after "installed" drops the write events
        that follow it, and an installed-only log then reads as no writes. Fill the log's size allowance
        (RLIMIT_FSIZE, SIGXFSZ ignored so the write fails with EFBIG instead of killing the child), make a write the
        hook must log, and the same assertion the real previews use must refuse the run."""
        with tempfile.TemporaryDirectory() as logs:
            env = {"HOME": logs, "PATH": "/usr/bin:/bin"}
            audit_log = TestRealDryRunMineWritesNothing._instrument(None, env, logs)
            target = os.path.join(logs, "unlogged-write")
            code = (
                "import os, resource, signal, sys\n"
                "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
                "size = os.path.getsize(sys.argv[1])\n"
                "resource.setrlimit(resource.RLIMIT_FSIZE, (size, resource.getrlimit(resource.RLIMIT_FSIZE)[1]))\n"
                "open(sys.argv[2], 'w').close()\n"
            )
            r = subprocess.run([sys.executable, "-c", code, audit_log, target], capture_output=True, text=True,
                               env=env, timeout=60, check=False)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            self.assertTrue(os.path.exists(target), "the control write did not happen")
            with open(audit_log, encoding="utf-8") as fh:
                logged = fh.read()
            self.assertNotIn("open-write", logged, "precondition: the log took the write event, so nothing failed")
            with self.assertRaises(AssertionError) as cm:
                TestRealDryRunMineWritesNothing._assert_no_writes(self, "log-full", audit_log)
            self.assertIn("audit log", str(cm.exception))

    @unittest.skipUnless(_HAVE_STRACE, "strace is not usable here")
    def test_strace_runs_from_the_path_the_probe_found(self):
        """CodeRabbit on #453 (5054802212): the probe finds strace on the inherited PATH and the previews run with
        PATH=/usr/bin:/bin, so an strace found elsewhere (/usr/local/bin) passed the probe and then could not start.
        Every invocation names the probe's absolute path."""
        cmd = _strace_cmd(os.devnull, _true_cmd())
        self.assertTrue(os.path.isabs(cmd[0]), cmd[0])
        self.assertEqual(cmd[0], os.path.abspath(shutil.which("strace")))
        # a PATH that holds no strace still starts it: the invocation does not depend on the child's PATH
        r = subprocess.run(cmd, capture_output=True, env={"PATH": "/nonexistent"}, timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stderr[-300:])

    def test_a_relative_path_entry_still_gives_an_absolute_strace(self):
        """CodeRabbit on #456 (5056551893): with a relative PATH entry (tools:/usr/bin) shutil.which returns
        tools/strace, which the previews cannot start once _run moves cwd to the work dir."""
        with tempfile.TemporaryDirectory() as tmp:
            tool = os.path.join(tmp, "tools", "strace")
            os.mkdir(os.path.dirname(tool))
            with open(tool, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(tool, 0o755)
            here = os.getcwd()
            os.chdir(tmp)
            try:
                found = _find_strace("tools" + os.pathsep + "/nonexistent")
            finally:
                os.chdir(here)
            self.assertEqual(found, tool)
            self.assertIsNone(_find_strace("/nonexistent"), "no strace on the path stays None")

    def test_the_traced_command_is_named_by_absolute_path(self):
        """CodeRabbit on #456 (5057213367): with an empty PATH entry (:/usr/bin:/bin) and an executable true in
        the working directory, shutil.which("true") is the bare name, which the strace child (PATH=/nonexistent)
        cannot find."""
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "true"), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(tmp, "true"), 0o755)
            here = os.getcwd()
            os.chdir(tmp)
            try:
                with patch.dict(os.environ, {"PATH": os.pathsep + "/usr/bin" + os.pathsep + "/bin"}):
                    cmd = _true_cmd()
            finally:
                os.chdir(here)
            self.assertTrue(os.path.isabs(cmd[0]), cmd[0])

    def test_the_python_audit_sees_a_write_then_remove_the_snapshots_miss(self):
        inside, outside, events, _ = self._run_control(traced=False)
        for path in (inside, outside):
            self.assertIn(("open-write", f"{path} w {os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC:#o}"),
                          [(e, d) for e, d in events if d.startswith(path)])
            self.assertIn(("os.remove", path), events)
        self.assertTrue(any(e == "os.chmod" for e, _ in events), "the audit hook did not see the fchmod")

    @unittest.skipUnless(_HAVE_STRACE, "strace is not usable here")
    def test_strace_sees_a_write_then_remove_the_snapshots_miss(self):
        inside, outside, _, calls = self._run_control(traced=True)
        for path in (inside, outside):
            self.assertTrue(any(c in ("open", "openat") and path in d for c, d in calls), f"no write open of {path}")
            self.assertTrue(any(c in ("unlink", "unlinkat") and path in d for c, d in calls), f"no unlink of {path}")
        # a metadata write through a descriptor opened read-only: no write open to give it away
        self.assertTrue(any(c == "fchmod" for c, _ in calls), "no fchmod: the descriptor-based calls are not traced")


if __name__ == "__main__":
    unittest.main()
