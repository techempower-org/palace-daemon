"""`POST /mine` `source`: a source-adapter mine runs through the daemon's one spawn path.

The hourly call-records mine (a systemd timer running ``mempalace mine <dir> --source livekit-calls``
directly) was the last scheduled mine outside the daemon. Outside it, it gets no needle seed from
``_spawn_mine``, so every run fetched the vault itself: 5 calls an hour, measured on the palace host's
vault-call ledger 2026-11-28 11:20-12:20, after the seed had taken every daemon mine to 0. Routing it
here makes it inherit the seed like every other mine.

The field is an ALLOWLIST, not a free string: an adapter decides where drawers go (``livekit-calls``
files into the private collection), so which adapters a network caller may name is policy. Only the
one with a caller is listed. A source mine is blocking only: the background queue and the repair
replay carry no adapter field, and a scheduled caller wants its exit status.

Run with::

    cd palace-daemon && venv/bin/python -m pytest tests/test_mine_source_adapter.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
from search_models import MineBody  # noqa: E402


def _fake_subprocess_factory(returncode=0, stdout=b"Source adapter 'livekit-calls': 2 drawer(s).", stderr=b""):
    async def _spawn(*args, **kwargs):
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(stdout, stderr))
        proc.returncode = returncode
        return proc

    return _spawn


class TestSourceField(unittest.TestCase):
    def test_the_one_listed_adapter_is_accepted(self):
        self.assertEqual(MineBody(dir="/x", source="livekit-calls").source, "livekit-calls")

    def test_omitted_is_none(self):
        self.assertIsNone(MineBody(dir="/x").source)

    def test_any_other_name_is_refused(self):
        for bad in ("filesystem", "media", "livekit-calls ", "LIVEKIT-CALLS", "", "--mode", "list"):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                MineBody(dir="/x", source=bad)


class TestMineRouteSource(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        with open(os.path.join(self.dir, "call-1.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")
        self._patches = [
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_check_auth", side_effect=lambda *_a, **_k: None),
        ]
        for p in self._patches:
            p.start()
        self._orig_repair = dict(main._repair_state)
        main._repair_state["in_progress"] = False

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        main._repair_state.clear()
        main._repair_state.update(self._orig_repair)
        self.tmp.cleanup()

    def _req(self, **overrides):
        body = {"dir": self.dir, "source": "livekit-calls"}
        body.update(overrides)
        req = MagicMock()
        req.json = AsyncMock(return_value=body)
        req.app.state.active_mines = set()
        return req, MineBody(**body)

    async def _run(self, **overrides):
        """-> (argv the subprocess got, argv _spawn_mine got, result)."""
        fake_cfg = MagicMock(backend="postgres", palace_path="/tmp/palace")
        real_spawn = main._spawn_mine
        seen = []

        async def spy(cmd, *a, **k):
            seen.append(list(cmd))
            return await real_spawn(cmd, *a, **k)

        with patch.object(main._mp, "_config", fake_cfg), patch.object(main, "_spawn_mine", side_effect=spy), patch(
            "asyncio.create_subprocess_exec", side_effect=_fake_subprocess_factory()
        ) as spawn:
            req, body = self._req(**overrides)
            result = await main.mine(req, body, x_api_key=None)
        spawn.assert_called_once()
        return list(spawn.call_args.args), seen, result

    async def test_a_source_mine_goes_through_the_one_spawn_path_with_the_adapter(self):
        argv, seen, result = await self._run()
        self.assertEqual(len(seen), 1, "the mine did not go through _spawn_mine (no needle seed)")
        tail = argv[argv.index("mine"):]
        self.assertEqual(tail, ["mine", self.dir, "--source", "livekit-calls", "--wait-lock", "600"])
        self.assertEqual(result["returncode"], 0)

    async def test_a_source_mine_passes_no_mode_wing_or_tunnels_flag(self):
        argv, _, _ = await self._run()
        for flag in ("--mode", "--wing", "--no-tunnels", "--extract", "--limit"):
            self.assertNotIn(flag, argv)

    async def test_a_plain_mine_is_unchanged(self):
        """Control: no source keeps today's argv."""
        argv, seen, _ = await self._run(source=None, mode="projects", wing="2g")
        self.assertEqual(len(seen), 1)
        self.assertIn("--mode", argv)
        self.assertNotIn("--source", argv)

    async def test_a_background_source_mine_is_refused(self):
        req, body = self._req(background=True)
        with patch.object(main, "_enqueue_pending_mine", new=AsyncMock()) as enq:
            with self.assertRaises(HTTPException) as cm:
                await main.mine(req, body, x_api_key=None)
        self.assertEqual(cm.exception.status_code, 400)
        enq.assert_not_called()

    async def test_any_pipeline_field_with_a_source_is_refused_not_ignored(self):
        """The adapter owns routing; a field it would silently drop is a caller mistake, so it is a 400."""
        for extra in ({"extract": "general"}, {"limit": 3}, {"mode": "projects"}, {"mode": "convos"},
                      {"wing": "calls"}, {"tunnels": False}):
            req, body = self._req(**extra)
            with self.subTest(extra=extra), self.assertRaises(HTTPException) as cm:
                await main.mine(req, body, x_api_key=None)
            self.assertEqual(cm.exception.status_code, 400)

    async def test_during_a_rebuild_a_source_mine_is_skipped_not_queued(self):
        main._repair_state.update({"in_progress": True, "mode": "rebuild"})
        req, body = self._req()
        with patch.object(main, "_enqueue_pending_mine", new=AsyncMock()) as enq:
            result = await main.mine(req, body, x_api_key=None)
        enq.assert_not_called()
        self.assertTrue(result.get("skipped"))


if __name__ == "__main__":
    unittest.main()
