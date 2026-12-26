"""Tests for the bench-active lock (#104).

External bench runners (SME LongMemEval, etc.) touch a lock file to pause
palace-daemon's WatcherService-spawned auto-mine while they're driving the
daemon hard. These tests verify the daemon-side check: lock detection,
stale-lock auto-ignore, env override, and graceful degradation when the
palace path isn't resolvable.

Run with::

    cd /home/jp/Projects/palace-daemon
    venv/bin/python -m pytest tests/test_bench_lock.py -q
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402


class TestBenchLockPath(unittest.TestCase):
    def test_env_override_wins(self):
        with patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": "/tmp/x.lock"}):
            self.assertEqual(main._bench_lock_path(), "/tmp/x.lock")

    def test_default_uses_mp_config_palace_path(self):
        os.environ.pop("PALACE_BENCH_LOCK_PATH", None)
        fake_config = type("FakeConfig", (), {"palace_path": "/srv/test-palace"})()
        with patch.object(main._mp, "_config", fake_config):
            self.assertEqual(
                main._bench_lock_path(),
                "/srv/test-palace/.bench-active.lock",
            )

    def test_falls_back_when_config_unavailable(self):
        """If the config provider throws, we still return a (fallback) path."""
        os.environ.pop("PALACE_BENCH_LOCK_PATH", None)
        # Use the _config_provider injection point that the refactored
        # bench_lock_path() exposes — simpler than patching the lazy import.
        def _broken_provider():
            raise RuntimeError("config not initialized")
        import bench_lock
        path = bench_lock.bench_lock_path(_config_provider=_broken_provider)
        self.assertTrue(path)
        self.assertIn(".palace-bench-active.lock", path)


class TestBenchLockActive(unittest.TestCase):
    def setUp(self):
        self.lock_path = "/tmp/test-bench-active.lock"
        try:
            os.unlink(self.lock_path)
        except FileNotFoundError:
            pass
        os.environ["PALACE_BENCH_LOCK_PATH"] = self.lock_path

    def tearDown(self):
        try:
            os.unlink(self.lock_path)
        except FileNotFoundError:
            pass
        os.environ.pop("PALACE_BENCH_LOCK_PATH", None)
        os.environ.pop("PALACE_BENCH_LOCK_MAX_AGE_SECONDS", None)

    def test_no_lock_returns_false(self):
        active, reason = main._bench_lock_active()
        self.assertFalse(active)
        self.assertIn("no lock", reason)

    def test_fresh_lock_returns_true(self):
        with open(self.lock_path, "w") as f:
            f.write("")
        active, reason = main._bench_lock_active()
        self.assertTrue(active)
        self.assertIn(self.lock_path, reason)
        self.assertIn("age=", reason)

    def test_stale_lock_returns_false(self):
        with open(self.lock_path, "w") as f:
            f.write("")
        old_ts = time.time() - 7 * 3600
        os.utime(self.lock_path, (old_ts, old_ts))
        active, reason = main._bench_lock_active()
        self.assertFalse(active)
        self.assertIn("stale", reason)

    def test_custom_max_age(self):
        with open(self.lock_path, "w") as f:
            f.write("")
        old_ts = time.time() - 300
        os.utime(self.lock_path, (old_ts, old_ts))
        os.environ["PALACE_BENCH_LOCK_MAX_AGE_SECONDS"] = "60"
        active, reason = main._bench_lock_active()
        self.assertFalse(active)
        self.assertIn("stale", reason)

    def test_non_numeric_max_age_falls_back_to_default(self):
        with open(self.lock_path, "w") as f:
            f.write("")
        os.environ["PALACE_BENCH_LOCK_MAX_AGE_SECONDS"] = "not-a-number"
        active, _ = main._bench_lock_active()
        self.assertTrue(active)

    def test_unreadable_path_returns_inactive(self):
        """A bad path shouldn't block auto-mine — fall back to inactive."""
        os.environ["PALACE_BENCH_LOCK_PATH"] = "/proc/nonexistent/sub/path/file"
        active, _ = main._bench_lock_active()
        self.assertFalse(active)


