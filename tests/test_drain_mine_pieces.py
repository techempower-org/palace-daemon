"""A transcript over PALACE_MINE_CHUNK_BYTES is mined in pieces.

The drain passes ``--max-new-bytes`` to the convos miner for such a source; a mine
that ends with the phase file's ``partial_files`` above 0 filed only a prefix. Its
entry goes back on the queue (never dropped, never quarantined) and no witness is
saved, so the source is not taken as mined until a piece reaches the end.
Fixtures are fake files and a fake miner built at run time.
"""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main


class TestChunkBytes(unittest.TestCase):
    def test_default_is_50_mb_and_zero_turns_it_off(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._mine_chunk_bytes(), 50 * 1024 * 1024)
        with patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": "0"}):
            self.assertEqual(main._mine_chunk_bytes(), 0)

    def test_bad_values_fall_back_to_the_default(self):
        for raw in ("-1", "lots", "", "1.5", "inf", "nan"):
            with self.subTest(raw=raw), patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": raw}):
                self.assertEqual(main._mine_chunk_bytes(), 50 * 1024 * 1024)


class TestPieces(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self.src = os.path.join(self.tmp.name, "session.jsonl")
        with open(self.src, "wb") as f:
            f.write(b'{"type":"user"}\n' * 200)  # 3200 bytes
        self.size = os.path.getsize(self.src)
        self.partial = []  # partial_files each fake mine reports, in order
        self.cmds = []
        self._patches = [
            patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": "1000"}),
            patch.object(main, "_pending_mines_path", return_value=self.queue),
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_mineable_path_problem", return_value=None),
            patch.object(main, "_miner_takes_max_new_bytes", return_value=True),
            patch.object(main, "_LOCK_REQUEUE_DELAY_S", 0),
        ]
        for p in self._patches:
            p.start()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    async def _spawn(self, *args, **kwargs):
        self.cmds.append(list(args))
        phase = (kwargs.get("env") or {}).get(main._MINE_PHASE_ENV)
        rec = {"phase": "done", "since": time.time(), "drawers_filed": 3}
        if self.partial:
            rec["partial_files"] = self.partial.pop(0)
        if phase:
            with open(phase, "w") as f:
                json.dump(rec, f)
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b"", b""))
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        proc.pid = 4242
        return proc

    def _queued(self):
        if not os.path.exists(self.queue):
            return []
        with open(self.queue) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def _witness(self):
        return main._load_mined_state().get(main._mined_state_key(self.src, "convos"))

    async def _drain(self, enqueue=True, mode="convos"):
        if enqueue:
            await main._enqueue_pending_mine({"dir": self.src, "wing": "w", "mode": mode})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn):
            await main._drain_pending_mines()

    def _bound(self, cmd):
        if "--max-new-bytes" not in cmd:
            return None
        return cmd[cmd.index("--max-new-bytes") + 1]

    async def test_a_large_convos_source_is_mined_with_the_bound(self):
        self.partial = [0]
        await self._drain()
        self.assertEqual(self._bound(self.cmds[0]), "1000")

    async def test_a_source_under_the_chunk_size_gets_no_bound(self):
        self.partial = [0]
        with patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": str(self.size)}):
            await self._drain()
        self.assertIsNone(self._bound(self.cmds[0]))

    async def test_session_mode_gets_no_bound(self):
        await self._drain(mode="session")
        self.assertIsNone(self._bound(self.cmds[0]))

    async def test_zero_chunk_bytes_gets_no_bound(self):
        with patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": "0"}):
            await self._drain()
        self.assertIsNone(self._bound(self.cmds[0]))

    async def test_a_miner_without_the_flag_gets_no_bound(self):
        # an older mempalace exits 2 on an unknown flag: every large mine would fail
        with patch.object(main, "_miner_takes_max_new_bytes", return_value=False):
            await self._drain()
        self.assertIsNone(self._bound(self.cmds[0]))

    async def test_a_partial_mine_is_requeued_and_leaves_no_witness(self):
        self.partial = [1]
        await self._drain()
        queued = self._queued()
        self.assertEqual([q["payload"]["dir"] for q in queued], [self.src])
        self.assertEqual(queued[0]["pieces"], 1)
        self.assertIsNone(self._witness(), "a partial mine was recorded as mined")

    async def test_pieces_continue_until_whole_then_the_witness_is_saved(self):
        self.partial = [1, 1, 0]
        await self._drain()
        for _ in range(2):
            await self._drain(enqueue=False)
        self.assertEqual(len(self.cmds), 3)
        self.assertEqual(self._queued(), [])
        self.assertIsNotNone(self._witness())

    async def test_a_continuing_piece_is_not_deferred_as_recently_mined(self):
        self.partial = [1, 0]
        await self._drain()  # piece 1
        # an earlier whole mine of the file, inside the re-mine interval: a new
        # Stop's entry would wait; a piece already under way does not
        w = main._source_witness(self.src)
        with open(main._mined_state_path(), "w") as f:
            json.dump(
                {main._mined_state_key(self.src, "convos"): {
                    "mtime": w["mtime"], "size": w["size"] - 1, "mined_at": time.time() - 60}},
                f,
            )
        with patch.dict(os.environ, {"PALACE_MINE_MIN_INTERVAL_S": "1800"}):
            await self._drain(enqueue=False)
        self.assertEqual(len(self.cmds), 2, "the continuing piece was deferred")
        self.assertEqual(self._queued(), [])

    async def test_pieces_stop_requeueing_at_the_cap(self):
        self.partial = [1] * 5
        with patch.object(main, "_PARTIAL_REQUEUE_MAX", 3):
            await self._drain()
            for _ in range(4):
                await self._drain(enqueue=False)
        self.assertEqual(len(self.cmds), 4)  # the first mine and 3 requeued pieces
        self.assertEqual(self._queued(), [])
        self.assertIsNone(self._witness())

    async def test_a_phase_file_without_partial_files_is_whole(self):
        # an older miner reports no partial_files: the mine is whole, as before
        await self._drain()
        self.assertEqual(self._queued(), [])
        self.assertIsNotNone(self._witness())


if __name__ == "__main__":
    unittest.main()
