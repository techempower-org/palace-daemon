"""The drain rests after a long mine, so back-to-back pieces cannot starve other readers.

2026-12-24 00:26 the palace-mine-lag check's drawer lookup (1.0 s between pieces) ran
past its 20 s statement timeout while the drain mined big transcripts in pieces back to
back (about 30 pieces an hour after a restart, against 10-13 the day before). The mine
children already run at idle I/O priority, but the blocks are read by postgres, which
that priority does not govern. So the drain now rests after a mine of at least
_DRAIN_COOLDOWN_MIN_MINE_S seconds, for ratio x the mine's own time (at most
_DRAIN_COOLDOWN_MAX_S), before it takes its next entry. The rest is taken without the
mine semaphore, so a live /mine never waits on it, and before the entry is popped and
its floors are checked. Fixtures are fake files and a fake miner.
"""

import asyncio
import contextlib
import json
import math
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main


class TestCooldownSeconds(unittest.TestCase):
    def test_a_long_mine_earns_a_rest_as_long_as_itself(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_cooldown_s(30.0), 30.0)

    def test_a_short_mine_earns_no_rest(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_cooldown_s(main._DRAIN_COOLDOWN_MIN_MINE_S - 0.1), 0.0)
            self.assertEqual(main._drain_cooldown_s(0.0), 0.0)

    def test_the_rest_is_capped(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_cooldown_s(3600.0), main._DRAIN_COOLDOWN_MAX_S)

    def test_the_ratio_scales_the_rest_and_zero_turns_it_off(self):
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0.5"}):
            self.assertEqual(main._drain_cooldown_s(40.0), 20.0)
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0"}):
            self.assertEqual(main._drain_cooldown_s(40.0), 0.0)

    def test_bad_ratios_fall_back_to_the_default(self):
        for raw in ("-1", "lots", "", "inf", "nan", "5"):
            with self.subTest(raw=raw), patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": raw}):
                self.assertEqual(main._drain_cooldown_s(30.0), 30.0)

    def test_a_negative_or_nonfinite_mine_time_earns_no_rest(self):
        with patch.dict(os.environ, {}, clear=True):
            for t in (-5.0, float("nan"), float("inf")):
                with self.subTest(t=t):
                    self.assertEqual(main._drain_cooldown_s(t), 0.0)


def B(n, reset="2026-12-01 00:00:00+00"):
    """A counter read as the drain takes it: (blks_read, stats_reset)."""
    return (n, reset)


class TestBurstCooldownSeconds(unittest.TestCase):
    """The rest keyed to the blocks a piece's window read above the quiet rate (Sen 2026-12-24 06:33 and
    08:17, Flow 8846ed23)."""

    def test_a_600k_block_burst_in_5_s_earns_its_excess_over_the_quiet_rate(self):
        """Sen 08:17's red pair, first half: 600k blocks in 5 s, 25k of them allowed: (600k - 25k) / 10k = 57.5 s."""
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_burst_cooldown_s(B(1_000), B(601_000), 5.0), 57.5)

    def test_510k_blocks_spread_over_300_s_earn_no_rest(self):
        """Sen 08:17's red pair, second half: the 879 MiB piece of read-back #1 read about 510k blocks over a long
        window at a quiet rate (1.7k/s) and no lookup slowed; a rule on the total would rest it 51 s."""
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(510_000), 300.0), 0.0)

    def test_only_the_blocks_above_the_quiet_rate_count(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(1_000_000), 100.0), 50.0)  # 500k allowed
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(1_000_000), 200.0), 0.0)  # all of it allowed

    def test_the_window_counts_the_wait_before_the_read_after(self):
        """The counter spans the mine and the wait until the read after: that wait earns its allowance too."""
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(600_000), 5.0, 25.0), 47.5)

    def test_a_quiet_window_earns_no_rest_however_long_the_mine(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(50_000), 3600.0), 0.0)

    def test_the_floor(self):
        """An excess under _DRAIN_BURST_MIN_BLOCKS earns nothing; at it, its 10 s."""
        allowed = int(main._DRAIN_BURST_QUIET_BLOCKS_PER_S)  # one second's worth
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(main._DRAIN_BURST_MIN_BLOCKS + allowed - 1), 1.0), 0.0)
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(main._DRAIN_BURST_MIN_BLOCKS + allowed), 1.0), 10.0)

    def test_the_rest_is_capped(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(50_000_000), 1.0), main._DRAIN_COOLDOWN_MAX_S)

    def test_the_ratio_scales_it_and_zero_turns_it_off(self):
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0.5"}):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(600_000), 5.0), 28.75)
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0"}):
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(600_000), 5.0), 0.0)

    def test_an_unmeasured_window_falls_back_to_the_wall_time_rule(self):
        cases = {
            "before unread": (None, B(600_000)),
            "after unread": (B(0), None),
            "both unread": (None, None),
            "not a number": (("0", "r"), B(600_000)),
            "a bool": ((True, "r"), B(600_000)),
            "a bare int": (0, 600_000),
            "backwards": (B(700_000), B(600_000)),
            # xreview r1 #7 on #445: a reset followed by enough reads would look like a plain delta
            "a stats reset between": (B(0, "2026-12-01 00:00:00+00"), B(600_000, "2026-12-24 08:00:00+00")),
        }
        with patch.dict(os.environ, {}, clear=True):
            for why, (before, after) in cases.items():
                with self.subTest(why):
                    self.assertEqual(main._drain_burst_cooldown_s(before, after, 30.0), 30.0)

    def test_a_window_that_cannot_be_the_counters_falls_back_to_the_wall_time_rule(self):
        cases = {"NaN": float("nan"), "infinite": float("inf"), "shorter than the mine": 29.0,
                 "negative": -1.0, "a bool": True, "a string": "40"}
        with patch.dict(os.environ, {}, clear=True):
            for why, window in cases.items():
                with self.subTest(why):
                    self.assertEqual(main._drain_burst_cooldown_s(B(0), B(600_000), 30.0, window), 30.0)
            # a bool is not a number of seconds even where True (1) would pass as long enough: the wall-time
            # rule's answer for a 0.5 s mine (none), not 59.5 s
            self.assertEqual(main._drain_burst_cooldown_s(B(0), B(600_000), 0.5, True), 0.0)

    def test_a_non_finite_mine_time_is_the_wall_time_rule_with_or_without_a_window(self):
        """Flow 04810b9a (xreview r3 #3 on #445): NaN, +inf and -inf mine times earn the wall-time rule's answer
        (no rest: nothing measurable), a finite one, whatever the window and counters say."""
        with patch.dict(os.environ, {}, clear=True):
            for why, mine in {"NaN": float("nan"), "+inf": float("inf"), "-inf": float("-inf")}.items():
                for window in (None, 50.0, float("inf")):
                    with self.subTest(mine=why, window=window):
                        got = main._drain_burst_cooldown_s(B(0), B(600_000), mine, window)
                        self.assertEqual(got, 0.0)
                        self.assertTrue(math.isfinite(got))


