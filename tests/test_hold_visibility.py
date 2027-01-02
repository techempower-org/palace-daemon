"""Hold visibility (Flow a930b6e9, the pd#464 Oracle r2 lows; stacked on #464).

Fail closed stays as Sen ruled 2026-12-26 10:51: while any hold file is unreadable, every wing write is refused with
``wing_held`` until the file is readable or removed. These tests are about what an operator SEES:

1. ``/health`` counts the unreadable holds. The authenticated ``/mine/status``, the log and ``bench_lock_active``'s
   reason name them by path (never by contents).
2. ``scripts/bench-lock.sh status`` lists a broken-symlink ``*.hold`` as unreadable (it skipped it).
3. A hold removed between the listing and the read is gone, not unreadable: only ENOENT on a name that no longer
   exists. A dangling symlink is still there (it pauses mining), so it stays unreadable; every other error too.
4. A ``wings: *`` line reports "all wings are held", not "a hold is unreadable", and still refuses every write.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import bench_lock
import main
import rooms

HOLD = "lane-why"
SCRIPT = str(Path(__file__).resolve().parent.parent / "scripts" / "bench-lock.sh")


class _LockDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / ".bench-active.lock"
        self.dir.mkdir()
        env = mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(self.dir), "PALACE_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)

    def unreadable(self, name=HOLD):
        p = self.dir / f"{name}.hold"
        p.mkdir()  # a directory named like a hold: never readable as a file
        return p

    def dangling(self, name=HOLD):
        p = self.dir / f"{name}.hold"
        p.symlink_to(self.dir / "no-such-target")
        return p


# ── 1. /health counts unreadable holds; /mine/status, the log and the lock reason name them ──


class UnreadableIsVisible(_LockDir):
    def test_bench_lock_active_names_the_unreadable_hold_path(self):
        p = self.unreadable()
        active, why = bench_lock.bench_lock_active()
        self.assertTrue(active)
        self.assertIn(f"unreadable={p}", why)

    def test_a_readable_hold_is_not_called_unreadable(self):
        (self.dir / f"{HOLD}.hold").write_text("why\nwings: money\n", encoding="utf-8")
        _active, why = bench_lock.bench_lock_active()
        self.assertNotIn("unreadable", why)
        self.assertEqual(bench_lock.unreadable_holds(), [])

    def test_the_lock_check_reads_no_hold(self):
        """Mining's callers ask on the event loop: a hold that reads slowly must not stop it. The name is enough."""
        (self.dir / "lane-fine.hold").write_text("why\nwings: money\n", encoding="utf-8")
        p = self.unreadable()
        with mock.patch.object(bench_lock, "open", side_effect=AssertionError("a hold was read"), create=True):
            active, why = bench_lock.bench_lock_active()
        self.assertTrue(active)
        self.assertIn("lane-fine", why)
        self.assertTrue(why.endswith(f" unreadable={p}"), why)

    def test_the_reason_names_the_path_never_the_contents(self):
        p = self.dir / f"{HOLD}.hold"
        p.write_text("secret-looking text\n", encoding="utf-8")
        p.chmod(0)
        self.addCleanup(p.chmod, 0o600)
        if os.access(p, os.R_OK):  # root reads anything: the directory case covers it there
            self.skipTest("running as a user that can read a 000 file")
        _active, why = bench_lock.bench_lock_active()
        self.assertIn(f"unreadable={p}", why)
        self.assertNotIn("secret-looking", why)

    def health(self):
        with (
            mock.patch.object(main._mp, "handle_request", return_value={"jsonrpc": "2.0", "id": 1, "result": {}}),
            mock.patch.object(main._mp, "_get_collection", return_value=mock.MagicMock()),
            mock.patch.object(main, "_memcg_snapshot", return_value=None),
        ):
            out = asyncio.run(main.health())
        return out if isinstance(out, dict) else json.loads(out.body)

    def test_health_counts_unreadable_holds(self):
        self.unreadable()
        self.dangling("lane-two")
        payload = self.health()
        self.assertEqual(payload["unreadable_holds"], 2)
        text = json.dumps(payload)
        for part in (str(self.dir), self.dir.name, HOLD, "lane-two", ".hold"):
            self.assertNotIn(part, text)

    def test_health_counts_zero_when_every_hold_reads(self):
        (self.dir / f"{HOLD}.hold").write_text("why\n", encoding="utf-8")
        self.assertIs(type(self.health()["unreadable_holds"]), int)
        self.assertEqual(self.health()["unreadable_holds"], 0)

    def test_a_slow_hold_scan_does_not_hold_up_the_event_loop(self):
        """The scan reads files: a timer that runs beside it must fire while it still waits."""
        fired, seen = threading.Event(), []

        def slow_scan():
            seen.append(fired.wait(2))
            return []

        async def health_beside_a_timer():
            asyncio.get_running_loop().call_later(0.05, fired.set)
            return await real()

        real = main.health
        with (
            mock.patch.object(main, "_unreadable_holds", slow_scan),
            mock.patch.object(main, "health", health_beside_a_timer),
        ):
            payload = self.health()
        self.assertEqual(seen, [True])
        self.assertEqual(payload["unreadable_holds"], 0)

    def test_health_answers_while_the_shared_pool_is_full(self):
        """Slow tool calls fill the default executor; the hold scan must not wait behind them (#286)."""
        free = threading.Event()
        self.addCleanup(free.set)

        async def health_with_a_full_pool():
            loop = asyncio.get_running_loop()
            pool = ThreadPoolExecutor(1)
            loop.set_default_executor(pool)
            busy = loop.run_in_executor(None, free.wait, 10)
            try:
                return await asyncio.wait_for(real(), 2)
            finally:
                free.set()
                await busy

        real = main.health
        with mock.patch.object(main, "health", health_with_a_full_pool):
            self.assertEqual(self.health()["unreadable_holds"], 0)

    def test_mine_status_names_the_unreadable_holds(self):
        p = self.unreadable()
        out = asyncio.run(main.mine_status(x_api_key=None))
        self.assertEqual(out["unreadable_holds"], [str(p)])

    def test_a_hold_that_opens_and_fails_on_read_is_named_by_the_status_views(self):
        """They read each hold; the lock check only opens it, and still pauses mining for it."""
        p = self.dir / f"{HOLD}.hold"
        p.write_text("why\n", encoding="utf-8")
        broken = mock.mock_open()
        broken.return_value.read.side_effect = OSError(errno.EIO, "I/O error")
        with mock.patch.object(bench_lock, "open", broken, create=True):
            self.assertEqual(bench_lock.unreadable_holds(), [str(p)])
            self.assertEqual(self.health()["unreadable_holds"], 1)
            self.assertEqual(asyncio.run(main.mine_status(x_api_key=None))["unreadable_holds"], [str(p)])
            active, why = bench_lock.bench_lock_active()
        self.assertTrue(active)
        self.assertIn(f"holds={HOLD}", why)

    def test_mine_status_wants_the_key(self):
        self.unreadable()
        with mock.patch.dict(os.environ, {"PALACE_API_KEY": "k"}):
            with self.assertRaises(main.HTTPException) as cm:
                asyncio.run(main.mine_status(x_api_key=None))
        self.assertEqual(cm.exception.status_code, 401)

    def test_the_log_names_the_unreadable_hold_path(self):
        p = self.unreadable()
        bench_lock._WARNED_UNREADABLE.clear()
        self.addCleanup(bench_lock._WARNED_UNREADABLE.clear)
        with self.assertLogs("bench_lock", level="WARNING") as cm:
            bench_lock.held_wings()
        self.assertIn(str(p), cm.output[0])


    def test_a_scan_that_fails_is_not_no_unreadable_holds(self):
        self.unreadable()
        real_listdir = os.listdir

        def listdir(path):
            if str(path) == str(self.dir):
                raise PermissionError(13, "Permission denied", str(path))
            return real_listdir(path)

        with mock.patch.object(bench_lock.os, "listdir", side_effect=listdir):
            with self.assertRaises(PermissionError):
                bench_lock.unreadable_holds()
            with self.assertLogs(main._log, level="WARNING") as cm:
                payload = self.health()
                out = asyncio.run(main.mine_status(x_api_key=None))
        self.assertIsNone(payload["unreadable_holds"])
        self.assertIsNone(out["unreadable_holds"])
        self.assertEqual(sum("hold scan failed" in line for line in cm.output), 2, cm.output)
        self.assertNotIn(str(self.dir), json.dumps(payload))

    def test_no_lock_directory_is_no_unreadable_holds(self):
        for gone in (self.dir / "absent", self.dir / "plain"):
            with self.subTest(gone=gone.name):
                (self.dir / "plain").write_text("", encoding="utf-8")
                with mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(gone)}):
                    self.assertEqual(bench_lock.unreadable_holds(), [])


