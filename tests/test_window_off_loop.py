"""GET /window and GET /source must not hold the event loop while their queries run.

Measured 2026-12-17 on the production palace: every bounded /window took 18.4-19.3 s, two parallel
sequential scans of about 8.4 s each (the page and the count of drawers with no filed_at), and both ran
on the event loop, so every other request waited the whole time. The connection here is a stand-in whose
queries sleep; nothing touches a database.
"""

import asyncio
import time
import unittest
from unittest.mock import patch

import main
import window_routes


class _Conn:
    def __init__(self, owner):
        self.owner = owner

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        owner = self.owner

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self.sql = sql
                if sql.startswith("SET LOCAL"):
                    return
                if sql.startswith("SELECT count(*)"):
                    owner.counts += 1
                else:
                    owner.pages += 1
                time.sleep(owner.delay)

            def fetchall(self):
                if self.sql.startswith("SELECT count(*)"):
                    return [(owner.missing,)]
                return [("d1", "w", "", "text", {}, "2026-09-02T10:00:00")]

        return Cur()

    def close(self):
        pass


class _Palace:
    def __init__(self, delay=0.0, missing=7):
        self.delay, self.missing, self.counts, self.pages = delay, missing, 0, 0

    def connect(self, *a, **k):
        return _Conn(self)


def _clear():
    # getattr: on a tree without the cache these tests must still run, and fail on latency.
    for name in ("_missing_cache", "_missing_refresh"):
        cache = getattr(window_routes, name, None)
        if cache is not None:
            cache.clear()


class _Case(unittest.IsolatedAsyncioTestCase):
    delay = 0.0

    async def asyncSetUp(self):
        self.palace = _Palace(delay=self.delay)
        self._patches = [
            patch.object(window_routes, "connect_postgres", self.palace.connect),
            patch.object(main, "_check_auth", return_value=None),
            patch.object(main, "_postgres_memcg_status", return_value=None),
            patch.object(main._mp, "handle_request", return_value={"result": {}}),
            patch.object(main._mp, "_get_collection", return_value=object()),
        ]
        for p in self._patches:
            p.start()
        _clear()

    async def asyncTearDown(self):
        for task in list(getattr(window_routes, "_missing_refresh", {}).values()):
            if not task.done():
                await asyncio.wait([task], timeout=10)
        for p in reversed(self._patches):
            p.stop()
        _clear()

    async def _window(self, **kw):
        args = dict(wing=None, room=None, since="2026-09-01", before="2026-09-03", source_file=None,
                    limit=5, cursor=None, x_api_key=None)
        args.update(kw)
        return await window_routes.window(**args)

    async def _health_while(self, coro):
        """Start ``coro``, send /health 50 ms in; return (how long /health waited from when it was due,
        whether ``coro`` was still running then, coro's result)."""
        t0 = time.monotonic()
        slow = asyncio.create_task(coro)
        await asyncio.sleep(0.05)
        await asyncio.wait_for(main.health(), timeout=10)
        waited = time.monotonic() - (t0 + 0.05)
        running = not slow.done()
        return waited, running, await slow


class TestHealthDuringASlowListing(_Case):
    delay = 0.6  # page + count: about 1.2 s of database time

    async def test_health_answers_within_200ms_while_window_is_slow(self):
        waited, running, body = await self._health_while(self._window())
        self.assertLess(waited, 0.2, f"/health waited {waited:.2f} s behind /window")
        self.assertTrue(running, "/window was not slow; the test proves nothing")
        self.assertEqual((body["count"], body["excluded_no_filed_at"]), (1, 7))

    async def test_health_answers_within_200ms_while_source_is_slow(self):
        coro = window_routes.source(source_file="a.jsonl", wing=None, limit=5, x_api_key=None)
        waited, running, body = await self._health_while(coro)
        self.assertLess(waited, 0.2, f"/health waited {waited:.2f} s behind /source")
        self.assertTrue(running, "/source was not slow; the test proves nothing")
        self.assertEqual(body["count"], 1)


class TestMissingCount(_Case):
    async def test_the_no_filed_at_count_is_read_once_per_wing_inside_its_ttl(self):
        await self._window()
        await self._window()
        await self._window(wing="other")
        self.assertEqual(self.palace.counts, 2)
        self.assertEqual(self.palace.pages, 3)

    async def test_ttl_zero_counts_every_time(self):
        with patch.dict("os.environ", {"PALACE_WINDOW_MISSING_TTL_S": "0"}):
            await self._window()
            await self._window()
        self.assertEqual(self.palace.counts, 2)

    async def test_a_burst_of_first_calls_shares_one_count(self):
        self.palace.delay = 0.05
        bodies = await asyncio.gather(*(self._window() for _ in range(8)))
        self.assertEqual(self.palace.counts, 1)
        self.assertTrue(all(b["excluded_no_filed_at"] == 7 for b in bodies))

    async def test_no_bound_no_count(self):
        await self._window(since=None, before=None)
        self.assertEqual(self.palace.counts, 0)

    async def test_listings_run_on_their_own_bounded_pool(self):
        self.assertGreaterEqual(window_routes._WINDOW_EXECUTOR._max_workers, 1)
        self.assertIsNot(window_routes._WINDOW_EXECUTOR, main._FAST_EXECUTOR)


if __name__ == "__main__":
    unittest.main()