class TestBlksRead(unittest.IsolatedAsyncioTestCase):
    """The drain's read of pg_stat_database: (blks_read, stats_reset), or None and the wall-time rest."""

    def tearDown(self):
        main._drain_blks_running = None

    def _fake_psycopg2(self, row=None, error=None):
        import types

        cur = MagicMock()
        cur.fetchone.return_value = row
        cur.__enter__ = lambda s: cur
        cur.__exit__ = lambda s, *a: False
        conn = MagicMock()
        conn.cursor.return_value = cur
        mod = types.ModuleType("psycopg2")

        def connect(dsn, connect_timeout=None):
            if error is not None:
                raise error
            self.connected = (dsn, connect_timeout)
            return conn

        mod.connect = connect
        return mod, conn, cur

    def test_it_reads_the_database_counter_and_its_reset_time(self):
        import sys

        mod, conn, cur = self._fake_psycopg2(row=(123_456, "2026-12-01 00:00:00+00"))
        with patch.dict(sys.modules, {"psycopg2": mod}), patch.object(main, "_postgres_dsn", return_value="dbname=x"):
            self.assertEqual(main._drain_blks_read_sync(), (123_456, "2026-12-01 00:00:00+00"))
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        self.assertIn(main._DRAIN_BLKS_READ_SQL, sqls)
        self.assertIn("stats_reset", main._DRAIN_BLKS_READ_SQL)
        self.assertTrue(any("statement_timeout" in q for q in sqls), sqls)
        self.assertLessEqual(self.connected[1], 3)
        conn.close.assert_called_once()

    def test_no_dsn_or_no_row_reads_nothing(self):
        import sys

        with patch.object(main, "_postgres_dsn", return_value=None):
            self.assertIsNone(main._drain_blks_read_sync())
        mod, _, _ = self._fake_psycopg2(row=None)
        with patch.dict(sys.modules, {"psycopg2": mod}), patch.object(main, "_postgres_dsn", return_value="dbname=x"):
            self.assertIsNone(main._drain_blks_read_sync())

    def test_a_connect_error_is_none_and_its_text_is_not_logged(self):
        import sys

        secret = "postgresql://palace:hunter2@db/x"
        mod, _, _ = self._fake_psycopg2(error=RuntimeError(f"could not connect to {secret}"))
        with patch.dict(sys.modules, {"psycopg2": mod}), patch.object(main, "_postgres_dsn", return_value=secret), \
                self.assertLogs(main._log, level="DEBUG") as logs:
            self.assertIsNone(main._drain_blks_read_sync())
        self.assertFalse(any("hunter2" in ln for ln in logs.output), logs.output)
        # the class only: none of the error's own text reaches the log (the log redactor masks a DSN URL's
        # password, so the line above alone would pass a logged exception text that is not a URL)
        self.assertFalse(any("could not connect" in ln for ln in logs.output), logs.output)
        self.assertTrue(any("RuntimeError" in ln for ln in logs.output), logs.output)

    def test_an_error_from_the_dsn_lookup_is_none_and_logged_by_class_only(self):
        """xreview r1 #4 on #445: the DSN lookup sits inside the class-only handler too."""
        with patch.object(main, "_postgres_dsn", side_effect=ValueError("bad dsn password=hunter2")), \
                self.assertLogs(main._log, level="DEBUG") as logs:
            self.assertIsNone(main._drain_blks_read_sync())
        self.assertFalse(any("bad dsn" in ln for ln in logs.output), logs.output)
        self.assertTrue(any("ValueError" in ln for ln in logs.output), logs.output)

    async def test_it_delivers_the_threads_answer(self):
        with patch.object(main, "_drain_blks_read_sync", return_value=B(7)):
            self.assertEqual(await main._drain_blks_read(), B(7))

    async def test_a_read_that_hangs_is_none_and_does_not_block_the_loop(self):
        import time as t

        with patch.object(main, "_DRAIN_BLKS_READ_TIMEOUT_S", 0.2), \
                patch.object(main, "_drain_blks_read_sync", side_effect=lambda: t.sleep(1.0) or B(5)):
            started = t.monotonic()
            self.assertIsNone(await main._drain_blks_read())
            self.assertLess(t.monotonic() - started, 0.9)

    async def test_while_a_read_still_runs_no_second_thread_starts(self):
        """xreview r1 #1 on #445: a timeout ends the wait, not the thread; at most one read thread exists, and a
        read asked for meanwhile is unmeasured at once. Once that thread ends, reads work again."""
        import threading
        import time as t

        release = threading.Event()
        calls = []

        def slow():
            calls.append(1)
            release.wait(5)
            return B(5)

        with patch.object(main, "_DRAIN_BLKS_READ_TIMEOUT_S", 0.1), \
                patch.object(main, "_drain_blks_read_sync", side_effect=slow):
            self.assertIsNone(await main._drain_blks_read())
            started = t.monotonic()
            self.assertIsNone(await main._drain_blks_read())
            self.assertLess(t.monotonic() - started, 0.05)
            self.assertEqual(len(calls), 1)
            release.set()
            for _ in range(100):
                if main._drain_blks_running.is_set():
                    break
                await asyncio.sleep(0.01)
        with patch.object(main, "_drain_blks_read_sync", return_value=B(9)):
            self.assertEqual(await main._drain_blks_read(), B(9))

    async def test_the_read_thread_is_a_daemon(self):
        import threading

        seen = []
        with patch.object(main, "_drain_blks_read_sync",
                          side_effect=lambda: seen.append(threading.current_thread().daemon) or B(1)):
            await main._drain_blks_read()
        self.assertEqual(seen, [True])


    async def test_a_thread_that_cannot_start_is_an_unmeasured_read(self):
        """CodeRabbit 5048199950 on #445: Thread.start() raising (no threads left) is a None read, not an
        exception out of the drain, and leaves no marker that never fires (the next read runs)."""
        import threading

        with patch.object(main, "_drain_blks_read_sync", return_value=B(3)), \
                patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            self.assertIsNone(await main._drain_blks_read())
        with patch.object(main, "_drain_blks_read_sync", return_value=B(4)):
            self.assertEqual(await main._drain_blks_read(), B(4))

    async def test_a_cancelled_waiter_leaves_the_thread_running_and_the_next_read_unmeasured(self):
        """Flow 8b43a74e (xreview r2 #4 on #445): cancelling the await (a shutdown) ends the wait, not the thread,
        so a read asked for meanwhile is unmeasured and starts no second thread; reads work once it ends."""
        import threading

        release, started, calls = threading.Event(), threading.Event(), []

        def slow():
            calls.append(1)
            started.set()
            release.wait(5)
            return B(5)

        with patch.object(main, "_drain_blks_read_sync", side_effect=slow):
            task = asyncio.ensure_future(main._drain_blks_read())
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(started.is_set())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(main._drain_blks_running.is_set())
            self.assertIsNone(await main._drain_blks_read())
            self.assertEqual(len(calls), 1)
            release.set()
            for _ in range(200):
                if main._drain_blks_running.is_set():
                    break
                await asyncio.sleep(0.01)
        with patch.object(main, "_drain_blks_read_sync", return_value=B(9)):
            self.assertEqual(await main._drain_blks_read(), B(9))

    async def test_a_thread_that_ends_after_the_loop_closed_ends_quietly(self):
        """Flow 8b43a74e: the hand-off to a loop that closed meanwhile (call_soon_threadsafe raising RuntimeError)
        is swallowed: the thread ends, its marker is set, and no thread exception is reported."""
        import threading

        real_loop = asyncio.get_running_loop()

        class ClosedLoop:
            def create_future(self):
                return real_loop.create_future()

            def call_soon_threadsafe(self, *a, **k):
                raise RuntimeError("Event loop is closed")

        errors = []
        old_hook = threading.excepthook
        threading.excepthook = lambda args: errors.append(args.exc_value)
        try:
            with patch.object(main, "_drain_blks_read_sync", return_value=B(3)), \
                    patch.object(asyncio, "get_running_loop", return_value=ClosedLoop()), \
                    patch.object(main, "_DRAIN_BLKS_READ_TIMEOUT_S", 0.2):
                self.assertIsNone(await main._drain_blks_read())
            for _ in range(500):  # the marker is set before the hand-off: wait for the thread itself
                if main._drain_blks_running.is_set() and not any(
                        t.name == "drain-blks-read" and t.is_alive() for t in threading.enumerate()):
                    break
                await asyncio.sleep(0.01)
            alive = [t for t in threading.enumerate() if t.name == "drain-blks-read" and t.is_alive()]
        finally:
            threading.excepthook = old_hook
        self.assertEqual(alive, [], "the read thread did not end")
        self.assertTrue(main._drain_blks_running.is_set())
        self.assertEqual(errors, [])


