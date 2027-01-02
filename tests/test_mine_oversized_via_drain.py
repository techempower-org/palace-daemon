"""`POST /mine` of an oversized convos transcript goes to the drain, which mines it in pieces (Flow 2ccb1c5e).

#430 bounded the drain: a convos source over PALACE_MINE_CHUNK_BYTES is mined with `--max-new-bytes` and
requeued for the rest. A blocking /mine built its own argv (`_mine_command`) and never added the flag, so a
direct mine of an 838 MB transcript ran whole: 31 min and 680 MB RSS on the palace host on 2026-12-23 (the
fleet-share sweep posts blocking mines). Claims:
  - a blocking, real (not preview) convos mine of one file over the chunk is queued and answered 202
    `queued`/`oversized`, with no subprocess; the drain is kicked;
  - under the chunk, a directory, a preview, a session mine, or a miner without the bounded read (the drain
    would run it whole too, and a preview writes nothing) still runs blocking as before.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402


def _fake_spawn():
    async def _spawn(*args, **kwargs):
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b"mined 3 drawers", b""))
        proc.returncode = 0
        return proc

    return _spawn


class TestMineOversizedViaDrain(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.big = os.path.join(self.dir, "big.jsonl")
        self.small = os.path.join(self.dir, "small.jsonl")
        with open(self.big, "w", encoding="utf-8") as fh:
            fh.write('{"type":"user"}\n' * 200)  # 3200 bytes
        with open(self.small, "w", encoding="utf-8") as fh:
            fh.write('{"type":"user"}\n')
        self._patches = [
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_check_auth", side_effect=lambda *_a, **_k: None),
            patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": "1000"}),
            patch.object(main, "_mine_disk_floor_problem", return_value=None),
        ]
        for p in self._patches:
            p.start()
        self._orig_repair = dict(main._repair_state)
        main._repair_state["in_progress"] = False
        self.queued = []

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        main._repair_state.clear()
        main._repair_state.update(self._orig_repair)
        self.tmp.cleanup()

    async def _post(self, *, bounded=True, dry_run=False, backend="postgres", **overrides):
        from search_models import MineBody

        body = {"dir": self.big, "wing": "money", "mode": "convos"}
        body.update(overrides)
        req = MagicMock()
        req.json = AsyncMock(return_value=body)
        req.app.state.active_mines = set()

        async def fake_enqueue(payload):
            self.queued.append(payload)

        fake_cfg = MagicMock(backend=backend, palace_path="/tmp/palace")
        with patch.object(main._mp, "_config", fake_cfg), patch(
            "asyncio.create_subprocess_exec", side_effect=_fake_spawn()
        ) as spawn, patch.object(main, "_enqueue_pending_mine", side_effect=fake_enqueue), patch.object(
            main, "_kick_mine_drain"
        ) as kick, patch.object(main, "_miner_takes_max_new_bytes", return_value=bounded):
            result = await main.mine(req, MineBody(**body), x_api_key=None, dry_run=dry_run)
        return result, spawn, kick

    async def test_an_oversized_convos_file_is_queued_for_the_drain(self):
        result, spawn, kick = await self._post()
        spawn.assert_not_called()
        kick.assert_called_once()
        self.assertEqual(getattr(result, "status_code", None), 202)
        self.assertEqual(len(self.queued), 1)
        self.assertEqual(self.queued[0]["dir"], self.big)
        self.assertEqual(self.queued[0]["mode"], "convos")
        self.assertEqual(self.queued[0]["wing"], "money")
        import json

        doc = json.loads(result.body)
        self.assertIs(doc["queued"], True)
        self.assertEqual(doc["reason"], "oversized")

    # Flow 28b20196: once the drain has mined the file, the answer says so instead of queueing it again

    def _mined(self, path, mode="convos", **changes):
        return {main._mined_state_key(path, mode): {**main._source_witness(path), "mined_at": 1.0, **changes}}

    async def test_an_oversized_file_the_drain_has_mined_is_answered_already_mined(self):
        with patch.object(main, "_load_mined_state", return_value=self._mined(self.big)):
            result, spawn, kick = await self._post()
        spawn.assert_not_called()
        kick.assert_not_called()
        self.assertEqual(self.queued, [])
        self.assertIs(result["skipped"], True)
        self.assertEqual(result["outcome"], "already_mined")
        self.assertIn("unchanged", result["reason"])

    async def test_an_oversized_file_changed_since_its_mine_or_mined_in_another_mode_is_queued(self):
        for state in ({}, self._mined(self.big, size=5), self._mined(self.big, mtime=5.0),
                      self._mined(self.big, mode="session"), self._mined(self.small)):
            with self.subTest(state=state), patch.object(main, "_load_mined_state", return_value=state):
                self.queued.clear()
                result, _, _ = await self._post()
                self.assertEqual(getattr(result, "status_code", None), 202)
                self.assertEqual(len(self.queued), 1)

    async def test_the_mined_record_is_looked_up_under_the_translated_path(self):
        raw = "/client-home/jp/.claude/projects/x/big.jsonl"
        with patch.object(main, "_translate_client_path", side_effect=lambda p: self.big if p == raw else p), \
                patch.object(main, "_load_mined_state", return_value=self._mined(self.big)):
            result, _, _ = await self._post(dir=raw)
        self.assertEqual(result["outcome"], "already_mined")

    async def test_every_answer_names_its_outcome(self):
        import json

        result, _, _ = await self._post()
        self.assertEqual(json.loads(result.body)["outcome"], "queued")
        result, _, _ = await self._post(background=True)
        self.assertEqual(json.loads(result.body)["outcome"], "queued")
        result, _, _ = await self._post(dir=self.small)
        self.assertEqual(result["outcome"], "mined")
        result, _, _ = await self._post(dir=self.small, dry_run=True)
        self.assertEqual(result["outcome"], "preview")
        with patch.object(main, "_automine_disabled", return_value=(True, "paused")):
            result, _, _ = await self._post()
        self.assertEqual(result["outcome"], "skipped")
        with patch.object(main, "_mine_disk_floor_problem", return_value="low disk"):
            result, _, _ = await self._post(dir=self.small)
        self.assertEqual(result["outcome"], "skipped")
        main._repair_state.update(in_progress=True, mode="rebuild")
        result, _, _ = await self._post(dir=self.small)
        self.assertEqual(result["outcome"], "queued")

    async def test_a_mine_that_failed_is_not_named_mined(self):
        async def spawn(*args, **kwargs):
            proc = MagicMock()
            proc.communicate = AsyncMock(return_value=(b"", b"boom"))
            proc.returncode = 1
            return proc

        with patch(__name__ + "._fake_spawn", return_value=spawn):
            result, _, _ = await self._post(dir=self.small)
        self.assertEqual((result["returncode"], result["outcome"]), (1, "failed"))

    async def test_a_file_under_the_chunk_still_runs_blocking(self):
        result, spawn, _ = await self._post(dir=self.small)
        spawn.assert_called_once()
        self.assertEqual(self.queued, [])
        self.assertEqual(result.get("returncode"), 0)

    async def test_a_preview_of_an_oversized_file_still_runs_blocking(self):
        _, spawn, _ = await self._post(dry_run=True)
        spawn.assert_called_once()
        self.assertEqual(self.queued, [])

    async def test_a_miner_without_the_bounded_read_still_runs_blocking(self):
        _, spawn, _ = await self._post(bounded=False)
        spawn.assert_called_once()
        self.assertEqual(self.queued, [])

    async def test_a_directory_or_a_session_mine_still_runs_blocking(self):
        for overrides in ({"dir": self.dir}, {"mode": "session"}):
            with self.subTest(**overrides):
                self.queued.clear()
                _, spawn, _ = await self._post(**overrides)
                spawn.assert_called_once()
                self.assertEqual(self.queued, [])

    async def test_the_queued_entry_carries_every_field_the_caller_asked(self):
        result, _, _ = await self._post(extract="exchange", limit=7, tunnels=True)
        self.assertEqual(getattr(result, "status_code", None), 202)
        self.assertEqual(
            self.queued,
            [{"dir": self.big, "wing": "money", "mode": "convos", "extract": "exchange", "limit": 7, "tunnels": True}],
        )

    async def test_the_queued_entry_keeps_the_callers_untranslated_dir(self):
        """xreview r2 on #436: the drain translates the path itself, as for a background mine, so the queued entry
        carries the dir the caller sent, not the translated one."""
        raw = "/client-home/jp/.claude/projects/x/big.jsonl"
        with patch.object(main, "_translate_client_path", side_effect=lambda p: self.big if p == raw else p):
            result, spawn, _ = await self._post(dir=raw)
        spawn.assert_not_called()
        self.assertEqual(getattr(result, "status_code", None), 202)
        self.assertEqual([q["dir"] for q in self.queued], [raw])

    async def test_chroma_reaches_the_blocking_mine(self):
        """xreview r2 on #436: not only is nothing queued; the blocking mine subprocess runs."""
        with patch.object(main, "_exclusive_palace") as excl:
            excl.return_value.__aenter__ = AsyncMock(return_value=None)
            excl.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch.object(main._mp, "_get_client", create=True), patch.object(
                main._mp, "_reset_client", create=True
            ):
                result, spawn, kick = await self._post(backend="chroma")
        spawn.assert_called_once()
        kick.assert_not_called()
        self.assertEqual(self.queued, [])
        self.assertEqual(result.get("returncode"), 0)

    def test_the_drains_captured_witness_of_none_is_not_stated_again(self):
        """xreview r2 on #436: the drain passes the stat it took before spawning; when that stat found nothing
        (None) the decision is no, with no second stat. Omitting the witness (the /mine route) stats here."""
        with patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": "1000"}), patch.object(
            main, "_miner_takes_max_new_bytes", return_value=True
        ), patch.object(main, "_source_witness", return_value={"size": 5000}) as sw:
            self.assertFalse(main._oversized_for_drain(self.big, "convos", None))
            sw.assert_not_called()
            self.assertTrue(main._oversized_for_drain(self.big, "convos"))
            sw.assert_called_once_with(self.big)
            self.assertTrue(main._oversized_for_drain(self.big, "convos", {"size": 5000}))
            self.assertFalse(main._oversized_for_drain(self.big, "convos", {"size": 10}))

    async def test_a_chunk_of_0_or_a_file_of_exactly_the_chunk_runs_blocking(self):
        with patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": "0"}):
            _, spawn, _ = await self._post()
            spawn.assert_called_once()
        size = os.path.getsize(self.big)
        with patch.dict(os.environ, {"PALACE_MINE_CHUNK_BYTES": str(size)}):
            _, spawn, _ = await self._post()
            spawn.assert_called_once()
        self.assertEqual(self.queued, [])

    async def test_a_low_disk_still_queues_like_a_background_mine(self):
        """The drain holds queued mines until space is freed, as it does for background mines."""
        with patch.object(main, "_mine_disk_floor_problem", return_value="disk 98% full"):
            result, spawn, _ = await self._post()
        spawn.assert_not_called()
        self.assertEqual(getattr(result, "status_code", None), 202)
        self.assertEqual(len(self.queued), 1)

    async def test_a_pause_and_a_rebuild_answer_before_the_route(self):
        with patch.object(main, "_bench_lock_active", return_value=(True, "bench running")):
            result, spawn, _ = await self._post()
        spawn.assert_not_called()
        self.assertIs(result.get("skipped"), True)
        self.assertEqual(self.queued, [])
        main._repair_state.update({"in_progress": True, "mode": "rebuild"})
        result, spawn, _ = await self._post()
        spawn.assert_not_called()
        self.assertEqual(result.get("reason"), "repair-in-progress")


if __name__ == "__main__":
    unittest.main()