class ANonRegularHoldNeverBlocks(_LockDir):
    """A hold that opens something other than a file is unreadable, and saying so takes no wait."""

    def in_time(self, fn):
        got = []
        t = threading.Thread(target=lambda: got.append(fn()), daemon=True)
        t.start()
        t.join(10)
        self.assertTrue(got, "the hold read is still waiting after 10 s")
        return got[0]

    def fifo_with_a_writer(self):
        fifo = self.dir / "pipe"
        os.mkfifo(fifo)
        fd = os.open(fifo, os.O_RDWR)  # a writer that stays open: a plain read would wait for it
        self.addCleanup(os.close, fd)
        (self.dir / f"{HOLD}.hold").symlink_to(fifo)

    def test_a_symlink_to_an_open_pipe_is_unreadable(self):
        self.fifo_with_a_writer()
        self.assertEqual(self.in_time(bench_lock.unreadable_holds), [str(self.dir / f"{HOLD}.hold")])
        self.assertIn(bench_lock.UNREADABLE, self.in_time(bench_lock.held_wings))

    def test_a_pipe_nobody_writes_is_unreadable(self):
        os.mkfifo(self.dir / f"{HOLD}.hold")
        self.assertEqual(self.in_time(bench_lock.unreadable_holds), [str(self.dir / f"{HOLD}.hold")])

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "counts descriptors through /proc")
    def test_no_descriptor_is_left_open(self):
        self.unreadable("a-dir")
        os.mkfifo(self.dir / "a-pipe.hold")
        (self.dir / "a-file.hold").write_text("why\n", encoding="utf-8")
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(20):
            self.assertEqual(len(self.in_time(bench_lock.unreadable_holds)), 2)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_a_symlink_to_a_regular_file_is_read(self):
        (self.dir / "real.txt").write_text("why\nwings: money\n", encoding="utf-8")
        (self.dir / f"{HOLD}.hold").symlink_to(self.dir / "real.txt")
        self.assertEqual(self.in_time(bench_lock.held_wings), {"money": [HOLD]})