class TestBenchLockRefcount(unittest.TestCase):
    """Refcount mode (#196): the lock path is a directory of PID markers.

    Active while ≥1 non-stale marker exists; stale (by-age) markers are
    reaped. PID-liveness is deliberately NOT a reap criterion (SME benches
    SSH in and record a remote PID), so these tests don't rely on it.
    """

    def setUp(self):
        import tempfile
        self.dir_path = tempfile.mkdtemp(prefix="bench-refcount-")
        os.environ["PALACE_BENCH_LOCK_PATH"] = self.dir_path

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir_path, ignore_errors=True)
        os.environ.pop("PALACE_BENCH_LOCK_PATH", None)
        os.environ.pop("PALACE_BENCH_LOCK_MAX_AGE_SECONDS", None)

    def _marker(self, pid, age_s=0):
        path = os.path.join(self.dir_path, f"{pid}.marker")
        with open(path, "w") as f:
            f.write("")
        if age_s:
            ts = time.time() - age_s
            os.utime(path, (ts, ts))
        return path

    def test_empty_dir_is_inactive(self):
        active, reason = main._bench_lock_active()
        self.assertFalse(active)
        self.assertIn("no live markers", reason)

    def test_one_marker_is_active(self):
        self._marker(11111)
        active, reason = main._bench_lock_active()
        self.assertTrue(active)
        self.assertIn("active=1", reason)

    def test_two_markers_refcount_two(self):
        self._marker(11111)
        self._marker(22222)
        active, reason = main._bench_lock_active()
        self.assertTrue(active)
        self.assertIn("active=2", reason)

    def test_stale_marker_reaped_age_only(self):
        os.environ["PALACE_BENCH_LOCK_MAX_AGE_SECONDS"] = "60"
        self._marker(11111, age_s=0)          # fresh
        stale = self._marker(99999, age_s=300)  # stale by age
        active, reason = main._bench_lock_active()
        self.assertTrue(active)               # the fresh one keeps it active
        self.assertIn("active=1", reason)
        self.assertIn("reaped=1", reason)
        self.assertFalse(os.path.exists(stale))  # stale marker was reaped

    def test_all_stale_is_inactive(self):
        os.environ["PALACE_BENCH_LOCK_MAX_AGE_SECONDS"] = "60"
        self._marker(11111, age_s=300)
        self._marker(22222, age_s=300)
        active, reason = main._bench_lock_active()
        self.assertFalse(active)
        self.assertIn("no live markers", reason)

    def test_live_marker_with_dead_pid_not_reaped(self):
        """A fresh marker whose PID is dead/non-local must NOT be reaped —
        the SSH'd-bench case. Age is the only reap criterion."""
        # PID 1 is alive but we also test a clearly-not-on-this-host-style id;
        # either way, a fresh marker stays live regardless of PID liveness.
        self._marker(2147480000, age_s=0)  # implausible PID, fresh
        active, reason = main._bench_lock_active()
        self.assertTrue(active)
        self.assertIn("active=1", reason)

    def test_non_marker_files_ignored(self):
        # Files without the .marker suffix don't count toward the refcount.
        with open(os.path.join(self.dir_path, "README.txt"), "w") as f:
            f.write("not a marker")
        active, reason = main._bench_lock_active()
        self.assertFalse(active)
        self.assertIn("no live markers", reason)


if __name__ == "__main__":
    unittest.main()


