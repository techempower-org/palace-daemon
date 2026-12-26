"""GET /window and GET /source must not hold the event loop while their queries run.

Measured 2026-12-17 on the production palace: every bounded /window took 18.4-19.3 s, two parallel
sequential scans of about 8.4 s each (the page and the count of drawers with no filed_at), and both ran
on the event loop, so every other request waited the whole time. The connection here is a stand-in whose
queries sleep; nothing touches a database.
"""

import asyncio
import os
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import main
import window_routes

from tests._optional_import import optional_module

# Absent on a tree from before it: the tests that need it then fail on behaviour, not at import. Only a bg_cache that
# cannot be found at all is tolerated; any other import error, its own included, is raised.
bg_cache = optional_module("bg_cache")


GATE_BACKSTOP_S = 120.0  # far past any test's own deadline: a failure, never the release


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
                    if owner.fail is not None:
                        raise owner.fail
                else:
                    owner.pages += 1
                    owner.started.append(tuple(params or ()))
                owner.enter()
                try:
                    if owner.gate is not None:
                        # Held until the test releases it; nothing else lets it go. The test always releases it in a
                        # finally, so the long wait only ends a run whose test broke, and then this query fails.
                        if not owner.gate.wait(GATE_BACKSTOP_S):
                            raise AssertionError(f"the gate was not released within {GATE_BACKSTOP_S} s")
                    else:
                        time.sleep(owner.delay)
                finally:
                    owner.leave()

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
        self.fail = None
        self.gate = None  # a threading.Event: when set here, every query waits on it instead of sleeping
        self.started = []  # the params of each page query, in the order the queries started
        self.running = self.most_running = 0
        self._lock = threading.Lock()

    def enter(self):
        with self._lock:
            self.running += 1
            self.most_running = max(self.most_running, self.running)

    def leave(self):
        with self._lock:
            self.running -= 1

    def connect(self, *a, **k):
        return _Conn(self)


def _clear():
    # getattr: on a tree without these caches the tests must still run, and fail on behaviour.
    for name in ("_MISSING", "_missing_cache", "_missing_refresh"):
        cache = getattr(window_routes, name, None)
        if cache is not None:
            cache.clear()


def _cached_wings():
    cache = getattr(window_routes, "_MISSING", None)
    if cache is not None:
        return len(cache), cache.in_flight()
    return len(getattr(window_routes, "_missing_cache", {})), len(getattr(window_routes, "_missing_refresh", {}))


BUDGET = 0.5


def _within(aw, timeout=15.0):
    return asyncio.wait_for(aw, timeout)


