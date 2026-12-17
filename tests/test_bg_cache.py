"""bg_cache: configuration parsing, single flight, freshness, bounds and failure handling."""

import asyncio
import os
import secrets
import time
import unittest
from unittest.mock import patch

import bg_cache


class TestEnvParsing(unittest.TestCase):
    def test_env_seconds_accepts_only_finite_non_negative_numbers(self):
        cases = {"": 30.0, "abc": 30.0, "nan": 30.0, "inf": 30.0, "-inf": 30.0, "-5": 30.0,
                 "0": 0.0, "12.5": 12.5, " 7 ": 7.0}
        for raw, want in cases.items():
            with patch.dict(os.environ, {"X_TTL": raw}):
                self.assertEqual(bg_cache.env_seconds("X_TTL", 30.0), want, raw)

    def test_env_int_clamps_and_rejects_unreadable_values(self):
        cases = {"": 2, "abc": 2, "nan": 2, "inf": 2, "2.5": 2, "-3": 1, "0": 1, "9": 8, "1000": 8, "4": 4, "4.0": 4}
        for raw, want in cases.items():
            with patch.dict(os.environ, {"X_N": raw}):
                self.assertEqual(bg_cache.env_int("X_N", 2, 1, 8), want, raw)


class _Clock:
    """bg_cache's clock, moved by hand: freshness boundaries are decided by it, not by real sleeps."""

    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


async def _settled(cache, timeout=5.0):
    # A real-clock bound (bg_cache's clock may be the hand-moved one): a regression fails, never hangs.
    deadline = time.monotonic() + timeout
    while cache.in_flight():
        if time.monotonic() > deadline:
            raise AssertionError(f"{cache.in_flight()} reads still in flight after {timeout} s")
        await asyncio.sleep(0)


def _within(aw, timeout=10.0):
    return asyncio.wait_for(aw, timeout)


class TestTtlCache(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reads = 0

    async def _read(self, value=1, delay=0.0, fail=None):
        self.reads += 1
        await asyncio.sleep(delay)
        if fail is not None:
            raise fail
        return value

    async def test_lru_bound_and_no_finished_task_kept(self):
        cache = bg_cache.TtlCache("t", max_keys=4)
        for i in range(10):
            await cache.get(i, lambda: self._read(i), ttl=60)
        self.assertEqual(len(cache), 4)
        self.assertEqual(cache.in_flight(), 0)

    async def test_freshness_boundaries_on_a_controlled_clock(self):
        clock = _Clock()
        cache = bg_cache.TtlCache("t")
        with patch.object(bg_cache, "_now", clock), self.assertLogs("palace-daemon", level="WARNING"):
            await cache.get("k", lambda: self._read(1), ttl=10)  # read at t0
            clock.t = 9.999  # just inside the TTL: fresh, nothing read
            self.assertEqual(await cache.get("k", lambda: self._read(fail=RuntimeError("x")), ttl=10), (1, 9.999))
            self.assertEqual(self.reads, 1)
            clock.t = 10.0  # one TTL: stale, served at once, one refresh behind it (it fails)
            value, age = await cache.get("k", lambda: self._read(fail=RuntimeError("x")), ttl=10)
            self.assertEqual((value, age), (1, 10.0))
            await _settled(cache)
            self.assertEqual(self.reads, 2)
            clock.t = 29.999  # just inside 3 x TTL: still served
            value, age = await cache.get("k", lambda: self._read(fail=RuntimeError("x")), ttl=10)
            self.assertEqual((value, age), (1, 29.999))
            await _settled(cache)
            clock.t = 30.0  # 3 x TTL: the caller waits for the read and gets its failure
            with self.assertRaises(RuntimeError):
                await cache.get("k", lambda: self._read(fail=RuntimeError("x")), ttl=10)
            value, age = await cache.get("k", lambda: self._read(4), ttl=10)
            self.assertEqual((value, age), (4, 0.0))

    async def test_a_cancelled_caller_leaves_the_read_running_and_its_failure_is_consumed(self):
        cache = bg_cache.TtlCache("t")
        handled = []
        asyncio.get_running_loop().set_exception_handler(lambda _l, ctx: handled.append(ctx))
        try:
            caller = asyncio.create_task(cache.get("k", lambda: self._read(delay=0.3, fail=RuntimeError("x")), ttl=60))
            await asyncio.sleep(0.05)
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)
            with self.assertLogs("palace-daemon", level="WARNING") as logs:
                await asyncio.sleep(0.5)
        finally:
            asyncio.get_running_loop().set_exception_handler(None)
        self.assertEqual(self.reads, 1)
        self.assertEqual(handled, [])
        self.assertIn("t failed: RuntimeError", "\n".join(logs.output))

    async def test_the_redactor_decides_what_is_logged(self):
        cache = bg_cache.TtlCache("t", redact=lambda key, exc: "[REDACTED]")
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            with self.assertRaises(RuntimeError):
                await cache.get("k", lambda: self._read(fail=RuntimeError("secret-text")), ttl=60)
        self.assertNotIn("secret-text", "\n".join(logs.output))

    async def test_a_redactor_that_fails_logs_the_class_only(self):
        def broken(key, exc):
            raise ValueError("nope")

        cache = bg_cache.TtlCache("t", redact=broken)
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            with self.assertRaises(RuntimeError):
                await cache.get("k", lambda: self._read(fail=RuntimeError("secret-text")), ttl=60)
        self.assertNotIn("secret-text", "\n".join(logs.output))
        self.assertIn("RuntimeError", "\n".join(logs.output))


