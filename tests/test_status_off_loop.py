"""GET /backfill-age/status and /health must not hold the event loop or wait on slow probes.

Measured 2026-12-17 under backfill load: /backfill-age/status took 0.4-3.1 s (earlier calls past
10 s), and a /health sent while it ran waited up to 3.8 s, because the status handler connected,
counted 1.85M drawers, ran an anti-join over all of them and forked pgrep on the event loop. /health
on its own took 1.99 s, because it waited for `docker stats --no-stream` on every call.

The driver here is a stand-in whose queries sleep, so "slow" is controlled; nothing touches a database.
Latency budgets are 0.5 s against 1-2 s of stand-in work, so a loaded runner cannot flip them.
"""

import asyncio
import gc
import logging
import os
import secrets
import sys
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch

import backfill_routes
import main

try:  # absent on a tree from before it; the tests that need it then fail on behaviour, not at import
    import bg_cache
except ImportError:  # pragma: no cover
    bg_cache = None

# A fake, made per run (the repo's convention), so no literal looks like a credential to a scanner.
PASSWORD = "FAKE-" + secrets.token_hex(8)
DSN = f"postgresql://palace:{PASSWORD}@db.invalid:5432/palace"
BUDGET = 0.5  # how long a /health may wait, counted from when it was due


class _Driver:
    """A psycopg2 stand-in: every execute sleeps ``delay`` seconds (blocking, like a real query)."""

    class OperationalError(Exception):
        pass

    class QueryCanceled(OperationalError):
        pass

    def __init__(self, delay=0.0):
        self.delay = delay
        self.fail = None  # an exception to raise from connect, after ``delay``
        self.fail_breakdown = False  # the anti-join raises (a statement timeout); the counts still work
        # block_breakdown: the anti-join blocks until the connection's cancel() (then raises QueryCanceled,
        # as psycopg2 does), or for 8 s at most (then returns): a missing cancel fails a test by its deadline.
        self.block_breakdown = False
        self.scan_started = threading.Event()
        self.cancelled = threading.Event()
        self.cancels = 0
        self.on_execute = lambda sql: None  # sees every statement
        self.connects = self.closes = self.count_reads = self.breakdowns = 0
        self.module = types.ModuleType("psycopg2")
        self.module.connect = self.connect
        self.module.OperationalError = self.OperationalError

    def connect(self, dsn, connect_timeout=None):
        self.connects += 1
        if self.fail is not None:
            time.sleep(self.delay)
            raise self.fail
        driver = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, *a):
                time.sleep(driver.delay)
                self.sql = sql
                driver.on_execute(sql)
                if "WITH win" in sql:
                    driver.breakdowns += 1
                    if driver.block_breakdown:
                        driver.scan_started.set()
                        if driver.cancelled.wait(8):
                            raise driver.QueryCanceled("canceling statement due to user request")
                    if driver.fail_breakdown:
                        raise driver.OperationalError("canceling statement due to statement timeout")
                elif "backfill_state" in sql:
                    driver.count_reads += 1

            def fetchone(self):
                if "WITH win" in self.sql:
                    return (7, 1, 2, 3, 1)
                if "backfill_state" in self.sql:
                    return (40 + driver.count_reads,)
                return (100,)

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return Cur()

            def cancel(self):
                driver.cancels += 1
                driver.cancelled.set()

            def close(self):
                driver.closes += 1

        return Conn()


def _reset_caches():
    # getattr throughout: on a tree without these caches the tests must still run, and fail on behaviour.
    for name in ("_STATUS_COUNTS", "_STATUS_BREAKDOWN", "_STATUS_LOOKUPS", "_STATUS_REPORTED", "_STATUS_SCANS",
                 "_status_cache", "_status_refresh", "_status_inflight"):
        cache = getattr(backfill_routes, name, None)
        if cache is not None:
            cache.clear()
    if hasattr(main, "_memcg_cache"):
        main._memcg_cache.update({"at": None, "value": None})
        main._memcg_task = None