async def _until(ready, what, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not ready():
        if time.monotonic() > deadline:
            raise AssertionError(f"not reached within {timeout} s: {what}")
        await asyncio.sleep(0.01)


async def _slots_freed(timeout=5.0):
    deadline = time.monotonic() + timeout
    while window_routes._PAGES.admitted():
        if time.monotonic() > deadline:
            raise AssertionError(f"{window_routes._PAGES.admitted()} listing slots still held after {timeout} s")
        await asyncio.sleep(0.02)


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
        for task in list(asyncio.all_tasks()):
            if task is not asyncio.current_task() and not task.done():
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
        await asyncio.wait_for(main.health(), timeout=15)
        waited = time.monotonic() - (t0 + 0.05)
        running = not slow.done()
        return waited, running, await slow


class TestHealthDuringASlowListing(_Case):
    delay = 1.0  # /window: page + count, about 2 s; /source: one query, about 1 s

    async def test_health_answers_within_budget_while_window_is_slow(self):
        waited, running, body = await self._health_while(self._window())
        self.assertLess(waited, BUDGET, f"/health waited {waited:.2f} s behind /window")
        self.assertTrue(running, "/window was not slow; the test proves nothing")
        self.assertEqual((body["count"], body["excluded_no_filed_at"]), (1, 7))

    async def test_health_answers_within_budget_while_source_is_slow(self):
        coro = window_routes.source(source_file="a.jsonl", wing=None, limit=5, x_api_key=None)
        waited, running, body = await self._health_while(coro)
        self.assertLess(waited, BUDGET, f"/health waited {waited:.2f} s behind /source")
        self.assertTrue(running, "/source was not slow; the test proves nothing")
        self.assertEqual(body["count"], 1)


class TestMissingCount(_Case):
    async def test_the_no_filed_at_count_is_read_once_per_wing_inside_its_ttl(self):
        await self._window()
        body = await self._window()
        await self._window(wing="other")
        self.assertEqual(self.palace.counts, 2)
        self.assertEqual(self.palace.pages, 3)
        self.assertIsInstance(body.get("excluded_no_filed_at_age_s"), float)

    async def test_no_bound_no_count_and_no_age(self):
        body = await self._window(since=None, before=None)
        self.assertEqual(self.palace.counts, 0)
        self.assertIn("excluded_no_filed_at_age_s", body)
        self.assertIsNone(body["excluded_no_filed_at_age_s"])

    async def test_ttl_zero_counts_every_time(self):
        with patch.dict(os.environ, {"PALACE_WINDOW_MISSING_TTL_S": "0"}):
            await self._window()
            await self._window()
        self.assertEqual(self.palace.counts, 2)

    async def test_bad_ttl_values_fall_back_to_300s(self):
        for raw in ("abc", "nan", "inf", "-5"):
            _clear()
            before = self.palace.counts
            with patch.dict(os.environ, {"PALACE_WINDOW_MISSING_TTL_S": raw}):
                await self._window()
                await self._window()
            self.assertEqual(self.palace.counts - before, 1, raw)

    async def test_an_infinite_ttl_does_not_make_the_count_permanent(self):
        with patch.dict(os.environ, {"PALACE_WINDOW_MISSING_TTL_S": "inf"}):
            await self._window()
        # inf fell back to 300 s, so with the clock 20 minutes on the count is past 3 x TTL and read again.
        cache = getattr(window_routes, "_MISSING", None)
        self.assertIsNotNone(cache, "no bounded count cache")
        cache._entries[""] = (cache._entries[""][0] - 1200, cache._entries[""][1])
        with patch.dict(os.environ, {"PALACE_WINDOW_MISSING_TTL_S": "inf"}):
            await self._window()
        self.assertEqual(self.palace.counts, 2)

    async def test_a_burst_of_first_calls_shares_one_count(self):
        self.palace.delay = 0.05
        bodies = await _within(asyncio.gather(*(self._window() for _ in range(8))))
        self.assertEqual(self.palace.counts, 1)
        self.assertTrue(all(b["excluded_no_filed_at"] == 7 for b in bodies))

    async def test_the_cache_holds_at_most_64_wings_and_no_finished_task(self):
        for i in range(70):
            await self._window(wing=f"w{i}")
        entries, in_flight = _cached_wings()
        self.assertLessEqual(entries, 64)
        self.assertEqual(in_flight, 0)

    async def test_past_three_ttls_a_failing_count_is_not_hidden_behind_an_old_one(self):
        clock = types.SimpleNamespace(t=0.0)
        with patch.dict(os.environ, {"PALACE_WINDOW_MISSING_TTL_S": "0.3"}), \
                patch.object(bg_cache, "_now", lambda: clock.t, create=True):
            await self._window()
            clock.t = 0.9  # 3 x TTL, on bg_cache's clock rather than a real sleep
            self.palace.fail = RuntimeError("count failed")
            with self.assertLogs("palace-daemon", level="WARNING"), self.assertRaises(RuntimeError):
                await self._window()

    async def test_with_the_count_refused_at_the_cap_the_listing_still_answers(self):
        refused = getattr(bg_cache, "Busy", RuntimeError)

        async def busy(*a, **k):
            raise refused("8 reads in flight")

        with patch.object(window_routes._MISSING, "get", busy):
            try:
                body = await self._window(wing="w-new")
            except Exception as exc:
                self.fail(f"the listing failed with the count refused: {type(exc).__name__}")
        self.assertEqual(body["count"], 1)
        self.assertIsNone(body["excluded_no_filed_at"])
        self.assertIsNone(body["excluded_no_filed_at_age_s"])


class TestTheListingQueueIsBounded(_Case):
    """At most 2 running + 4 waiting per worker page queries are admitted; one more gets a 503."""

    async def test_past_the_bound_a_listing_gets_503_with_retry_after(self):
        self.palace.delay = 0.3
        results = await _within(asyncio.gather(*(self._window(since=None, before=None) for _ in range(13)),
                                               return_exceptions=True))
        refused = [r for r in results if isinstance(r, HTTPException)]
        self.assertEqual(len(refused), 3, f"{len(refused)} of 13 refused")
        self.assertEqual(window_routes._PAGES.limit, 10)
        self.assertTrue(all(r.status_code == 503 and r.headers.get("Retry-After") for r in refused))
        self.assertEqual(sum(isinstance(r, dict) for r in results), 10)
        self.assertEqual(window_routes._PAGES.admitted(), 0)
        self.assertEqual((await self._window(since=None, before=None))["count"], 1)

    async def test_a_listing_whose_caller_goes_away_frees_its_slot(self):
        self.palace.delay = 0.2
        calls = [asyncio.create_task(self._window(since=None, before=None)) for _ in range(10)]
        await asyncio.sleep(0.05)
        self.assertEqual(window_routes._PAGES.admitted(), 10)
        for c in calls:
            c.cancel()
        await _within(asyncio.gather(*calls, return_exceptions=True))
        await _slots_freed()
        # Cancelled before they started, the queued ones never ran.
        self.assertLess(self.palace.pages, 10)

    async def test_a_submission_that_fails_frees_its_slot(self):
        with patch.object(window_routes._WINDOW_EXECUTOR, "submit", side_effect=RuntimeError("pool shut down")):
            with self.assertRaises(RuntimeError):
                await self._window(since=None, before=None)
        self.assertEqual(window_routes._PAGES.admitted(), 0)
        self.assertEqual((await self._window(since=None, before=None))["count"], 1)

    async def test_a_page_query_that_raises_frees_its_slot(self):
        def broken(sql, params):
            raise RuntimeError("statement timeout")

        with patch.object(window_routes, "_run", broken):
            with self.assertRaises(RuntimeError):
                await self._window(since=None, before=None)
        await _slots_freed()
        self.assertEqual((await self._window(since=None, before=None))["count"], 1)

    async def test_cancelling_one_queued_listing_frees_its_slot_and_it_never_runs(self):
        # The two workers are held on a gate, so the fifth listing is provably still queued when it is cancelled.
        # Each listing names its own source file, so the queries that started say which listings they were.
        files = [f"listing-{i}.jsonl" for i in range(5)]

        def started():
            return {f for f in files for params in self.palace.started if f in params}

        self.palace.gate = threading.Event()
        calls = [asyncio.create_task(self._window(since=None, before=None, source_file=f)) for f in files]
        try:
            await _until(lambda: self.palace.running == 2 and window_routes._PAGES.admitted() == 5,
                         "2 queries running and 5 listings admitted")
            self.assertEqual(started(), set(files[:2]), "the first two listings hold the workers")
            calls[-1].cancel()
            await _until(calls[-1].done, "the cancelled listing finished")
        finally:
            self.palace.gate.set()
        results = await _within(asyncio.gather(*calls, return_exceptions=True))
        self.assertIsInstance(results[-1], asyncio.CancelledError)
        self.assertEqual(sum(isinstance(r, dict) for r in results), 4)
        await _slots_freed()
        self.assertEqual(started(), set(files[:4]), "the cancelled fifth listing started its query")
        self.assertEqual(self.palace.pages, 4)
        self.assertEqual((await self._window(since=None, before=None))["count"], 1)

    async def test_listings_run_two_at_a_time_by_default(self):
        self.assertEqual(window_routes._WINDOW_EXECUTOR._max_workers, 2)
        self.assertIsNot(window_routes._WINDOW_EXECUTOR, main._FAST_EXECUTOR)
        self.palace.delay = 0.3
        await _within(asyncio.gather(*(self._window(since=None, before=None) for _ in range(6))))
        self.assertEqual(self.palace.most_running, 2)

    def test_bad_worker_values_fall_back_or_clamp(self):
        cases = {"abc": 2, "nan": 2, "inf": 2, "-3": 1, "0": 1, "1000": 8, "4": 4, "2.5": 2}
        for raw, want in cases.items():
            with patch.dict(os.environ, {"PALACE_WINDOW_WORKERS": raw}):
                pool = window_routes._make_window_executor()
            try:
                self.assertEqual(pool._max_workers, want, raw)
            finally:
                pool.shutdown(wait=False)


class TestBadConfigCannotStopTheDaemon(unittest.TestCase):
    def test_main_imports_with_unreadable_values(self):
        import tempfile

        env = dict(os.environ, PALACE_MEMCG_TTL_S="abc", PALACE_WINDOW_WORKERS="nan",
                   PALACE_WINDOW_MISSING_TTL_S="inf", PALACE_BACKFILL_STATUS_TTL_S="x",
                   PALACE_BACKFILL_BREAKDOWN_TTL_S="-1")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "workers")
            # The answer goes to a file: importing main takes over stdout.
            code = ("import sys, main, window_routes; "
                    "open(sys.argv[1], 'w').write(str(window_routes._WINDOW_EXECUTOR._max_workers))")
            proc = subprocess.run([sys.executable, "-c", code, out], cwd=root, env=env, capture_output=True,
                                  text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
            with open(out) as f:
                self.assertEqual(f.read(), "2")


if __name__ == "__main__":
    unittest.main()