# ── 2. bench-lock.sh status lists a broken-symlink hold as unreadable ──────


class StatusSeesADanglingHold(_LockDir):
    def run_status(self):
        env = dict(os.environ, PALACE_BENCH_LOCK_PATH=str(self.dir), PALACE_BENCH_LOCK_MAX_AGE_SECONDS="60",
                   PALACE_BENCH_MANAGE_EXTRACTOR="0", PALACE_BENCH_PID="4242")
        return subprocess.run(["bash", SCRIPT, "status"], env=env, capture_output=True, text=True, timeout=30)

    def test_a_broken_symlink_hold_is_counted(self):
        # the daemon's refcount counts it by name (mining stays paused); the script's count agrees
        self.dangling()
        out = self.run_status()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("1 live bench(es)", out.stdout)

    def test_a_broken_symlink_hold_is_listed_as_unreadable(self):
        self.dangling()
        out = self.run_status()
        self.assertEqual(out.returncode, 0, out.stderr)
        line = next((ln for ln in out.stdout.splitlines() if HOLD in ln), "")
        self.assertIn("unreadable: every wing write refused", line, out.stdout)


# ── 3. gone is not unreadable; a dangling symlink is ───────────────────────


class GoneIsNotUnreadable(_LockDir):
    def test_a_hold_removed_between_the_listing_and_the_read_is_gone(self):
        real_listdir = os.listdir

        def listdir(path):
            names = real_listdir(path)
            return names + [f"{HOLD}.hold"] if str(path) == str(self.dir) else names

        with mock.patch.object(bench_lock.os, "listdir", side_effect=listdir):
            self.assertEqual(bench_lock.held_wings(), {})
            self.assertIsNone(bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")]))

    def test_a_removed_hold_is_not_reported_unreadable(self):
        real_listdir = os.listdir

        def listdir(path):
            names = real_listdir(path)
            return names + [f"{HOLD}.hold"] if str(path) == str(self.dir) else names

        with mock.patch.object(bench_lock.os, "listdir", side_effect=listdir):
            self.assertEqual(bench_lock.unreadable_holds(), [])
            active, why = bench_lock.bench_lock_active()
        self.assertNotIn("unreadable", why)
        self.assertNotIn(HOLD, why)
        self.assertFalse(active, "the only hold is gone, as held_wings says")

    def test_a_dangling_symlink_hold_stays_unreadable(self):
        self.dangling()
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")])
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertIn("unreadable", got.message)
        self.assertEqual(bench_lock.unreadable_holds(), [str(self.dir / f"{HOLD}.hold")])

    def test_the_unreadable_key_is_not_read_as_a_wing(self):
        """The key held_wings files unreadable holds under is not a wing: a write to the wing its slug spells is
        refused as unreadable, like any other wing, not as a hold that names that wing."""
        self.dangling()
        wing = rooms.normalize_wing_slug(bench_lock.UNREADABLE)
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings(wing)])
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertTrue(got.unreadable)
        self.assertEqual(got.wing, bench_lock.ANY_WING)
        self.assertIn("unreadable", got.message)