class _Clock:
    """bg_cache's clock, moved by hand, so TTL boundaries do not depend on how fast the runner is."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _within(aw, timeout=15.0):
    return asyncio.wait_for(aw, timeout)


async def _idle(name, timeout=10.0):
    """Wait, on the real clock and for at most ``timeout`` s, until ``name`` has no read in flight."""
    deadline = time.monotonic() + timeout
    while _in_flight(name):
        if time.monotonic() > deadline:
            raise AssertionError(f"{name}: a read still in flight after {timeout} s")
        await asyncio.sleep(0.02)


def _in_flight(name):
    cache = getattr(backfill_routes, name, None)
    return cache.in_flight() if cache is not None and hasattr(cache, "in_flight") else 0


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
        # Let any read a test started finish on this loop before the patches go.
        for task in list(asyncio.all_tasks()):
            if task is not asyncio.current_task() and not task.done():
                await asyncio.wait([task], timeout=10)
        for p in reversed(self._patches):
            p.stop()
        _reset_caches()

    async def _status(self):
        return await backfill_routes.backfill_age_status(None, None)

    def _clock(self):
        clock = _Clock()
        p = patch.object(bg_cache, "_now", clock, create=True)
        p.start()
        self.addCleanup(p.stop)
        return clock

    async def _health_while(self, coro):
        """Start ``coro``, send /health 50 ms in; return (how long /health waited from when it was due,
        whether ``coro`` was still running when /health answered, coro's result)."""
        t0 = time.monotonic()
        slow = asyncio.create_task(coro)
        await asyncio.sleep(0.05)
        await asyncio.wait_for(main.health(), timeout=15)
        waited = time.monotonic() - (t0 + 0.05)
        running = not slow.done()
        return waited, running, await slow


class TestHealthDuringASlowStatus(_Fixture):
    delay = 0.6  # three queries on a cold cache: about 1.8 s of database time

    async def test_health_answers_within_budget_while_status_is_slow(self):
        with patch.object(main, "_postgres_memcg_status", return_value=None):
            waited, running, body = await self._health_while(self._status())
        self.assertLess(waited, BUDGET, f"/health waited {waited:.2f} s behind the status call")
        # Positive control: the status call really was slow, and still running when /health answered.
        self.assertTrue(running, "the status call was not slow; the test proves nothing")
        self.assertEqual(body["total_drawers"], 100)


class TestPgrepOffTheLoop(_Fixture):
    async def test_health_answers_within_budget_while_pgrep_blocks(self):
        def slow_pgrep(*a, **k):
            time.sleep(1.2)
            return MagicMock(returncode=0, stdout="1\n")

        await self._status()  # warm the counts: only pgrep is slow now
        self.pgrep.side_effect = slow_pgrep
        with patch.object(main, "_postgres_memcg_status", return_value=None):
            waited, running, body = await self._health_while(self._status())
        self.assertLess(waited, BUDGET, f"/health waited {waited:.2f} s behind pgrep")
        self.assertTrue(running, "pgrep was not slow; the test proves nothing")
        self.assertEqual(body["workers"], 1)


class TestHealthDoesNotWaitOnTheMemcgProbe(_Fixture):
    async def test_a_slow_docker_probe_is_never_awaited_by_health(self):
        calls = []

        def slow_probe():
            calls.append(time.monotonic())
            time.sleep(1.5)
            return {"container": "db", "usage": "1GiB", "limit": "6GiB", "percent": 0.17, "probed_at": 1}

        with patch.object(main, "_postgres_memcg_status", side_effect=slow_probe):
            t0 = time.monotonic()
            first = await asyncio.wait_for(main.health(), timeout=15)
            waited = time.monotonic() - t0
            self.assertLess(waited, BUDGET, f"/health waited {waited:.2f} s for docker stats")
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
            await _within(asyncio.gather(*(main.health() for _ in range(20))))
            await main._memcg_task
        self.assertEqual(len(calls), 1)

    async def test_a_failed_probe_is_logged_by_class_only(self):
        with patch.object(main, "_postgres_memcg_status", side_effect=RuntimeError(f"docker said {PASSWORD}")):
            with self.assertLogs("palace-daemon", level="WARNING") as logs:
                await main.health()
                await asyncio.gather(main._memcg_task, return_exceptions=True)
        text = "\n".join(logs.output)
        self.assertIn("RuntimeError", text)
        self.assertNotIn(PASSWORD, text)

    async def test_bad_ttl_values_fall_back_to_30s(self):
        for raw in ("abc", "nan", "inf", "-5"):
            calls = []
            _reset_caches()
            with patch.dict(os.environ, {"PALACE_MEMCG_TTL_S": raw}), \
                 patch.object(main, "_postgres_memcg_status",
                              side_effect=lambda: calls.append(1) or {"percent": 0.1}):
                await main.health()
                await main._memcg_task
                await main.health()  # inside 30 s: no second probe
            self.assertEqual(len(calls), 1, raw)

    async def test_the_probe_runs_off_the_fast_pool(self):
        self.assertIsNot(main._PROBE_EXECUTOR, main._FAST_EXECUTOR)
        self.assertEqual(main._PROBE_EXECUTOR._max_workers, 1)


class TestStatusCache(_Fixture):
    async def test_a_second_poll_inside_the_ttl_reads_nothing(self):
        a = await self._status()
        await _idle("_STATUS_BREAKDOWN")  # the breakdown is read behind the first poll
        b = await self._status()
        self.assertEqual((self.driver.count_reads, self.driver.breakdowns), (1, 1))
        self.assertTrue(a["breakdown_pending"])
        self.assertFalse(b["breakdown_pending"])
        self.assertEqual(a["checkpointed_drawers"], b["checkpointed_drawers"])
        self.assertEqual((b["unprocessed_drawers"], b["unprocessed_reason_codes"]),
                         (7, {"added_during_run": 3, "added_after_run": 1, "pre_run_unmarked": 2, "no_filed_at": 1}))
        self.assertIn("counts_age_s", b)
        self.assertIn("breakdown_age_s", b)

    async def test_counts_ttl_zero_reads_counts_every_time(self):
        with patch.dict(os.environ, {"PALACE_BACKFILL_STATUS_TTL_S": "0"}):
            await self._status()
            await _idle("_STATUS_BREAKDOWN")
            await self._status()
        self.assertEqual(self.driver.count_reads, 2)
        self.assertEqual(self.driver.breakdowns, 1)  # its own TTL still holds

    async def test_breakdown_ttl_zero_turns_the_breakdown_off(self):
        with patch.dict(os.environ, {"PALACE_BACKFILL_BREAKDOWN_TTL_S": "0"}):
            await self._status()
            body = await self._status()
        await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(self.driver.breakdowns, 0)
        self.assertEqual(self.driver.count_reads, 1)  # the counts' TTL still holds
        for field in ("unprocessed_drawers", "breakdown_age_s", "breakdown_pending"):
            self.assertNotIn(field, body)

    async def test_a_breakdown_ttl_shorter_than_the_counts_ttl_is_honoured(self):
        env = {"PALACE_BACKFILL_STATUS_TTL_S": "60", "PALACE_BACKFILL_BREAKDOWN_TTL_S": "0.3"}
        clock = self._clock()
        with patch.dict(os.environ, env):
            await self._status()
            await _idle("_STATUS_BREAKDOWN")
            clock.t = 0.9  # 3 x its TTL: too old to serve; the poll starts a refresh and does not wait
            body = await self._status()
            self.assertTrue(body["breakdown_pending"])
            await _idle("_STATUS_BREAKDOWN")
        self.assertEqual((self.driver.count_reads, self.driver.breakdowns), (1, 2))

    async def test_bad_ttl_values_fall_back_to_the_defaults(self):
        for raw in ("abc", "nan", "inf", "-5"):
            _reset_caches()
            before = self.driver.count_reads
            env = {"PALACE_BACKFILL_STATUS_TTL_S": raw, "PALACE_BACKFILL_BREAKDOWN_TTL_S": raw}
            with patch.dict(os.environ, env):
                await self._status()
                await self._status()
            self.assertEqual(self.driver.count_reads - before, 1, raw)

    async def test_concurrent_first_polls_share_one_read(self):
        self.driver.delay = 0.1
        bodies = await _within(asyncio.gather(*(self._status() for _ in range(5))))
        await _idle("_STATUS_BREAKDOWN")
        self.assertEqual((self.driver.count_reads, self.driver.breakdowns), (1, 1))
        self.assertTrue(all(b["total_drawers"] == 100 for b in bodies))

    async def test_a_stale_entry_is_served_at_once_and_refreshed_behind(self):
        clock = self._clock()
        with patch.dict(os.environ, {"PALACE_BACKFILL_STATUS_TTL_S": "0.5"}):
            first = await self._status()
            await _idle("_STATUS_BREAKDOWN")
            clock.t = 1.0  # 2 x TTL: stale, still inside 3 x TTL
            self.driver.delay = 0.6
            t0 = time.monotonic()
            stale = await self._status()
            self.assertLess(time.monotonic() - t0, BUDGET, "a stale entry waited for its refresh")
            self.assertEqual(stale["checkpointed_drawers"], first["checkpointed_drawers"])
            self.assertEqual(stale["counts_age_s"], 1.0)
            await _idle("_STATUS_COUNTS")
            self.driver.delay = 0.0
            fresh = await self._status()
        self.assertEqual(fresh["checkpointed_drawers"], first["checkpointed_drawers"] + 1)
        self.assertEqual(self.driver.breakdowns, 1)  # the breakdown's own TTL held

    async def test_past_three_ttls_a_failing_refresh_is_not_hidden_behind_old_counts(self):
        clock = self._clock()
        with patch.dict(os.environ, {"PALACE_BACKFILL_STATUS_TTL_S": "0.3"}):
            await self._status()
            clock.t = 0.9  # 3 x TTL
            self.driver.fail = self.driver.OperationalError("connection refused")
            with self.assertLogs("palace-daemon", level="WARNING"):
                body = await self._status()
        self.assertNotIn("total_drawers", body)

    async def test_a_failed_read_is_not_cached(self):
        self.driver.fail = self.driver.OperationalError("could not connect")
        with self.assertLogs("palace-daemon", level="WARNING"):
            first = await self._status()
        self.assertNotIn("total_drawers", first)
        self.driver.fail = None
        second = await self._status()
        self.assertEqual(second["total_drawers"], 100)

    async def test_repeated_refresh_failures_are_logged_once_per_interval(self):
        clock = self._clock()
        with patch.dict(os.environ, {"PALACE_BACKFILL_STATUS_TTL_S": "0.2"}):
            await self._status()
            await _idle("_STATUS_BREAKDOWN")  # the breakdown read behind it finishes before the failures
            self.driver.fail = self.driver.OperationalError("connection refused")
            with self.assertLogs("palace-daemon", level="WARNING") as logs:
                for t in (0.2, 0.4, 0.55):
                    clock.t = t  # stale, inside 3 x TTL: each poll is served and starts a refresh that fails
                    await self._status()
                    await _idle("_STATUS_COUNTS")
        # Every status warning counts, the handler's own included, not only the refresh's.
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("counts refresh failed", logs.output[0])

    async def test_a_failed_breakdown_with_20_callers_runs_once_and_logs_its_class_once(self):
        calls = []

        def failing_breakdown(dsn):
            calls.append(1)
            time.sleep(0.1)
            raise self.driver.OperationalError(f"anti-join failed on {dsn}")

        with patch.object(backfill_routes, "_status_read_breakdown", failing_breakdown), \
                self.assertLogs("palace-daemon", level="WARNING") as logs:
            bodies = await _within(asyncio.gather(*(self._status() for _ in range(20))))
            await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("breakdown refresh failed: OperationalError", logs.output[0])
        self.assertNotIn("anti-join failed", logs.output[0])  # the class only
        self.assertNotIn(PASSWORD, logs.output[0])
        # The counts and progress stay; the breakdown fields are left out, and the flag says so.
        self.assertTrue(all(b["total_drawers"] == 100 and "progress_pct" in b for b in bodies))
        self.assertTrue(all("unprocessed_drawers" not in b and "breakdown_age_s" not in b for b in bodies))
        self.assertTrue(all(b["breakdown_pending"] for b in bodies))

    async def test_callers_sharing_a_failed_counts_read_log_it_once_per_place(self):
        self.driver.delay = 0.1
        self.driver.fail = self.driver.OperationalError(f"could not connect: {DSN}")
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            await _within(asyncio.gather(*(self._status() for _ in range(20))))
        self.assertEqual(sum("counts refresh failed" in line for line in logs.output), 1, logs.output)
        self.assertEqual(sum("enrichment failed" in line for line in logs.output), 1, logs.output)
        self.assertEqual(len(logs.output), 2, logs.output)
        self.assertFalse([line for line in logs.output if PASSWORD in line])

    async def test_the_connection_is_closed(self):
        await self._status()
        await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(self.driver.closes, self.driver.connects)

    async def test_a_burst_of_polls_holds_one_thread_per_lookup(self):
        """20 polls at once: one DSN lookup, one counts read, one breakdown, one pgrep."""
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
            bodies = await _within(asyncio.gather(*(self._status() for _ in range(20))))
            await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(len(dsn_calls), 1)
        self.assertEqual((self.driver.count_reads, self.driver.breakdowns), (1, 1))
        self.assertEqual(self.pgrep.call_count, 1)
        self.assertTrue(all(b["workers"] == 2 and b["total_drawers"] == 100 for b in bodies))


class TestTheBreakdownIsNeverWaitedFor(_Fixture):
    """The anti-join can take 16 s on a cold page cache: a status call must not wait for it."""

    def _blocking_breakdown(self):
        calls, started, release = [], threading.Event(), threading.Event()

        def breakdown(dsn):
            calls.append(1)
            started.set()
            release.wait(10)
            return 7, {"no_filed_at": 7}

        self.addCleanup(release.set)
        return breakdown, calls, started, release

    async def test_a_status_call_answers_at_once_while_the_breakdown_runs(self):
        breakdown, calls, started, release = self._blocking_breakdown()
        with patch.object(backfill_routes, "_status_read_breakdown", breakdown):
            t0 = time.monotonic()
            first = await _within(self._status())
            waited = time.monotonic() - t0
            self.assertTrue(started.wait(5), "the breakdown never started")
            again = await _within(self._status())  # still running: joins nothing, starts nothing
            release.set()
            await _idle("_STATUS_BREAKDOWN")
            after = await self._status()
        self.assertLess(waited, 1.0, f"the status call waited {waited:.2f} s for the breakdown")
        self.assertEqual(first["total_drawers"], 100)
        for body in (first, again):
            self.assertTrue(body["breakdown_pending"])
            self.assertNotIn("unprocessed_drawers", body)
        self.assertEqual(len(calls), 1)
        self.assertFalse(after["breakdown_pending"])
        self.assertEqual((after["unprocessed_drawers"], after["unprocessed_reason_codes"]), (7, {"no_filed_at": 7}))
        self.assertIn("breakdown_age_s", after)

    async def test_a_burst_while_the_breakdown_runs_starts_one_scan(self):
        breakdown, calls, started, release = self._blocking_breakdown()
        with patch.object(backfill_routes, "_status_read_breakdown", breakdown):
            bodies = await _within(asyncio.gather(*(self._status() for _ in range(20))))
            self.assertTrue(started.wait(5))
            more = await _within(asyncio.gather(*(self._status() for _ in range(20))))
            release.set()
            await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(b["breakdown_pending"] for b in bodies + more))

    async def test_a_failing_breakdown_runs_once_per_failure_ttl(self):
        clock = self._clock()
        calls = []

        def failing(dsn):
            calls.append(1)
            raise self.driver.OperationalError(f"canceling statement due to statement timeout on {dsn}")

        with patch.object(backfill_routes, "_status_read_breakdown", failing), \
                self.assertLogs("palace-daemon", level="WARNING") as logs:
            for t in (0.0, 1.0, 10.0, 30.0, 59.0):  # inside the 60 s failure TTL
                clock.t = t
                body = await self._status()
                await _idle("_STATUS_BREAKDOWN")
                self.assertTrue(body["breakdown_pending"])
            self.assertEqual(len(calls), 1)
            clock.t = 60.0  # the failure TTL has run out: one more try
            await self._status()
            await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(len(calls), 2)
        breakdown_lines = [line for line in logs.output if "breakdown refresh failed" in line]
        self.assertEqual(len(breakdown_lines), 2, logs.output)  # once per failure TTL
        self.assertTrue(all(line.endswith("OperationalError") for line in breakdown_lines), breakdown_lines)

    async def test_the_failure_ttl_is_tunable(self):
        clock = self._clock()
        calls = []

        def failing(dsn):
            calls.append(1)
            raise self.driver.OperationalError("timeout")

        env = {"PALACE_BACKFILL_BREAKDOWN_FAILURE_TTL_S": "5"}
        with patch.dict(os.environ, env), patch.object(backfill_routes, "_status_read_breakdown", failing), \
                self.assertLogs("palace-daemon", level="WARNING"):
            for t in (0.0, 4.0, 5.0):
                clock.t = t
                await self._status()
                await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(len(calls), 2)

    async def test_a_success_after_a_failure_brings_the_fields_back(self):
        clock = self._clock()
        self.driver.fail_breakdown = True
        with self.assertLogs("palace-daemon", level="WARNING"):
            first = await self._status()
            await _idle("_STATUS_BREAKDOWN")
        self.driver.fail_breakdown = False
        clock.t = 61.0
        await self._status()  # starts the retry
        await _idle("_STATUS_BREAKDOWN")
        body = await self._status()
        self.assertTrue(first["breakdown_pending"])
        self.assertFalse(body["breakdown_pending"])
        self.assertEqual(body["unprocessed_drawers"], 7)

    async def test_the_scan_has_its_own_statement_timeout(self):
        sqls = []
        real_execute_hook = self.driver.on_execute
        self.driver.on_execute = lambda sql: sqls.append(sql) or real_execute_hook(sql)
        await self._status()
        await _idle("_STATUS_BREAKDOWN")
        with patch.dict(os.environ, {"PALACE_BACKFILL_BREAKDOWN_TIMEOUT_S": "90"}):
            backfill_routes._status_read_breakdown(DSN)
        scans = [sql for sql in sqls if "WITH win" in sql]
        self.assertEqual(len(scans), 2)
        self.assertIn("statement_timeout = '60000ms'", scans[0])
        self.assertIn("statement_timeout = '90000ms'", scans[1])


