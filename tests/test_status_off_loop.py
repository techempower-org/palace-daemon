"""GET /backfill-age/status and /health must not hold the event loop or wait on slow probes.

Measured 2026-12-17 under backfill load: /backfill-age/status took 0.4-3.1 s (earlier calls past
10 s), and a /health sent while it ran waited up to 3.8 s, because the status handler connected,
counted 1.85M drawers, ran an anti-join over all of them and forked pgrep on the event loop. /health
on its own took 1.99 s, because it waited for `docker stats --no-stream` on every call.

The driver here is a stand-in whose queries sleep, so "slow" is controlled; nothing touches a database.
"""

import asyncio
import os
import sys
import time
import types
import unittest
from unittest.mock import MagicMock, patch

import backfill_routes
import main

DSN = "postgresql://palace:not-a-real-password@db.invalid:5432/palace"


class _Driver:
    """A psycopg2 stand-in: every execute sleeps ``delay`` seconds (blocking, like a real query)."""

    class OperationalError(Exception):
        pass

    def __init__(self, delay=0.0, fail_first=0):
        self.delay = delay
        self.fail_first = fail_first
        self.connects = 0
        self.closes = 0
        self.breakdowns = 0
        self.module = types.ModuleType("psycopg2")
        self.module.connect = self.connect
        self.module.OperationalError = self.OperationalError

    def connect(self, dsn, connect_timeout=None):
        self.connects += 1
        if self.fail_first > 0:
            self.fail_first -= 1
            raise self.OperationalError("could not connect")
        driver = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, *a):
                time.sleep(driver.delay)
                self.sql = sql
                if "WITH win" in sql:
                    driver.breakdowns += 1

            def fetchone(self):
                if "WITH win" in self.sql:
                    return (7, 1, 2, 3, 1)
                if "backfill_state" in self.sql:
                    return (40 + driver.connects,)
                return (100,)

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return Cur()

            def close(self):
                driver.closes += 1

        return Conn()


def _reset_caches():
    for name in ("_status_cache", "_status_refresh"):
        cache = getattr(backfill_routes, name, None)
        if cache is not None:
            cache.clear()
    if hasattr(main, "_memcg_cache"):
        main._memcg_cache.update({"at": None, "value": None})
        main._memcg_task = None


class _Fixture(unittest.IsolatedAsyncioTestCase):
    delay = 0.0

    async def asyncSetUp(self):
        self.driver = _Driver(delay=self.delay)
        self.pgrep = MagicMock(return_value=MagicMock(returncode=1, stdout=""))
        self._patches = [
            patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": DSN}),
            patch.dict(sys.modules, {"psycopg2": self.driver.module}),
            patch.object(main, "_check_viz_auth", return_value=None),
            patch("subprocess.run", self.pgrep),
            patch.object(main._mp, "handle_request", return_value={"result": {}}),
            patch.object(main._mp, "_get_collection", return_value=object()),
        ]
        for p in self._patches:
            p.start()
        _reset_caches()

    async def asyncTearDown(self):
        # Let any refresh started by the test finish on this loop before the patches go.
        for task in list(getattr(backfill_routes, "_status_refresh", {}).values()):
            if not task.done():
                await asyncio.wait([task], timeout=10)
        for p in reversed(self._patches):
            p.stop()
        _reset_caches()

    async def _status(self):
        return await backfill_routes.backfill_age_status(None, None)


class TestHealthDuringASlowStatus(_Fixture):
    delay = 0.5  # three queries: about 1.5 s of database time

    async def test_health_answers_within_200ms_while_status_is_slow(self):
        with patch.object(main, "_postgres_memcg_status", return_value=None):
            t0 = time.monotonic()
            status = asyncio.create_task(self._status())
            # A /health sent 50 ms into the status call. On a blocked loop it cannot even be sent until the
            # status call lets go, so its wait is counted from when it was due, not from when it started.
            await asyncio.sleep(0.05)
            await asyncio.wait_for(main.health(), timeout=10)
            waited = time.monotonic() - (t0 + 0.05)
            status_running = not status.done()
            body = await status
        self.assertLess(waited, 0.2, f"/health waited {waited:.2f} s behind the status call")
        # Positive control: the status call really was slow, and still running when /health answered.
        self.assertTrue(status_running, "the status call was not slow; the test proves nothing")
        self.assertGreaterEqual(time.monotonic() - t0, 1.4)
        self.assertEqual(body["total_drawers"], 100)