# ── 4. wings: * is "all wings held", not "unreadable" ──────────────────────


class AllWings(_LockDir):
    def test_a_star_line_holds_all_wings_and_says_so(self):
        (self.dir / f"{HOLD}.hold").write_text("why\nwings: *\n", encoding="utf-8")
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")])
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertEqual(got.message, f"all wings are held ({HOLD}): not written")
        self.assertNotIn("unreadable", got.message)
        self.assertEqual(got.payload()["error_code"], "wing_held")

    def test_a_star_line_refuses_a_write_with_an_unknown_wing_too(self):
        (self.dir / f"{HOLD}.hold").write_text("why\nwings: money, *\n", encoding="utf-8")
        got = bench_lock.refuse_if_held([[bench_lock.ANY_WING]])
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertIn("all wings are held", got.message)

    def test_a_star_line_does_not_hide_a_named_hold(self):
        """As for an unreadable hold (CodeRabbit 5063201131 on #464): a wing a readable hold names is refused as that
        wing, so a held save is dropped rather than requeued; any other wing is refused as all wings."""
        (self.dir / f"{HOLD}.hold").write_text("why\nwings: *\n", encoding="utf-8")
        (self.dir / "named.hold").write_text("why\nwings: money\n", encoding="utf-8")
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("money")])
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertFalse(got.all_wings)
        self.assertEqual(got.holds, ["named"])
        other = bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")])
        self.assertTrue(other.all_wings)
        self.assertEqual(other.holds, [HOLD])


if __name__ == "__main__":
    unittest.main()
