"""A mine spawned right after a start waits for the refresher's first good pass (Sen 2026-11-28 11:2x).

11-28 11:16:20: a drain mine spawned 3 s after the daemon restarted, before the refresher held any needle,
got no seed and made 5 vault calls itself. _spawn_mine now waits (bounded, once per process) until every
configured needle has a kept value; past the bound the mine spawns and fetches its own (the fail-safe).
"""

import asyncio
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main


def _redact(states, alive=True, version=1):
    """A fake mempalace.redact whose vault_status() walks through ``states`` (the last one repeats)."""
    mod = types.ModuleType("mempalace.redact")
    if version is not None:
        mod.NEEDLE_SEED_VERSION = version
    mod._refresher_alive = lambda: alive
    calls = {"n": 0}

    def vault_status():
        i = min(calls["n"], len(states) - 1)
        calls["n"] += 1
        return states[i]

    mod.vault_status = vault_status
    mod.needle_seed_fd = lambda: None
    mod.NEEDLE_SEED_ENV = "MEMPALACE_NEEDLE_FD"
    mod._vault_values = {}
    return mod, calls


MISSING = [("alpha", 5.0), ("bravo", None)]
HELD = [("alpha", 5.0), ("bravo", 1.0)]


class TestMineWaitsForTheNeedles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        main._needle_wait["done"] = False
        self.spawned = []

        async def spawn(*args, **kwargs):
            self.spawned.append(asyncio.get_running_loop().time())
            return MagicMock()

        self._p = [patch("asyncio.create_subprocess_exec", side_effect=spawn),
                   patch.object(main, "_low_priority", side_effect=lambda c: c)]
        for p in self._p:
            p.start()

    async def asyncTearDown(self):
        for p in self._p:
            p.stop()
        main._needle_wait["done"] = False

    def _with(self, mod):
        return patch.dict(sys.modules, {"mempalace.redact": mod}), patch.object(
            sys.modules["mempalace"], "redact", mod, create=True)

    async def test_a_spawn_waits_until_every_needle_is_held(self):
        mod, calls = _redact([MISSING, MISSING, HELD])
        a, b = self._with(mod)
        with a, b, patch.object(main.asyncio, "sleep", new=AsyncMock()) as slept:
            await main._spawn_mine(["mine"])
        self.assertEqual(calls["n"], 3)          # missing, missing, held
        self.assertEqual(slept.await_count, 2)
        self.assertEqual(len(self.spawned), 1)

    async def test_past_the_bound_it_spawns_and_no_later_spawn_waits(self):
        mod, calls = _redact([MISSING])
        a, b = self._with(mod)
        # wait_for: a wait that never ends (no bound, or waiting again) fails here in seconds, not hours
        with a, b, patch.object(main, "NEEDLE_WAIT_S", 0.0), self.assertLogs("palace-daemon", level="WARNING"):
            await asyncio.wait_for(main._spawn_mine(["mine"]), 10)
        self.assertEqual(len(self.spawned), 1)    # the fail-safe: the mine fetches its own
        n = calls["n"]
        with a, b:
            await asyncio.wait_for(main._spawn_mine(["mine"]), 10)
        self.assertEqual(calls["n"], n)           # no second wait
        self.assertEqual(len(self.spawned), 2)

    async def test_nothing_to_wait_for_spawns_at_once(self):
        for mod in (_redact([MISSING], alive=False)[0],         # no refresher of ours
                    _redact([MISSING], version=None)[0],        # a mempalace without the seed
                    _redact([[]])[0]):                          # no needles configured
            main._needle_wait["done"] = False
            a, b = self._with(mod)
            # a short bound: a spawn that wrongly waits shows as sleeps, fast
            with a, b, patch.object(main, "NEEDLE_WAIT_S", 0.5), patch.object(
                main.asyncio, "sleep", new=AsyncMock()
            ) as slept, patch.object(main._log, "warning"):
                await main._spawn_mine(["mine"])
            self.assertEqual(slept.await_count, 0)
        self.assertEqual(len(self.spawned), 3)


if __name__ == "__main__":
    unittest.main()