class TestLinesNotOnDisk(unittest.TestCase):
    """Flow 1ff03802: the cancel path quarantines only what .processing does not hold."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = os.path.join(self.tmp.name, "q.jsonl.processing")

    def test_lines_the_file_holds_are_left_to_recovery(self):
        with open(self.proc, "w") as f:
            f.write("bad one\n{\"payload\": {}}\n")
        self.assertEqual(main._drain_lines_not_on_disk(self.proc, ["bad one\n", "bad two\n"]), ["bad two\n"])

    def test_a_line_without_its_newline_still_matches(self):
        with open(self.proc, "w") as f:
            f.write("bad one")
        self.assertEqual(main._drain_lines_not_on_disk(self.proc, ["bad one\n"]), [])

    def test_a_file_that_cannot_be_read_keeps_every_line(self):
        self.assertEqual(main._drain_lines_not_on_disk(self.proc, ["bad one\n"]), ["bad one\n"])

    def test_a_file_that_cannot_be_decoded_keeps_every_line(self):
        """xreview r2 on #441: a decode error is a file that cannot be read too; raised, the cancel handler would
        log it and skip both writes, losing what only memory holds."""
        with open(self.proc, "wb") as f:
            f.write(b"bad one\n\xff\xfe not utf-8\n")
        self.assertEqual(main._drain_lines_not_on_disk(self.proc, ["bad one\n"]), ["bad one\n"])


class TestDrainRests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self.srcs = []
        for i in range(2):
            p = os.path.join(self.tmp.name, f"s{i}.jsonl")
            with open(p, "wb") as f:
                f.write(b'{"type":"user"}\n' * 10)
            self.srcs.append(p)
        self.events = []  # ("spawn", src) and ("sleep", seconds, sem_locked), in order
        self.clock = [1000.0]
        self.mine_seconds = 30.0
        # pg_stat_database.blks_read as the drain reads it: None = unmeasured (the wall-time rest
        # applies, which the tests above this class's burst tests pin); a number = the counter, which
        # each mine raises by piece_blocks. order is one stream of reads (with _mine_sem held or not),
        # spawns and mine ends.
        self.blks = None
        self.piece_blocks = 0
        self.read_latency = 0.0  # each counter read takes this long (the clock moves during it)
        self.order = []
        self._patches = [
            patch.dict(os.environ, {}, clear=False),
            patch.object(main, "_pending_mines_path", return_value=self.queue),
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_mineable_path_problem", return_value=None),
            patch.object(main, "_LOCK_REQUEUE_DELAY_S", 0),
            patch.object(main, "_drain_cooldown_until", 0.0),
            patch.object(main, "_drain_burst_pending", None, create=True),
            patch.object(main, "_drain_now", side_effect=lambda: self.clock[0]),
            # create=True: on a main.py without the reader the burst tests fail on what the drain does, not here
            patch.object(main, "_drain_blks_read", side_effect=self._blks_read, create=True),
        ]
        for p in self._patches:
            p.start()
        os.environ.pop("MEMPALACE_DRAIN_COOLDOWN_RATIO", None)  # after patch.dict started: it is restored

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    async def _spawn(self, *args, **kwargs):
        self.events.append(("spawn", args[list(args).index("mine") + 1]))
        self.order.append("spawn")
        phase = (kwargs.get("env") or {}).get(main._MINE_PHASE_ENV)
        if phase:
            with open(phase, "w") as f:
                json.dump({"phase": "done", "since": time.time(), "drawers_filed": 1}, f)
        proc = MagicMock()

        async def communicate(*a, **k):
            self.clock[0] += self.mine_seconds  # the mine takes this long
            if self.blks is not None:
                self.blks += self.piece_blocks  # and its window reads this many blocks
            self.order.append("mined")
            return (b"", b"")

        proc.communicate = communicate
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        proc.pid = 4242
        return proc

    async def _blks_read(self):
        self.order.append("read in slot" if main._mine_sem.locked() else "read")
        self.clock[0] += self.read_latency
        return None if self.blks is None else B(self.blks)

    async def _rest(self, seconds):
        self.events.append(("sleep", seconds, main._mine_sem.locked()))
        self.clock[0] += seconds

    async def _drain(self, srcs=None):
        for s in (self.srcs if srcs is None else srcs):
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=self._rest):
            await main._drain_pending_mines()

    def _spawned(self):
        return [e[1] for e in self.events if e[0] == "spawn"]

    async def test_the_drain_rests_between_two_long_mines(self):
        await self._drain()
        self.assertEqual(sorted(self._spawned()), sorted(self.srcs))
        kinds = [e[0] for e in self.events]
        self.assertEqual(kinds, ["spawn", "sleep", "spawn"], self.events)
        self.assertAlmostEqual(self.events[1][1], 30.0)

    async def test_a_burst_piece_is_followed_by_a_rest(self):
        """Sen 06:33 (8846ed23): a piece whose window read +600k blocks rests, though it ran only 5 s (under the
        wall-time rule's 10 s floor, which would give none)."""
        self.blks, self.piece_blocks, self.mine_seconds = 5_000_000, 600_000, 5.0
        await self._drain()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep", "spawn"], self.events)
        self.assertAlmostEqual(self.events[1][1], 57.5)  # (600k - 5 s x 5k) / 10k

    async def test_a_big_quiet_piece_is_not_followed_by_a_rest(self):
        """The other half (Sen 08:17): a 300 s piece whose window read 510k blocks evenly earns no rest (the
        wall-time rule gave 120 s, a rule on the total 51 s)."""
        self.blks, self.piece_blocks, self.mine_seconds = 5_000_000, 510_000, 300.0
        await self._drain()
        self.assertEqual([e[0] for e in self.events], ["spawn", "spawn"], self.events)

    async def test_an_unread_counter_falls_back_to_the_wall_time_rest(self):
        self.blks, self.mine_seconds = None, 30.0
        await self._drain()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep", "spawn"], self.events)
        self.assertAlmostEqual(self.events[1][1], 30.0)

    async def test_the_counter_is_read_in_the_slot_before_the_spawn_and_after_the_mine_outside_it(self):
        self.blks, self.piece_blocks = 1_000, 0
        await self._drain()
        self.assertEqual(self.order, ["read in slot", "spawn", "mined", "read", "read in slot", "spawn", "mined", "read"],
                         self.order)

    async def test_a_wait_for_the_slot_does_not_count_as_the_mines_window(self):
        """Another mine's burst while the drain waits for _mine_sem is not this piece's: no rest for a quiet piece."""
        self.blks, self.piece_blocks, self.mine_seconds = 1_000, 0, 5.0
        await main._enqueue_pending_mine({"dir": self.srcs[0], "wing": "w", "mode": "convos"})
        await main._enqueue_pending_mine({"dir": self.srcs[1], "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=self._rest):
            await main._mine_sem.acquire()
            try:
                task = asyncio.ensure_future(main._drain_pending_mines())
                for _ in range(20):
                    await asyncio.sleep(0)
                self.assertEqual(self.order, [], "the drain spawned while the slot was held")
                self.blks += 600_000  # a live /mine's burst, read while the drain waited
            finally:
                main._mine_sem.release()
            await task
        self.assertEqual([e[0] for e in self.events], ["spawn", "spawn"], self.events)

    async def test_a_cancel_during_the_read_after_keeps_the_piece_owed_and_the_next_entry(self):
        """xreview r1 #2 on #445: the read after a mine is taken where a cancel is handled, so a partial first mine's
        next piece (only memory holds it) and the entry not yet run both survive a cancel there."""
        self.blks, self.piece_blocks = 1_000, 0
        reads = iter([B(1_000)])

        async def read_then_cancel():
            self.order.append("read")
            try:
                return next(reads)
            except StopIteration:
                raise asyncio.CancelledError from None

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        partial = iter([1])
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch.object(main, "_drain_blks_read", side_effect=read_then_cancel), \
                patch.object(main, "_drain_rest", side_effect=self._rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual(self.order, ["read", "spawn", "mined", "read"], self.order)
        mined = self._spawned()[0]
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        with open(self.queue) as f:
            queued = [json.loads(ln) for ln in f if ln.strip()]
        owed = [q for q in queued if q["payload"]["dir"] == mined]
        self.assertEqual(len(owed), 1, queued)
        self.assertEqual(owed[0].get("pieces"), 1, queued)
        self.assertIn(self._spawned_dirs_missing(), [q["payload"]["dir"] for q in queued])
        # and the wall-time rest the mine's end set still stands
        self.assertAlmostEqual(main._drain_cooldown_until, 1000.0 + 30.0 + 30.0)

    async def test_the_pass_end_settles_the_last_mines_rest(self):
        """One burst piece, nothing after it: the pass reads the counter once everything is on disk, and the next
        pass owes the burst rest (57.5 s), not the wall-time one."""
        self.blks, self.piece_blocks, self.mine_seconds = 1_000, 600_000, 5.0
        await self._drain(self.srcs[:1])
        self.assertEqual(self.order, ["read in slot", "spawn", "mined", "read"], self.order)
        self.assertFalse(os.path.exists(self.queue + ".processing"))
        self.clock[0] += 5.0
        await self._drain(self.srcs[1:])
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep", "spawn"], self.events)
        self.assertAlmostEqual(self.events[1][1], 52.5)

    async def test_the_settle_counts_the_wait_since_the_mine_ended_in_the_window(self):
        """A mine that ended 20 s before its settle: the 600k blocks span 25 s, 125k of them allowed."""
        self.blks = 600_000
        ended = self.clock[0] - 20.0
        main._drain_burst_pending = (B(0), ended, 5.0)
        main._drain_cooldown_until = 0.0
        await main._drain_settle_burst()
        self.assertEqual(self.order, ["read"])
        self.assertAlmostEqual(main._drain_cooldown_until, ended + 47.5)

    async def test_a_stale_measurement_is_dropped_for_the_wall_time_rest(self):
        """A measurement left over from a pass that ended by an error is too old to settle: no read, and the
        wall-time deadline stands."""
        self.blks = 1_000
        main._drain_burst_pending = (B(0), self.clock[0] - main._DRAIN_BURST_SETTLE_MAX_S - 1, 30.0)
        main._drain_cooldown_until = 0.0
        await main._drain_settle_burst()
        self.assertEqual(self.order, [])
        self.assertEqual(main._drain_cooldown_until, 0.0)
        self.assertIsNone(main._drain_burst_pending)

    async def test_a_read_that_takes_the_age_past_the_bound_keeps_the_wall_time_rest(self):
        """Flow 12411088 (xreview r2 #5 on #445): the bound is checked before the read's await, which can last
        _DRAIN_BLKS_READ_TIMEOUT_S more; a measurement that is 29 s old when asked and 32 s old when answered is
        dropped like a stale one (a window that long measures more than the mine)."""
        self.blks = 1_000
        self.read_latency = 3.0
        ended = self.clock[0] - 29.0
        main._drain_burst_pending = (B(0), ended, 5.0)
        main._drain_cooldown_until = ended + 5.0  # an arbitrary nonzero sentinel (a 5 s mine's rule answer is 0.0)
        await main._drain_settle_burst()
        self.assertEqual(self.order, ["read"])
        self.assertEqual(main._drain_cooldown_until, ended + 5.0)
        self.assertIsNone(main._drain_burst_pending)

    async def test_a_read_that_stays_inside_the_bound_still_settles(self):
        """The re-check is not a tighter bound: 29 s old when answered, the burst decides the rest."""
        self.blks = 600_000
        self.read_latency = 3.0
        ended = self.clock[0] - 26.0
        main._drain_burst_pending = (B(0), ended, 5.0)
        main._drain_cooldown_until = 0.0
        await main._drain_settle_burst()
        # window = 5 + 29 s = 34 s: 600k - 170k allowed = 430k blocks, at 10k/s
        self.assertAlmostEqual(main._drain_cooldown_until, ended + 43.0)

    async def test_the_latency_of_the_read_is_in_the_window(self):
        """Flow 1558da25 (xreview r3 #4 on #445): a read that itself takes 5 s widens the window by 5 s, so a
        burst is judged against the quiet rate over that longer window."""
        self.blks = 600_000
        self.read_latency = 5.0
        ended = self.clock[0]
        main._drain_burst_pending = (B(0), ended, 5.0)
        main._drain_cooldown_until = 0.0
        await main._drain_settle_burst()
        # window = 5 + 5 s = 10 s: 600k - 50k allowed = 550k blocks, at 10k/s
        self.assertAlmostEqual(main._drain_cooldown_until, ended + 55.0)

    async def test_a_burst_then_quiet_in_one_window_averages_out(self):
        """Flow 1558da25: the heuristic is a window average. 600k blocks in the mine's first 5 s followed by 25 s of
        quiet is judged as 600k over 30 s (150k allowed), not as the 5 s burst it was (which would earn the cap)."""
        self.blks = 600_000
        ended = self.clock[0] - 25.0
        main._drain_burst_pending = (B(0), ended, 5.0)
        main._drain_cooldown_until = 0.0
        await main._drain_settle_burst()
        self.assertAlmostEqual(main._drain_cooldown_until, ended + 45.0)

    async def test_a_pass_that_ends_by_an_exception_leaves_its_measurement_and_the_next_pass_drops_it(self):
        """Flow 8b43a74e (xreview r2 #4 on #445): a pass whose end raises never reaches its last settle; the pending
        measurement waits, and once it is older than the bound the next pass's first turn drops it unread."""
        self.blks, self.piece_blocks = 1_000, 0
        await main._enqueue_pending_mine({"dir": self.srcs[0], "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=self._rest), \
                patch.object(main, "_drain_write_pass_lines", side_effect=OSError("disk gone")):
            await main._drain_pending_mines()
        self.assertIsNotNone(main._drain_burst_pending)
        self.clock[0] += main._DRAIN_BURST_SETTLE_MAX_S + 1
        self.order.clear()
        await self._drain(self.srcs[1:])
        self.assertEqual(self.order[:2], ["read in slot", "spawn"], self.order)  # no settle read before it

    async def test_a_late_pause_requeues_and_leaves_no_measurement(self):
        """Flow 8b43a74e: a pause set while the read before waited puts the entry back and spawns nothing; with no
        mine there is nothing to measure, and the next turn reads nothing."""
        self.blks = 1_000
        calls = []

        def pause():
            calls.append(1)
            return None if len(calls) < 3 else "bench lock"  # the pass's check, the slot's, then the one after the read

        await main._enqueue_pending_mine({"dir": self.srcs[0], "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_mine_pause_problem", side_effect=pause), \
                patch.object(main, "_drain_rest", side_effect=self._rest):
            await main._drain_pending_mines()
        self.assertEqual(self._spawned(), [])
        self.assertIsNone(main._drain_burst_pending)
        self.assertEqual(self.order, ["read in slot"], self.order)
        self.assertEqual([q["payload"]["dir"] for q in self._queued_after_recovery()], self.srcs[:1])

    async def test_a_mine_that_raises_keeps_the_wall_time_rest_and_measures_nothing(self):
        """Flow 8b43a74e: communicate raising leaves the rest the finally set from the mine's wall time, and no
        pending measurement to settle."""
        self.blks = 1_000

        async def spawn(*a, **k):
            proc = await self._spawn(*a, **k)

            async def boom(*_a, **_k):
                self.clock[0] += 30.0
                raise RuntimeError("mine broke")

            proc.communicate = boom
            return proc

        await main._enqueue_pending_mine({"dir": self.srcs[0], "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=spawn), \
                patch.object(main, "_drain_rest", side_effect=self._rest):
            await main._drain_pending_mines()
        self.assertIsNone(main._drain_burst_pending)
        self.assertEqual(self.order, ["read in slot", "spawn"], self.order)
        self.assertAlmostEqual(main._drain_cooldown_until, 1000.0 + 30.0 + main._drain_cooldown_s(30.0))

    async def test_the_rest_is_taken_without_the_mine_semaphore(self):
        await self._drain()
        rests = [e for e in self.events if e[0] == "sleep"]
        self.assertTrue(rests, self.events)
        self.assertFalse(any(locked for _, _, locked in rests), "the drain rested while holding _mine_sem")

    async def test_short_mines_run_back_to_back(self):
        self.mine_seconds = 1.0
        await self._drain()
        self.assertEqual([e[0] for e in self.events], ["spawn", "spawn"], self.events)

    async def test_the_rest_owed_carries_into_the_next_pass(self):
        await self._drain(self.srcs[:1])  # one long mine, nothing after it in this pass: no trailing rest
        self.assertEqual([e[0] for e in self.events], ["spawn"], self.events)
        self.clock[0] += 5.0  # a new pass 5 s later still owes 25 s
        await self._drain(self.srcs[1:])
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep", "spawn"], self.events)
        self.assertAlmostEqual(self.events[1][1], 25.0)

    async def test_a_disk_floor_reached_during_the_rest_stops_the_next_spawn(self):
        """xreview r1 on #438: the floors are checked after the rest, so a floor reached while the drain rested
        requeues the entry instead of spawning it."""
        low = {"now": False}

        async def rest(seconds):
            self.events.append(("sleep", seconds, main._mine_sem.locked()))
            self.clock[0] += seconds
            low["now"] = True  # the disk fills while the drain rests

        with patch.object(main, "_mine_disk_floor_problem",
                          side_effect=lambda *a, **k: "disk below the floor" if low["now"] else None):
            for s in self.srcs:
                await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
            with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                    patch.object(main, "_drain_rest", side_effect=rest):
                await main._drain_pending_mines()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep"], self.events)
        with open(self.queue) as f:
            requeued = [json.loads(ln)["payload"]["dir"] for ln in f if ln.strip()]
        self.assertIn(self._spawned_dirs_missing(), requeued)

    def _spawned_dirs_missing(self):
        spawned = set(self._spawned())
        (missing,) = [s for s in self.srcs if s not in spawned]
        return missing

    async def test_a_cancel_during_the_rest_leaves_the_next_entry_recoverable(self):
        """xreview r1 on #438: a drainer cancelled while it rests (a shutdown) has not popped the next entry, so the
        .processing file the last boundary wrote still holds it, and recovery puts it back on the queue."""
        import asyncio

        async def rest(seconds):
            self.events.append(("sleep", seconds, main._mine_sem.locked()))
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep"], self.events)
        missing = self._spawned_dirs_missing()
        proc = self.queue + ".processing"
        self.assertTrue(os.path.exists(proc))
        main._recover_orphaned_processing(self.queue, proc)
        with open(self.queue) as f:
            queued = [json.loads(ln)["payload"]["dir"] for ln in f if ln.strip()]
        self.assertIn(missing, queued)

    async def test_a_cancel_during_the_rest_keeps_the_last_piece_owed(self):
        """xreview r2 on #438: a partial first mine owes its next piece, held in memory until the end of the pass; a
        cancel in the rest that follows writes it to the queue before it goes, so recovery holds both the piece owed
        and the entry not yet run."""
        import asyncio

        async def rest(seconds):
            self.events.append(("sleep", seconds, main._mine_sem.locked()))
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        partial = iter([1])
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch.object(main, "_drain_rest", side_effect=rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep"], self.events)
        mined = self._spawned()[0]
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        with open(self.queue) as f:
            queued = [json.loads(ln) for ln in f if ln.strip()]
        owed = [q for q in queued if q["payload"]["dir"] == mined]
        self.assertEqual(len(owed), 1, queued)
        self.assertEqual(owed[0].get("pieces"), 1, queued)
        self.assertIn(self._spawned_dirs_missing(), [q["payload"]["dir"] for q in queued])

    async def test_a_cancel_during_the_rest_quarantines_a_failed_entry(self):
        """The same window for a failed mine: its line, held in memory for the quarantine file, is written there
        before the cancel goes on."""
        import asyncio

        async def rest(seconds):
            self.events.append(("sleep", seconds, main._mine_sem.locked()))
            raise asyncio.CancelledError

        orig = self._spawn

        async def failing(*args, **kwargs):
            proc = await orig(*args, **kwargs)
            proc.returncode = 1
            proc.wait = AsyncMock(return_value=1)
            return proc

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=failing), \
                patch.object(main, "_drain_rest", side_effect=rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep"], self.events)
        failed = [n for n in os.listdir(self.tmp.name) if ".failed-" in n]
        self.assertEqual(len(failed), 1, os.listdir(self.tmp.name))
        with open(os.path.join(self.tmp.name, failed[0])) as f:
            self.assertIn(self._spawned()[0], f.read())

    async def test_a_write_error_on_cancel_does_not_swallow_the_cancel(self):
        """The pass catches Exception around its loop; an OSError from that write must not turn the cancel into an
        error the pass logs and returns from."""
        import asyncio

        async def rest(seconds):
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_write_pass_lines", side_effect=OSError("disk full")), \
                patch.object(main, "_drain_rest", side_effect=rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()

    async def test_any_error_on_cancel_does_not_swallow_the_cancel(self):
        """Flow b35f6598 (xreview r3 (4) on #438): not only an OSError, any error from that write is logged and the
        cancel still goes on; the pass's outer `except Exception` would otherwise swallow it and the drainer would
        keep running through a shutdown."""
        import asyncio

        async def rest(seconds):
            raise asyncio.CancelledError

        for k, exc in enumerate((ValueError("bad line"), TypeError("not str"),
                                 UnicodeEncodeError("utf-8", "x", 0, 1, "bad"))):
            with self.subTest(exc=type(exc).__name__):
                self.events.clear()
                for i in range(2):  # fresh sources each time: a mined one would be skipped, with no rest to cancel
                    p = os.path.join(self.tmp.name, f"e{k}-{i}.jsonl")
                    with open(p, "wb") as f:
                        f.write(b'{"type":"user"}\n' * 10)
                    await main._enqueue_pending_mine({"dir": p, "wing": "w", "mode": "convos"})
                with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                        patch.object(main, "_drain_write_pass_lines", side_effect=exc), \
                        patch.object(main, "_drain_rest", side_effect=rest), \
                        self.assertRaises(asyncio.CancelledError):
                    await main._drain_pending_mines()
                main._recover_orphaned_processing(self.queue, self.queue + ".processing")
                main._drain_cooldown_until = 0.0

    async def _quarantined_count(self, needle: str) -> int:
        n = 0
        for name in os.listdir(self.tmp.name):
            if ".failed-" in name:
                with open(os.path.join(self.tmp.name, name)) as f:
                    n += sum(1 for ln in f if needle in ln)
        return n

    async def _kept_count(self, needle: str) -> int:
        """Where a line can be after a cancel and recovery: in a quarantine file, or back on the queue (whose next
        pass quarantines it again). Counted at once, not after another pass: quarantine files are named to the
        second, so a second pass in the same second would overwrite the first file and hide the double."""
        with open(self.queue) as f:
            queued = sum(1 for ln in f if needle in ln)
        return await self._quarantined_count(needle) + queued

    async def _cancel_at_first_rest_then_recover(self, needle: str):
        """A deadline carried in from an earlier pass, so the pass rests before its first entry; the rest is
        cancelled; recovery runs."""
        import asyncio

        async def cancel(seconds):
            self.events.append(("sleep", seconds, main._mine_sem.locked()))
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with open(self.queue, "a") as f:
            f.write(needle + "\n")
        main._drain_cooldown_until = self.clock[0] + 60
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=cancel), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual([e[0] for e in self.events], ["sleep"], self.events)
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")

    async def test_a_cancel_at_the_first_rest_keeps_a_malformed_line_once(self):
        """Flow 1ff03802 (xreview r3 (2) on #438): before the first boundary, .processing is still the file the pass
        read, malformed lines included; a cancel there must leave them to recovery, not quarantine them as well."""
        needle = "not json at all 1ff03802"
        await self._cancel_at_first_rest_then_recover(needle)
        self.assertEqual(await self._kept_count(needle), 1)

    async def test_a_cancel_at_the_first_rest_after_a_deferral_still_keeps_a_malformed_line_once(self):
        """The guard: with entries deferred, the pass rewrote .processing without the malformed lines before the
        loop, so the cancel path is the only place they are written."""
        needle = "not json at all, deferred 1ff03802"
        with patch.object(main, "_drain_batch_size", return_value=1):
            await self._cancel_at_first_rest_then_recover(needle)
        self.assertEqual(await self._kept_count(needle), 1)
        self.assertEqual(await self._quarantined_count(needle), 1)

    async def test_a_failed_deferral_rewrite_still_keeps_a_malformed_line_once(self):
        """xreview r1 on #441: _write_processing logs an OSError and returns, so the deferral rewrite can fail and
        leave .processing holding the malformed line; the cancel path must judge by the file, not by the attempt."""
        needle = "not json at all, failed rewrite 1ff03802"

        def failed_write(proc_path, entries):  # what the real one leaves after a swallowed OSError: the old file
            return None

        with patch.object(main, "_drain_batch_size", return_value=1), \
                patch.object(main, "_write_processing", side_effect=failed_write):
            await self._cancel_at_first_rest_then_recover(needle)
        self.assertEqual(await self._kept_count(needle), 1)

    async def test_a_failed_boundary_rewrite_still_keeps_a_malformed_line_once(self):
        """The same for the first boundary's rewrite, with the cancel at the next rest."""
        import asyncio

        needle = "not json at all, failed boundary 1ff03802"

        async def cancel(seconds):
            self.events.append(("sleep", seconds, main._mine_sem.locked()))
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with open(self.queue, "a") as f:
            f.write(needle + "\n")
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_write_processing", side_effect=lambda p, e: None), \
                patch.object(main, "_drain_rest", side_effect=cancel), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep"], self.events)
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        self.assertEqual(await self._kept_count(needle), 1)

    async def test_a_cancel_at_a_later_rest_quarantines_a_malformed_line_once(self):
        """The other guard: after the first boundary, .processing no longer holds the malformed lines, so the cancel
        path writes them."""
        import asyncio

        needle = "not json at all, later 1ff03802"

        async def cancel(seconds):
            self.events.append(("sleep", seconds, main._mine_sem.locked()))
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with open(self.queue, "a") as f:
            f.write(needle + "\n")
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_rest", side_effect=cancel), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual([e[0] for e in self.events], ["spawn", "sleep"], self.events)
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        self.assertEqual(await self._kept_count(needle), 1)
        self.assertEqual(await self._quarantined_count(needle), 1)

    async def test_ratio_zero_restores_back_to_back_pieces(self):
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_COOLDOWN_RATIO": "0"}):
            await self._drain()
        self.assertEqual([e[0] for e in self.events], ["spawn", "spawn"], self.events)


    async def test_a_cancel_during_the_read_before_keeps_the_popped_entry_and_the_owed_piece(self):
        """CodeRabbit 5048199964 on #445: the read before a mine comes after the entry is popped, so a cancel there
        (a shutdown) must put that entry back and write what earlier entries owe (here a partial first mine's next
        piece, which only memory holds), as the cancel handler at the rest does."""
        self.blks, self.piece_blocks = 1_000, 0
        reads = iter([B(1_000), B(1_000)])  # the first mine's read before, then its read after

        async def cancel_at_third_read():
            self.order.append("read in slot" if main._mine_sem.locked() else "read")
            try:
                return next(reads)
            except StopIteration:
                raise asyncio.CancelledError from None

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        partial = iter([1])
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch.object(main, "_drain_blks_read", side_effect=cancel_at_third_read), \
                patch.object(main, "_drain_rest", side_effect=self._rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual(self.order, ["read in slot", "spawn", "mined", "read", "read in slot"], self.order)
        mined = self._spawned()[0]
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        with open(self.queue) as f:
            queued = [json.loads(ln) for ln in f if ln.strip()]
        owed = [q for q in queued if q["payload"]["dir"] == mined]
        self.assertEqual([q.get("pieces") for q in owed], [1], queued)
        popped = [q for q in queued if q["payload"]["dir"] == self._spawned_dirs_missing()]
        self.assertEqual(len(popped), 1, queued)

    async def test_a_pause_set_during_the_read_before_starts_no_mine(self):
        """CodeRabbit on #445 (5ccc42e0): the read before a mine can wait seconds; a bench lock set meanwhile must
        hold the mine, so the pause and memory floor are checked after the read, right before the spawn."""
        self.blks = 1_000
        paused = []

        async def read_while_the_lock_is_set():
            self.order.append("read in slot" if main._mine_sem.locked() else "read")
            paused.append(True)  # the operator sets the bench lock while this read waits
            return B(self.blks)

        def pause_problem():
            return "bench-active.lock present (test)" if paused else None

        with patch.object(main, "_drain_blks_read", side_effect=read_while_the_lock_is_set), \
                patch.object(main, "_mine_pause_problem", side_effect=pause_problem):
            await self._drain(self.srcs[:1])
        self.assertEqual(self._spawned(), [], self.events)
        with open(self.queue) as f:
            queued = [json.loads(ln)["payload"]["dir"] for ln in f if ln.strip()]
        self.assertEqual(queued, self.srcs[:1])

    async def test_the_needle_wait_comes_before_the_read_before(self):
        """CodeRabbit on #445 (5ccc42e0): the first mine after a restart waits up to NEEDLE_WAIT_S for the redact
        needles; taken after the read before, every other backend's reads in that wait would count toward the
        mine's rest. The wait comes first."""
        self.blks = 1_000

        async def needles():
            self.order.append("needles")

        with patch.object(main, "_await_needles", side_effect=needles):
            await self._drain(self.srcs[:1])
        self.assertIn("read in slot", self.order, self.order)
        self.assertLess(self.order.index("needles"), self.order.index("read in slot"), self.order)


    def _queued_after_recovery(self, skip_unreadable: bool = False):
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        out = []
        with open(self.queue) as f:
            for ln in f:
                if not ln.strip():
                    continue
                try:
                    out.append(json.loads(ln))
                except (ValueError, RecursionError):
                    if not skip_unreadable:
                        raise
        return out

    async def _partial_first_then_cancel(self, **patches):
        """Two entries; the first mine is partial (its next piece is owed, in memory only); the patches cancel
        somewhere in the second entry. Afterwards, recovered: the piece once, the second entry once."""
        self.blks = 1_000
        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        partial = iter([1])
        spawn = patches.pop("spawn", self._spawn)
        with patch("asyncio.create_subprocess_exec", side_effect=spawn), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch.object(main, "_drain_rest", side_effect=self._rest), \
                patch.multiple(main, **patches) if patches else contextlib.nullcontext(), \
                self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        queued = self._queued_after_recovery()
        first = self.events[0][1]
        (second,) = [s for s in self.srcs if s != first]
        self.assertEqual([q.get("pieces") for q in queued if q["payload"]["dir"] == first], [1], queued)
        self.assertEqual(len([q for q in queued if q["payload"]["dir"] == second]), 1, queued)

    async def _cancel_in_slot_wait_after_posting(self, posted: list, acquire: int = 1, raw: tuple = ()) -> list:
        """Two entries; the cancel lands in the ``acquire``th wait for _mine_sem, and the ``posted`` payloads
        reach the live queue during that wait (the first mine is partial, so its next piece is owed when
        ``acquire`` is 2). Returns the queue after recovery."""
        real = main._mine_sem
        queue = self.queue

        class CancelAtAcquire:
            n = 0

            def locked(self):
                return real.locked()

            async def __aenter__(self):
                CancelAtAcquire.n += 1
                if CancelAtAcquire.n == acquire:
                    for payload in posted:
                        main._append_pending_mine_line(queue, json.dumps({"payload": payload}))
                    for line in raw:
                        main._append_pending_mine_line(queue, line)
                    raise asyncio.CancelledError
                return await real.__aenter__()

            async def __aexit__(self, *a):
                return await real.__aexit__(*a)

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        partial = iter([1])
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_phase_partial_files", side_effect=lambda _p: next(partial, 0)), \
                patch.object(main, "_drain_rest", side_effect=self._rest), \
                patch.object(main, "_mine_sem", CancelAtAcquire()), \
                self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        return self._queued_after_recovery(skip_unreadable=bool(raw))

    def _newer(self, src: str, **extra) -> dict:
        return {"dir": src, "wing": "w", "mode": "convos", "limit": 7, **extra}

    def _limits(self, queued: list, src: str) -> list:
        return [q["payload"].get("limit") for q in queued if q["payload"]["dir"] == src]

    async def test_a_newer_request_posted_during_the_slot_wait_wins_on_cancel(self):
        """CodeRabbit on #445: the cancelled entry is not put back beside a newer request for its target."""
        queued = await self._cancel_in_slot_wait_after_posting([self._newer(self.srcs[0])])
        self.assertEqual(self._limits(queued, self.srcs[0]), [7], queued)
        self.assertEqual(self._limits(queued, self.srcs[1]), [None], queued)

    async def test_a_newer_request_left_on_the_live_queue_wins_on_cancel(self):
        """The pass's budget is spent, so the boundary leaves the newer request on the live queue: the cancelled
        entry appended after it would be the line the next pass keeps."""
        os.environ["MEMPALACE_DRAIN_BATCH"] = "1"
        queued = await self._cancel_in_slot_wait_after_posting([self._newer(self.srcs[0])])
        self.assertEqual(self._limits(queued, self.srcs[0]), [7], queued)
        self.assertEqual(self._limits(queued, self.srcs[1]), [None], queued)

    async def test_a_newer_request_for_another_target_leaves_the_cancelled_entry_owed(self):
        """Control: the same dir under another mode or wing is another target."""
        posted = [self._newer(self.srcs[0], mode="projects"), self._newer(self.srcs[0], wing="other")]
        queued = await self._cancel_in_slot_wait_after_posting(posted)
        self.assertEqual(
            sorted((q["payload"]["wing"], q["payload"]["mode"]) for q in queued if q["payload"]["dir"] == self.srcs[0]),
            [("other", "convos"), ("w", "convos"), ("w", "projects")], queued)

    async def test_a_cancel_with_no_newer_request_still_requeues_the_entry(self):
        """Control (#445): nothing newer arrived, so the cancelled entry goes back once."""
        queued = await self._cancel_in_slot_wait_after_posting([])
        self.assertEqual(sorted(q["payload"]["dir"] for q in queued), sorted(self.srcs), queued)

    async def test_a_newer_request_wins_over_a_piece_owed_from_earlier_in_the_pass(self):
        """The same for what an earlier entry owes: a partial mine's next piece does not displace a newer
        request for that target that arrived while a later entry waited."""
        queued = await self._cancel_in_slot_wait_after_posting([self._newer(self.srcs[0])], acquire=2)
        self.assertEqual(self.events[0][1], self.srcs[0])
        # Every line for the target is the newer request's (limit 7); the last, which the next pass's dedup runs,
        # carries the owed piece's count (CodeRabbit review 6518012864 on #447).
        self.assertEqual(set(self._limits(queued, self.srcs[0])), {7}, queued)
        self.assertEqual([q.get("pieces") for q in queued if q["payload"]["dir"] == self.srcs[0]][-1], 1, queued)
        self.assertEqual(self._limits(queued, self.srcs[1]), [None], queued)

    async def test_a_line_too_deep_to_parse_on_the_live_queue_loses_nothing_on_cancel(self):
        """xreview r1 on #447: json.loads raises RecursionError, not ValueError, on a deeply nested line. A cancel
        with one on the live queue still keeps the earlier entry's owed piece and the cancelled entry (a guard: the
        boundary meets the line first; TestOwedLinesTooDeepToParse pins the filter itself)."""
        deep = "[" * 200_000 + "]" * 200_000
        queued = await self._cancel_in_slot_wait_after_posting([], acquire=2, raw=(deep,))
        first = self.events[0][1]
        (second,) = [s for s in self.srcs if s != first]
        self.assertEqual([q.get("pieces") for q in queued if q["payload"]["dir"] == first], [1], queued)
        self.assertEqual(len([q for q in queued if q["payload"]["dir"] == second]), 1, queued)

    async def test_a_cancel_in_the_slot_wait_keeps_the_entry_and_what_is_owed(self):
        """xreview r4 on #445 (and Flow ab227c3c, pre-existing): a cancel while the popped entry waits for
        _mine_sem loses neither it nor an earlier partial mine's owed piece."""
        real = main._mine_sem

        class CancelSecondAcquire:
            n = 0

            def locked(self):
                return real.locked()

            async def __aenter__(self):
                CancelSecondAcquire.n += 1
                if CancelSecondAcquire.n == 2:
                    raise asyncio.CancelledError
                return await real.__aenter__()

            async def __aexit__(self, *a):
                return await real.__aexit__(*a)

        await self._partial_first_then_cancel(_mine_sem=CancelSecondAcquire())

    async def test_a_cancel_in_the_spawn_keeps_the_entry_and_what_is_owed(self):
        """xreview r4 on #445: a cancel while the child is being started."""
        calls = []

        async def spawn(*a, **k):
            calls.append(1)
            if len(calls) == 2:
                raise asyncio.CancelledError
            return await self._spawn(*a, **k)

        await self._partial_first_then_cancel(spawn=spawn)

    async def test_a_cancel_in_the_needle_wait_keeps_the_entry_and_what_is_owed(self):
        """xreview r4 on #445: the needle wait can last NEEDLE_WAIT_S; a cancel in it on the second entry."""
        calls = []

        async def needles():
            calls.append(1)
            if len(calls) == 3:  # the first entry's own wait and its spawn's, then the second entry's
                raise asyncio.CancelledError

        await self._partial_first_then_cancel(_await_needles=needles)

    async def test_a_cancel_during_the_mine_keeps_the_entry(self):
        """Flow ab227c3c (xreview r1 on #438, folded into #445 by r4): a mine cancelled before it returned (a
        shutdown) has filed nothing that settles its entry, so the entry goes back on the queue."""
        async def spawn(*a, **k):
            proc = await self._spawn(*a, **k)

            async def cancelled(*_a, **_k):
                raise asyncio.CancelledError

            proc.communicate = cancelled
            return proc

        await main._enqueue_pending_mine({"dir": self.srcs[0], "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=spawn), \
                patch.object(main, "_drain_rest", side_effect=self._rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual([q["payload"]["dir"] for q in self._queued_after_recovery()], self.srcs[:1])

    async def test_a_cancel_at_the_first_read_before_keeps_a_malformed_line_once(self):
        """xreview r4 on #445: with no deferral, .processing still holds a malformed line when the first entry's
        read is cancelled; the boundary rewrite then drops it, so what is owed is decided after that rewrite."""
        needle = "not json at all, first read r4"

        async def cancel_read():
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with open(self.queue, "a") as f:
            f.write(needle + "\n")
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_blks_read", side_effect=cancel_read), \
                patch.object(main, "_drain_rest", side_effect=self._rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual(self._spawned(), [])
        main._recover_orphaned_processing(self.queue, self.queue + ".processing")
        self.assertEqual(await self._kept_count(needle), 1)
        with open(self.queue) as f:
            queued = sorted(json.loads(ln)["payload"]["dir"] for ln in f if ln.strip() and needle not in ln)
        self.assertEqual(queued, sorted(self.srcs))


    async def test_a_boundary_that_raises_during_a_cancel_does_not_swallow_the_cancel(self):
        """xreview r5 on #445: _rebalance_claim raising in the per-entry finally must not replace the cancel (the
        pass's except Exception would swallow it and the drainer would run on through a shutdown); the popped
        entry and the rest stay recoverable."""
        async def cancel_read():
            raise asyncio.CancelledError

        for s in self.srcs:
            await main._enqueue_pending_mine({"dir": s, "wing": "w", "mode": "convos"})
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn), \
                patch.object(main, "_drain_blks_read", side_effect=cancel_read), \
                patch.object(main, "_rebalance_claim", side_effect=ValueError("bad drain_deferrals")), \
                patch.object(main, "_drain_rest", side_effect=self._rest), self.assertRaises(asyncio.CancelledError):
            await main._drain_pending_mines()
        self.assertEqual(self._spawned(), [])
        dirs = [q["payload"]["dir"] for q in self._queued_after_recovery()]
        self.assertEqual(sorted(set(dirs)), sorted(self.srcs), dirs)


if __name__ == "__main__":
    unittest.main()


class TestOwedLinesNotSuperseded(unittest.TestCase):
    """An owed line the filter cannot key is kept, never allowed to raise: a raise inside the cancel's write
    would skip the whole write and lose every owed line with it."""

    def test_an_owed_line_that_cannot_be_keyed_is_kept_and_the_rest_are_still_filtered(self):
        with tempfile.TemporaryDirectory() as d:
            live = os.path.join(d, "q.jsonl")
            with open(live, "w", encoding="utf-8") as f:
                f.write(json.dumps({"payload": {"dir": "/a", "wing": "w", "mode": "convos", "limit": 7}}) + "\n")
                f.write(json.dumps({"payload": {"dir": {"x": 1}, "wing": "w"}}) + "\n")  # unhashable, queued
            owed = [
                json.dumps({"payload": {"dir": "/a", "wing": "w", "mode": "convos"}}),  # superseded
                json.dumps({"payload": "not a dict"}),
                json.dumps(["not", "an", "entry"]),
                "{not json",
                json.dumps({"payload": {"dir": ["/a"], "wing": "w", "mode": "convos"}}),  # unhashable key
                json.dumps({"payload": {"dir": "/b", "wing": "w", "mode": "convos"}}),
            ]
            kept = main._drain_lines_not_superseded((live, os.path.join(d, "missing")), owed)
        self.assertEqual(kept, owed[1:])


class TestOwedLinesTooDeepToParse(unittest.TestCase):
    """xreview r1 on #447: json.loads raises RecursionError, not ValueError, on a deeply nested line. The filter
    must key such a line (live or owed) as nothing, never raise: a raise would skip the cancel's whole write."""

    def test_a_line_too_deep_to_parse_supersedes_nothing_and_is_kept_when_owed(self):
        deep = "[" * 200_000 + "]" * 200_000
        with tempfile.TemporaryDirectory() as d:
            live = os.path.join(d, "q.jsonl")
            with open(live, "w", encoding="utf-8") as f:
                f.write(deep + "\n")
                f.write(json.dumps({"payload": {"dir": "/a", "wing": "w", "mode": "convos", "limit": 7}}) + "\n")
            owed = [
                json.dumps({"payload": {"dir": "/a", "wing": "w", "mode": "convos"}}),  # superseded
                deep,
                json.dumps({"payload": {"dir": "/b", "wing": "w", "mode": "convos"}}),
            ]
            kept = main._drain_lines_not_superseded((live, os.path.join(d, "missing")), owed)
        self.assertEqual(kept, owed[1:])


class TestOwedWriteWhenTheFilterFails(unittest.TestCase):
    """The superseded filter only drops doubles; if it raises for any reason, the cancel writes every owed line."""

    def test_a_filter_error_writes_every_owed_line(self):
        with tempfile.TemporaryDirectory() as d:
            live, proc = os.path.join(d, "q.jsonl"), os.path.join(d, "q.jsonl.processing")
            open(live, "w").close()
            owed = [json.dumps({"payload": {"dir": "/a", "wing": "w", "mode": "convos"}})]
            with patch.object(main, "_drain_lines_not_superseded", side_effect=RuntimeError("boom")):
                main._drain_write_owed_on_cancel(live, proc, [], list(owed))
            with open(live, encoding="utf-8") as f:
                self.assertEqual([ln.rstrip("\n") for ln in f if ln.strip()], owed)