class TestShutdownCancelsTheBreakdownScan(_Fixture):
    """A scan runs on an executor thread that interpreter exit joins, for up to its 60 s statement timeout:
    the lifespan shutdown must cancel it, or a stop waits past systemd's TimeoutStopSec (30 s)."""

    async def test_a_running_scan_is_cancelled_and_the_stop_returns_well_inside_the_budget(self):
        self.driver.block_breakdown = True
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            first = await self._status()
            self.assertTrue(await asyncio.to_thread(self.driver.scan_started.wait, 5), "the scan never started")
            t0 = time.monotonic()
            stopped = await _within(backfill_routes.stop_breakdown_scans(deadline_s=3.0))
            took = time.monotonic() - t0
            await _idle("_STATUS_BREAKDOWN")
            after = await self._status()  # the cancelled scan is a failure: the negative TTL holds a new one off
            await _idle("_STATUS_BREAKDOWN")
        self.assertTrue(first["breakdown_pending"])
        self.assertTrue(stopped, "a scan was still running at the deadline")
        self.assertLess(took, 2.0, f"the stop took {took:.2f} s")
        self.assertEqual(self.driver.cancels, 1)
        self.assertTrue(after["breakdown_pending"])
        self.assertEqual(self.driver.breakdowns, 1)
        self.assertEqual(self.driver.closes, self.driver.connects)
        self.assertTrue(any("breakdown refresh failed: QueryCanceled" in line for line in logs.output), logs.output)

    async def test_with_nothing_running_the_stop_returns_at_once(self):
        t0 = time.monotonic()
        self.assertTrue(await backfill_routes.stop_breakdown_scans(deadline_s=3.0))
        self.assertLess(time.monotonic() - t0, 0.5)

    async def test_a_finished_scan_is_not_cancelled(self):
        await self._status()
        await _idle("_STATUS_BREAKDOWN")
        self.assertEqual(len(backfill_routes._STATUS_SCANS), 0)
        self.assertEqual(backfill_routes._STATUS_SCANS.cancel_all(), 0)
        self.assertEqual(self.driver.cancels, 0)

    def test_a_cancel_that_raises_or_a_connection_without_cancel_is_a_no_op(self):
        class Closed:
            def cancel(self):
                raise RuntimeError("connection already closed")

        scans = backfill_routes._Scans()
        self.assertTrue(scans.add(Closed()))
        self.assertTrue(scans.add(object()))  # never had a cancel to call
        self.assertEqual(scans.cancel_all(), 0)  # and no exception

    async def test_a_scan_that_connects_after_the_stop_is_refused(self):
        self.assertTrue(await backfill_routes.stop_breakdown_scans(deadline_s=1.0))
        with self.assertRaises(RuntimeError):
            backfill_routes._status_read_breakdown(DSN)
        self.assertEqual(self.driver.breakdowns, 0)
        self.assertEqual(self.driver.closes, self.driver.connects)

    def test_the_lifespan_shutdown_stops_the_scans(self):
        import inspect

        src = inspect.getsource(main.lifespan)
        self.assertIn("stop_breakdown_scans()", src.split("    yield\n", 1)[1])


