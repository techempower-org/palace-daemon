"""bg_cache: configuration parsing, single flight, freshness, bounds and failure handling."""

import asyncio
import os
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

    async def test_stale_then_expired(self):
        cache = bg_cache.TtlCache("t")
        await cache.get("k", lambda: self._read(1), ttl=0.3)
        await asyncio.sleep(0.6)  # 2 x TTL: stale, served at once
        value, age = await cache.get("k", lambda: self._read(2, delay=0.5), ttl=0.3)
        self.assertEqual(value, 1)
        self.assertGreaterEqual(age, 0.6)
        while cache.in_flight():
            await asyncio.sleep(0.02)
        cache._entries["k"] = (time.monotonic() - 5, 2)  # past 3 x TTL
        value, _ = await cache.get("k", lambda: self._read(3), ttl=0.3)
        self.assertEqual(value, 3)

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


class TestSingleFlight(unittest.IsolatedAsyncioTestCase):
    async def test_a_burst_shares_one_run_and_the_task_is_dropped(self):
        calls = []

        def work():
            calls.append(1)
            time.sleep(0.1)
            return 5

        flight = bg_cache.SingleFlight("t")
        results = await asyncio.gather(*(flight.run("k", work) for _ in range(10)))
        self.assertEqual(results, [5] * 10)
        self.assertEqual(len(calls), 1)
        self.assertEqual(flight.in_flight(), 0)


if __name__ == "__main__":
    unittest.main()