class TestAdmission(unittest.IsolatedAsyncioTestCase):
    """Reads in flight are bounded across keys (MAX_ACTIVE), not only the values kept (MAX_KEYS)."""

    async def asyncSetUp(self):
        self.gate = asyncio.Event()
        self.reads = {}

    async def _blocked(self, key, value=1):
        self.reads[key] = self.reads.get(key, 0) + 1
        await self.gate.wait()
        return value

    async def test_concurrent_distinct_key_refreshes_are_capped(self):
        cache = bg_cache.TtlCache("t")
        calls = [asyncio.create_task(cache.get(k, lambda k=k: self._blocked(k), ttl=60)) for k in range(20)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(cache.in_flight(), 8)
        self.assertEqual(len(self.reads), 8)
        self.assertEqual(bg_cache.MAX_ACTIVE, 8)
        self.gate.set()
        results = await _within(asyncio.gather(*calls, return_exceptions=True))
        busy = [r for r in results if isinstance(r, bg_cache.Busy)]
        self.assertEqual((len(busy), len(results) - len(busy)), (12, 8))
        self.assertEqual(cache.in_flight(), 0)
        # Room again once they finish.
        self.assertEqual((await cache.get("late", lambda: self._blocked("late", 5), ttl=60))[0], 5)

    async def test_a_running_read_is_never_evicted_and_a_second_caller_joins_it(self):
        cache = bg_cache.TtlCache("t", max_keys=2)
        calls = [asyncio.create_task(cache.get(k, lambda k=k: self._blocked(k), ttl=60)) for k in range(5)]
        await asyncio.sleep(0)
        again = asyncio.create_task(cache.get(0, lambda: self._blocked(0), ttl=60))
        await asyncio.sleep(0)
        self.assertEqual(cache.in_flight(), 5)  # past max_keys: running reads are all still held
        self.gate.set()
        await _within(asyncio.gather(*calls, again))
        self.assertEqual(self.reads, {k: 1 for k in range(5)})
        self.assertEqual(len(cache), 2)

    async def test_with_the_cap_full_a_stale_value_is_served_and_an_expired_one_refused(self):
        clock = _Clock()
        cache = bg_cache.TtlCache("t")
        with patch.object(bg_cache, "_now", clock):
            self.gate.set()
            await cache.get("a", lambda: self._blocked("a", 7), ttl=10)
            self.gate.clear()
            calls = [asyncio.create_task(cache.get(k, lambda k=k: self._blocked(k), ttl=60)) for k in range(8)]
            await asyncio.sleep(0)
            self.assertEqual(cache.in_flight(), 8)
            clock.t = 15.0  # stale
            self.assertEqual(await cache.get("a", lambda: self._blocked("a"), ttl=10), (7, 15))
            self.assertEqual(self.reads["a"], 1)  # no refresh started past the cap
            clock.t = 30.0  # 3 x TTL: nothing young enough to serve
            with self.assertRaises(bg_cache.Busy):
                # Bounded: without the cap this call would join a read that waits on the gate.
                await asyncio.wait_for(cache.get("a", lambda: self._blocked("a"), ttl=10), timeout=2)
            self.gate.set()
            await _within(asyncio.gather(*calls))

    async def test_failure_logging_stays_redacted_through_lru_churn(self):
        secret = "FAKE-" + secrets.token_hex(8)
        cache = bg_cache.TtlCache("t", redact=lambda key, exc: str(exc).replace(secret, "[REDACTED]"), max_keys=4)
        plain = bg_cache.TtlCache("p", max_keys=4)  # the default redactor: the class only

        async def fail(key):
            raise RuntimeError(f"connect to {key} failed: password {secret}")

        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            for c in (cache, plain):
                for key in [*range(10), 0, 9]:  # 0 was pushed out of the failure log; 9 was not
                    with self.assertRaises(RuntimeError):
                        await c.get(key, lambda key=key: fail(key), ttl=60)
        lines = logs.output
        self.assertEqual(len(lines), 22)  # 10 keys + key 0 again, per cache; key 9 is inside its interval
        self.assertTrue(all(secret not in line for line in lines))
        self.assertTrue(all("[REDACTED]" in line for line in lines if ":t failed" in line))
        self.assertTrue(all(line.endswith("p failed: RuntimeError") for line in lines if ":p failed" in line))


class TestReportOnceAndAdmission(unittest.TestCase):
    def test_one_exception_object_is_reported_once(self):
        once = bg_cache.ReportOnce(keep=2)
        a, b, c = RuntimeError("a"), RuntimeError("b"), RuntimeError("c")
        self.assertEqual([once.first(a), once.first(a), once.first(b), once.first(c)], [True, False, True, True])
        self.assertTrue(once.first(a))  # pushed out by b and c

    def test_admission_refuses_past_its_limit_until_a_slot_is_left(self):
        gate = bg_cache.Admission(2)
        self.assertEqual([gate.try_enter(), gate.try_enter(), gate.try_enter()], [True, True, False])
        gate.leave()
        self.assertTrue(gate.try_enter())
        self.assertEqual(gate.admitted(), 2)


class TestSingleFlight(unittest.IsolatedAsyncioTestCase):
    async def test_a_burst_shares_one_run_and_the_task_is_dropped(self):
        calls = []

        def work():
            calls.append(1)
            time.sleep(0.1)
            return 5

        flight = bg_cache.SingleFlight("t")
        results = await _within(asyncio.gather(*(flight.run("k", work) for _ in range(10))))
        self.assertEqual(results, [5] * 10)
        self.assertEqual(len(calls), 1)
        self.assertEqual(flight.in_flight(), 0)


if __name__ == "__main__":
    unittest.main()