class TestAHoldNeverAgesOut(unittest.TestCase):
    """A hold (``<lane>-<why>.hold`` in the refcount dir) is not a bench: it pauses mining until its owner removes it.

    2026-12-24: a mining hold for unredacted transcripts was written as ``<lane>-<why>.marker``. At 6 h the age
    reaper removed it like a crashed bench's, the drain resumed, and a held transcript was mined for 17 minutes. A
    hold is never aged and never reaped; benches keep their aged ``.marker`` contract.
    """

    def setUp(self):
        import tempfile
        self.dir_path = tempfile.mkdtemp(prefix="bench-hold-")
        os.environ["PALACE_BENCH_LOCK_PATH"] = self.dir_path
        os.environ["PALACE_BENCH_LOCK_MAX_AGE_SECONDS"] = "60"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir_path, ignore_errors=True)
        os.environ.pop("PALACE_BENCH_LOCK_PATH", None)
        os.environ.pop("PALACE_BENCH_LOCK_MAX_AGE_SECONDS", None)

    def _file(self, name, age_s=0):
        path = os.path.join(self.dir_path, name)
        with open(path, "w") as f:
            f.write("why: held transcripts\n")
        if age_s:
            ts = time.time() - age_s
            os.utime(path, (ts, ts))
        return path

    def test_a_hold_older_than_the_max_age_keeps_mining_paused_and_stays(self):
        hold = self._file("lane-money-pin.hold", age_s=7 * 86400)
        active, reason = main._bench_lock_active()
        self.assertTrue(active, reason)
        self.assertIn("lane-money-pin", reason)
        self.assertTrue(os.path.exists(hold), "the hold was reaped")

    def test_a_stale_bench_marker_beside_a_hold_is_still_reaped(self):
        hold = self._file("lane-money-pin.hold", age_s=7 * 86400)
        stale = self._file("12345.marker", age_s=300)
        active, reason = main._bench_lock_active()
        self.assertTrue(active, reason)
        self.assertFalse(os.path.exists(stale), "a crashed bench's marker must still age out")
        self.assertTrue(os.path.exists(hold))
        self.assertIn("reaped=1", reason)

    def test_the_mine_pause_names_the_hold(self):
        self._file("lane-money-pin.hold", age_s=7 * 86400)
        why = main._mine_pause_problem()
        self.assertIsNotNone(why)
        self.assertIn("lane-money-pin", why)

    def test_without_a_hold_the_old_rules_stand(self):
        self._file("12345.marker", age_s=300)
        active, reason = main._bench_lock_active()
        self.assertFalse(active)
        self.assertIn("no live markers", reason)


class TestTheCliKeepsAHold(unittest.TestCase):
    """``scripts/bench-lock.sh`` reaps by age too: it must count a hold as live, never remove it, and list it."""

    SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "bench-lock.sh")

    def setUp(self):
        import tempfile
        self.dir_path = tempfile.mkdtemp(prefix="bench-hold-cli-")
        self.hold = os.path.join(self.dir_path, "lane-money-pin.hold")
        with open(self.hold, "w") as f:
            f.write("why\n")
        ts = time.time() - 7 * 86400
        os.utime(self.hold, (ts, ts))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir_path, ignore_errors=True)

    def run_cli(self, verb):
        import subprocess
        env = dict(os.environ, PALACE_BENCH_LOCK_PATH=self.dir_path, PALACE_BENCH_LOCK_MAX_AGE_SECONDS="60",
                   PALACE_BENCH_MANAGE_EXTRACTOR="0", PALACE_BENCH_PID="4242")
        return subprocess.run(["bash", self.SCRIPT, verb], env=env, capture_output=True, text=True, timeout=30)

    def test_status_lists_the_hold_and_keeps_it(self):
        out = self.run_cli("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("lane-money-pin", out.stdout)
        self.assertIn("hold", out.stdout)
        self.assertTrue(os.path.exists(self.hold), "status reaped the hold")

    def test_status_names_the_wings_a_hold_keeps_the_diary_out_of(self):
        with open(self.hold, "w") as f:
            f.write("why\nwings: money, sdp_spending\n")
        out = self.run_cli("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("writes held: money, sdp_spending", out.stdout)

    def test_status_of_a_mining_only_hold_names_no_wings(self):
        out = self.run_cli("status")
        self.assertNotIn("writes held", out.stdout)

    def test_status_says_an_unreadable_hold_refuses_every_wing_write(self):
        # fail closed (Sen 2026-12-26 10:51, Oracle r1 M2 on #464): a daemon that cannot read a hold refuses every
        # wing write; status says so where an operator looks
        os.mkdir(os.path.join(self.dir_path, "lane-dir.hold"))  # a directory named like a hold: never readable
        out = self.run_cli("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        line = next(ln for ln in out.stdout.splitlines() if "lane-dir" in ln)
        self.assertIn("unreadable: every wing write refused", line)
        self.assertNotIn("unreadable", next(ln for ln in out.stdout.splitlines() if "lane-money-pin" in ln))

    def test_the_last_bench_out_leaves_mining_paused_while_a_hold_stands(self):
        self.assertEqual(self.run_cli("acquire").returncode, 0)
        out = self.run_cli("release")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(os.path.exists(self.hold), "release reaped the hold")
        self.assertTrue(os.path.isdir(self.dir_path), "release dropped the lock dir under a hold")
        self.assertNotIn("refcount now 0", out.stdout)