class TestAFailureNobodyWaitsForIsConsumedAndRedacted(_Fixture):
    """A cold read whose only caller went away (a dropped client), then fails quoting the DSN.

    The failure must be logged, redacted, by the daemon; nothing may reach asyncio's own reporting
    ("exception was never retrieved", or 3.14's "exception in shielded future"), which prints raw text.
    """

    delay = 0.4

    async def test_the_password_reaches_no_log_and_no_exception_handler(self):
        loop = asyncio.get_running_loop()
        handled = []
        loop.set_exception_handler(lambda _loop, ctx: handled.append(ctx))
        records = []

        class Keep(logging.Handler):
            def emit(self, record):
                records.append(record)

        keep = Keep(level=logging.DEBUG)
        root = logging.getLogger()
        root.addHandler(keep)
        try:
            self.driver.fail = self.driver.OperationalError(f"connection to {DSN} failed")
            caller = asyncio.create_task(self._status())
            await asyncio.sleep(0.1)
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)
            await asyncio.sleep(1.0)  # the read fails with nobody waiting
            _reset_caches()  # drop every reference the daemon kept
            gc.collect()
            await asyncio.sleep(0.05)
        finally:
            root.removeHandler(keep)
            loop.set_exception_handler(None)

        def text(record):
            out = record.getMessage()
            if record.exc_info:
                out += logging.Formatter().formatException(record.exc_info)
            return out

        everything = [text(r) for r in records] + [repr(c.get("message")) + repr(c.get("exception")) for c in handled]
        for line in everything:
            self.assertNotIn(PASSWORD, line)
        self.assertEqual(handled, [], "a failure reached asyncio's exception handler")
        failures = [text(r) for r in records if r.name == "palace-daemon" and "failed" in r.getMessage()]
        self.assertTrue(failures, "the failed read was never reported by the daemon")


if __name__ == "__main__":
    unittest.main()