class TestHealthDoesNotWaitOnTheMemcgProbe(_Fixture):
    async def test_a_slow_docker_probe_is_never_awaited_by_health(self):
        calls = []

        def slow_probe():
            calls.append(time.monotonic())
            time.sleep(1.0)
            return {"container": "db", "usage": "1GiB", "limit": "6GiB", "percent": 0.17, "probed_at": 1}

        with patch.object(main, "_postgres_memcg_status", side_effect=slow_probe):
            t0 = time.monotonic()
            first = await asyncio.wait_for(main.health(), timeout=10)
            self.assertLess(time.monotonic() - t0, 0.2, "/health waited for docker stats")
            self.assertNotIn("postgres_memcg", first)  # nothing read yet: omitted, as on a probe failure
            await main._memcg_task  # the one background refresh /health started
            second = await main.health()
            third = await main.health()
        self.assertEqual(second["postgres_memcg"]["percent"], 0.17)
        self.assertEqual(third["postgres_memcg"]["percent"], 0.17)
        self.assertEqual(len(calls), 1, "the probe ran again inside its TTL")

    async def test_a_burst_of_health_calls_starts_one_probe(self):
        calls = []

        def slow_probe():
            calls.append(1)
            time.sleep(0.3)
            return {"percent": 0.1, "probed_at": 1}

        with patch.object(main, "_postgres_memcg_status", side_effect=slow_probe):
            await asyncio.gather(*(main.health() for _ in range(20)))
            await main._memcg_task
        self.assertEqual(len(calls), 1)

    async def test_the_probe_runs_off_the_fast_pool(self):
        self.assertIsNot(main._PROBE_EXECUTOR, main._FAST_EXECUTOR)
        self.assertEqual(main._PROBE_EXECUTOR._max_workers, 1)


class TestStatusCache(_Fixture):
    async def test_a_second_poll_inside_the_ttl_reads_nothing(self):
        a = await self._status()
        b = await self._status()
        self.assertEqual(self.driver.connects, 1)
        self.assertEqual(a["checkpointed_drawers"], b["checkpointed_drawers"])
        self.assertEqual((b["unprocessed_drawers"], b["unprocessed_reason_codes"]),
                         (7, {"added_during_run": 3, "added_after_run": 1, "pre_run_unmarked": 2, "no_filed_at": 1}))
        self.assertIn("counts_age_s", b)

    async def test_ttl_zero_reads_every_time(self):
        with patch.dict(os.environ, {"PALACE_BACKFILL_STATUS_TTL_S": "0"}):
            await self._status()
            await self._status()
        self.assertEqual(self.driver.connects, 2)

    async def test_concurrent_first_polls_share_one_read(self):
        self.driver.delay = 0.1
        bodies = await asyncio.gather(*(self._status() for _ in range(5)))
        self.assertEqual(self.driver.connects, 1)
        self.assertTrue(all(b["total_drawers"] == 100 for b in bodies))

    async def test_a_stale_entry_is_served_at_once_and_refreshed_behind(self):
        with patch.dict(os.environ, {"PALACE_BACKFILL_STATUS_TTL_S": "0.2"}):
            first = await self._status()
            await asyncio.sleep(0.25)
            self.driver.delay = 0.5
            t0 = time.monotonic()
            stale = await self._status()
            self.assertLess(time.monotonic() - t0, 0.2, "a stale entry waited for its refresh")
            self.assertEqual(stale["checkpointed_drawers"], first["checkpointed_drawers"])
            self.assertGreaterEqual(stale["counts_age_s"], 0.2)
            await backfill_routes._status_refresh[DSN]
            self.driver.delay = 0.0
            fresh = await self._status()
        self.assertEqual(fresh["checkpointed_drawers"], first["checkpointed_drawers"] + 1)
        # The anti-join has its own, longer TTL: the counts refreshed, the breakdown did not run again.
        self.assertEqual(self.driver.breakdowns, 1)
        self.assertIn("breakdown_age_s", fresh)

    async def test_a_failed_read_is_not_cached(self):
        self.driver.fail_first = 1
        with self.assertLogs("palace-daemon", level="WARNING"):
            first = await self._status()
        self.assertNotIn("total_drawers", first)
        second = await self._status()
        self.assertEqual(second["total_drawers"], 100)
        self.assertEqual(self.driver.connects, 2)

    async def test_the_connection_is_closed(self):
        await self._status()
        self.assertEqual(self.driver.closes, 1)

    async def test_a_burst_of_polls_holds_one_thread_per_lookup(self):
        """20 polls at once: one DSN lookup, one database read, one pgrep. Threads never pile up."""
        self.driver.delay = 0.05
        real_dsn = backfill_routes._status_dsn
        dsn_calls = []

        def slow_dsn(mp):
            dsn_calls.append(1)
            time.sleep(0.1)
            return real_dsn(mp)

        def slow_pgrep(*a, **k):
            time.sleep(0.1)
            return MagicMock(returncode=0, stdout="2\n")

        self.pgrep.side_effect = slow_pgrep
        with patch.object(backfill_routes, "_status_dsn", side_effect=slow_dsn):
            bodies = await asyncio.gather(*(self._status() for _ in range(20)))
        self.assertEqual(len(dsn_calls), 1)
        self.assertEqual(self.driver.connects, 1)
        self.assertEqual(self.pgrep.call_count, 1)
        self.assertTrue(all(b["workers"] == 2 and b["total_drawers"] == 100 for b in bodies))

    async def test_pgrep_runs_off_the_loop_on_every_poll(self):
        await self._status()
        await self._status()
        self.assertEqual(self.pgrep.call_count, 2)


if __name__ == "__main__":
    unittest.main()
