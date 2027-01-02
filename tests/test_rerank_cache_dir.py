"""The FlashRank model lives in a daemon-owned directory, not FlashRank's default /tmp.

``flashrank.Ranker`` defaults ``cache_dir`` to ``/tmp``, a directory every user on the host can write to: a model
there can be swapped by anyone. ``rerank.py`` now passes ``PALACE_RERANK_CACHE_DIR`` (default
``~/.cache/palace-daemon/flashrank``), created 0700, and refuses one that already exists with group or other bits,
another owner, or as a symlink. A refusal is a load failure like any other: rerank is off, logged, not retried.

A stand-in ``flashrank`` module records what ``Ranker`` was given: no network and no model. One class runs
FlashRank's own loader instead, with the download answered from memory.
"""
import contextlib
import fcntl
import io
import json
import logging
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import rerank  # (daemon-root module, after the sys.path insert)


class _FakeFlashrank:
    def __init__(self):
        self.calls = []
        fake = self

        class Ranker:
            def __init__(self, **kwargs):
                fake.calls.append(kwargs)

        self.module = types.ModuleType("flashrank")
        self.module.Ranker = Ranker


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


class _Base(unittest.TestCase):
    """A stand-in flashrank, a private temp directory, and the ranker reset before and after."""

    def setUp(self):
        self.flashrank = _FakeFlashrank()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        os.chmod(self.base, 0o700)
        self._patches = [patch.dict(sys.modules, {"flashrank": self.flashrank.module})]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        rerank._ranker = None
        rerank._ranker_load_error = None
        self.addCleanup(self._reset)

    @staticmethod
    def _reset():
        rerank._ranker = None
        rerank._ranker_load_error = None

    def assertFresh(self, got, cache):
        """xreview r3 on #412: FlashRank is given a fresh directory the load made inside the cache (new inodes no
        descriptor kept from before can reach), never the cache itself."""
        self.assertIsNotNone(got)
        self.assertEqual(Path(got).parent, Path(cache), got)
        self.assertTrue(Path(got).name.startswith(".load-"), got)

    def _load(self, env):
        with patch.dict(os.environ, env):
            if "PALACE_RERANK_CACHE_DIR" not in env:
                os.environ.pop("PALACE_RERANK_CACHE_DIR", None)
            return rerank._get_ranker()


class TestTheRerankCacheDir(_Base):
    def test_the_ranker_is_given_the_configured_dir_created_0700(self):
        want = self.base / "models" / "flashrank"
        old = os.umask(0o022)  # a usual umask: a plain mkdir would give 0755
        try:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        finally:
            os.umask(old)
        self.assertIsNotNone(got, rerank._ranker_load_error)
        self.assertEqual(len(self.flashrank.calls), 1)
        self.assertFresh(self.flashrank.calls[0].get("cache_dir"), want)
        self.assertTrue(want.is_dir())
        self.assertEqual(_mode(want), 0o700)

    def test_the_default_is_under_the_daemons_own_cache_both_levels_0700(self):
        home = self.base / "home"
        home.mkdir(mode=0o700)
        old = os.umask(0o022)
        try:
            with patch("pathlib.Path.home", return_value=home):
                got = self._load({})
        finally:
            os.umask(old)
        want = home / ".cache" / "palace-daemon" / "flashrank"
        self.assertIsNotNone(got, rerank._ranker_load_error)
        self.assertFresh(self.flashrank.calls[0].get("cache_dir"), want)
        self.assertEqual(_mode(want), 0o700)
        self.assertEqual(_mode(want.parent), 0o700)
        self.assertNotEqual(self.flashrank.calls[0].get("cache_dir"), "/tmp")

    def test_an_existing_0700_dir_with_a_copied_model_is_refused_and_left_alone(self):
        # Review round 2: a model the daemon did not download may have been written to by anyone who held it before
        want = self.base / "flashrank"
        want.mkdir(mode=0o700)
        (want / "ms-marco-TinyBERT-L-2-v2").mkdir()
        (want / "ms-marco-TinyBERT-L-2-v2" / "config.json").write_text("{}")
        with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [])
        self.assertIn("not a model this daemon downloaded", "\n".join(logs.output))
        self.assertTrue((want / "ms-marco-TinyBERT-L-2-v2" / "config.json").is_file(), "the copy was deleted")

    def test_an_existing_dir_with_group_or_other_bits_is_refused_and_left_alone(self):
        for mode in (0o777, 0o755, 0o750, 0o701):
            with self.subTest(mode=f"{mode:04o}"):
                self._reset()
                self.flashrank.calls.clear()
                want = self.base / f"open-{mode:o}"
                want.mkdir()
                os.chmod(want, mode)
                with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
                    got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
                self.assertIsNone(got)
                self.assertEqual(self.flashrank.calls, [], "the ranker was loaded from a dir others can reach")
                self.assertEqual(_mode(want), mode, "the dir's mode was changed behind the operator's back")
                self.assertIn(f"{mode:04o}", "\n".join(logs.output))
                # a cached failure: the next call does not try again
                self.assertIsNone(self._load({"PALACE_RERANK_CACHE_DIR": str(want)}))
                self.assertEqual(self.flashrank.calls, [])

    def test_a_dir_owned_by_another_user_is_refused(self):
        # Only the cache itself has another owner (as a chown by root would leave it); the directories above it
        # are ours, so this is the cache's own owner check, not the one on its parents.
        want = self.base / "flashrank"
        want.mkdir(mode=0o700)
        real_lstat = os.lstat
        other = os.geteuid() + 1

        def lstat(path, *a, **k):
            st = real_lstat(path, *a, **k)
            if os.fspath(path) == str(want):
                fields = list(st)
                fields[stat.ST_UID] = other
                return os.stat_result(fields)
            return st

        with patch("os.lstat", lstat), \
                self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [])
        self.assertIn(f"{want}: it is owned by uid {other}", "\n".join(logs.output))

    def test_a_parent_owned_by_another_user_is_refused(self):
        parent = self.base / "theirs"
        parent.mkdir(mode=0o755)
        want = parent / "flashrank"
        want.mkdir(mode=0o700)
        real_lstat = os.lstat
        other = os.geteuid() + 1

        def fake_lstat(path, *a, **k):
            st = real_lstat(path, *a, **k)
            if os.fspath(path) == str(parent):
                fields = list(st)
                fields[stat.ST_UID] = other
                return os.stat_result(fields)
            return st

        with patch("os.lstat", fake_lstat), \
                self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [])
        self.assertIn(f"{parent}, is owned by uid {other}", "\n".join(logs.output))

    def test_a_symlink_is_refused_even_to_a_0700_dir(self):
        real = self.base / "real"
        real.mkdir(mode=0o700)
        link = self.base / "link"
        link.symlink_to(real)
        with self.assertLogs("palace-daemon.rerank", level="WARNING"):
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(link)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [])

    def test_a_refusal_says_to_restart_after_the_fix(self):
        # The failure is cached (not retried per request), so a chmod alone does not bring rerank back.
        want = self.base / "open"
        want.mkdir()
        os.chmod(want, 0o755)
        with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            self.assertIsNone(self._load({"PALACE_RERANK_CACHE_DIR": str(want)}))
        self.assertIn("restart", "\n".join(logs.output))

    def test_a_parent_others_can_write_without_the_sticky_bit_is_refused(self):
        # From such a parent another user can rename the checked directory and put their own in its place
        # between the check and the load.
        for mode in (0o777, 0o770, 0o757):
            with self.subTest(mode=f"{mode:04o}"):
                self._reset()
                self.flashrank.calls.clear()
                parent = self.base / f"parent-{mode:o}"
                parent.mkdir()
                os.chmod(parent, mode)
                want = parent / "flashrank"
                with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
                    got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
                self.assertIsNone(got)
                self.assertEqual(self.flashrank.calls, [])
                self.assertIn(str(parent), "\n".join(logs.output))
                self.assertFalse(want.exists(), "the cache was created under a directory that failed")

    def test_a_sticky_world_writable_parent_is_accepted(self):
        # The sticky bit (as on /tmp) keeps other users from renaming an entry they do not own.
        parent = self.base / "sticky"
        parent.mkdir()
        os.chmod(parent, 0o1777)
        want = parent / "flashrank"
        got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        self.assertIsNotNone(got, rerank._ranker_load_error)
        self.assertFresh(self.flashrank.calls[0].get("cache_dir"), want)

    def test_the_live_test_probe_looks_where_the_ranker_loads_from(self):
        sys.path.insert(0, os.path.join(_ROOT, "tests"))
        try:
            import _rerank_support
        finally:
            sys.path.remove(os.path.join(_ROOT, "tests"))
        want = self.base / "probe"
        with patch.dict(os.environ, {"PALACE_RERANK_CACHE_DIR": str(want)}):
            ok, why = _rerank_support.rerank_model_status(model="ms-marco-TinyBERT-L-2-v2")
        self.assertFalse(ok)
        self.assertIn(str(want), why)


class TestThePathIsCheckedAsTraversed(_Base):
    """Review round 1: ``os.stat`` followed a symlink above the cache, the check covered the lexical and the resolved
    ancestors rather than the directories actually traversed, and the directories were created before the check."""

    def refused(self, want, expect: str):
        with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(want)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [])
        self.assertIn(expect, "\n".join(logs.output))

    def test_a_symlink_above_the_cache_is_refused_even_to_a_safe_directory(self):
        real = self.base / "real"
        (real / "flashrank").mkdir(parents=True, mode=0o700)
        alias = self.base / "alias"
        alias.symlink_to(real)
        self.refused(alias / "flashrank", f"passes through a symlink, {alias}")

    def test_a_hop_through_a_directory_others_can_write_is_refused(self):
        # alias -> open/hop -> trusted: the open directory is neither a lexical nor a resolved ancestor of the cache
        trusted = self.base / "trusted"
        (trusted / "flashrank").mkdir(parents=True, mode=0o700)
        opened = self.base / "open"
        opened.mkdir()
        os.chmod(opened, 0o777)
        (opened / "hop").symlink_to(trusted)
        alias = self.base / "alias"
        alias.symlink_to(opened / "hop")
        self.refused(alias / "flashrank", "passes through a symlink")

    def test_a_dot_dot_is_refused(self):
        # open/../trusted/flashrank: normalising it away would skip the open directory the kernel walks through
        (self.base / "trusted" / "flashrank").mkdir(parents=True, mode=0o700)
        opened = self.base / "open"
        opened.mkdir()
        os.chmod(opened, 0o777)
        self.refused(f"{opened}/../trusted/flashrank", "without '..'")

    def test_a_relative_path_is_refused(self):
        self.refused("relative/flashrank", "must be an absolute path")

    def test_nothing_is_created_under_a_directory_that_fails(self):
        opened = self.base / "open"
        opened.mkdir()
        os.chmod(opened, 0o777)
        self.refused(opened / "new" / "flashrank", str(opened))
        self.assertFalse((opened / "new").exists())

    def test_the_directories_it_creates_are_0700(self):
        want = self.base / "a" / "b" / "flashrank"
        old = os.umask(0o022)
        try:
            self.assertIsNotNone(self._load({"PALACE_RERANK_CACHE_DIR": str(want)}), rerank._ranker_load_error)
        finally:
            os.umask(old)
        for d in (self.base / "a", self.base / "a" / "b", want):
            self.assertEqual(_mode(d), 0o700, d)


class TestOneLoadAtATime(_Base):
    """CodeRabbit on #412 (architecture): two daemons of one account share the default cache, and the daemon lock
    is per port. One that checks the cache while the other's download is unrecorded refuses it, so the check,
    the download and the manifest are one step under a lock in the cache."""

    def test_the_load_holds_a_lock_in_the_cache(self):
        import fcntl

        cache = self.base / "flashrank"
        held = []

        class Ranker:
            def __init__(self, **kwargs):
                fd = os.open(cache / ".load.lock", os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
                finally:
                    os.close(fd)

        self.flashrank.module.Ranker = Ranker
        self.assertIsNotNone(self._load({"PALACE_RERANK_CACHE_DIR": str(cache)}), rerank._ranker_load_error)
        self.assertEqual(held, [True], "another daemon could check the cache during this load")

    def test_a_second_daemon_waits_for_a_download_in_progress(self):
        """CodeRabbit on #412 (round 4): the contents were scanned before the lock, so a second daemon saw the
        first one's download under umask 000 before it was tightened, and cached a load failure."""
        import fcntl
        import threading

        cache = self.base / "flashrank"
        model_dir = cache / rerank._RERANK_MODEL
        model_dir.mkdir(parents=True)
        os.chmod(cache, 0o700)
        part = model_dir / "model.onnx"
        part.write_bytes(b"half a download")
        os.chmod(part, 0o666)  # the first daemon's download, not yet tightened
        fd = os.open(cache / ".load.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)  # the first daemon's load
        result = []
        env = {"PALACE_RERANK_CACHE_DIR": str(cache)}
        reached = threading.Event()
        real_lock = rerank._cache_lock

        @contextlib.contextmanager
        def cache_lock(path):
            reached.set()  # the second load is at the lock (CodeRabbit on #412: not a fixed join)
            with real_lock(path):
                yield

        second = threading.Thread(target=lambda: result.append(self._load(env)), daemon=True)
        lock_patch = patch.object(rerank, "_cache_lock", cache_lock)
        lock_patch.start()
        self.addCleanup(lock_patch.stop)
        try:
            second.start()
            self.assertTrue(reached.wait(5), f"the second load never reached the lock: {rerank._ranker_load_error}")
            second.join(0.3)
            self.assertTrue(second.is_alive(), f"the second daemon did not wait: {rerank._ranker_load_error}")
            os.chmod(part, 0o644)  # the first daemon finishes: tightened and recorded
            rerank._write_manifest(cache, rerank._RERANK_MODEL)
        finally:
            os.close(fd)
            second.join(5)
        self.assertEqual(len(result), 1)
        self.assertIsNotNone(result[0], rerank._ranker_load_error)

    def _a_held_lock_is_refused_without_waiting(self, make_lock):
        import fcntl
        import threading

        cache = self.base / "flashrank"
        cache.mkdir()
        os.chmod(cache, 0o700)
        lock = cache / ".load.lock"
        make_lock(lock)
        fd = os.open(lock, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)  # whoever left it holds it
        self.addCleanup(os.close, fd)
        result = []
        env = {"PALACE_RERANK_CACHE_DIR": str(cache)}
        loader = threading.Thread(target=lambda: result.append(self._load(env)), daemon=True)
        loader.start()
        loader.join(5)
        self.assertFalse(loader.is_alive(), "the load waited on a lock file it had not checked")
        self.assertEqual(result, [None])
        self.assertIn(".load.lock", rerank._ranker_load_error or "")

    def test_a_lock_file_others_can_write_is_refused_before_waiting(self):
        """CodeRabbit on #412 (5052357816): the chain-only walk let the loader wait on a .load.lock another user
        could have made and still hold, in a cache that was exposed before its mode was fixed."""

        def make_lock(lock):
            os.close(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600))
            os.chmod(lock, 0o666)

        self._a_held_lock_is_refused_without_waiting(make_lock)

    def test_a_hard_linked_lock_file_is_refused_before_waiting(self):
        def make_lock(lock):
            os.close(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600))
            os.link(lock, self.base / "elsewhere.lock")

        self._a_held_lock_is_refused_without_waiting(make_lock)

    def test_a_lock_held_past_the_deadline_fails_closed(self):
        """xreview r3 on #412 (finding 2): a descriptor kept from a time the lock was readable holds an exclusive
        flock on a 0600 lock that passes every check (Linux allows it on a read-only descriptor), and the load
        waited forever. The wait is bounded (PALACE_RERANK_LOCK_WAIT_S) and the load fails closed."""
        import fcntl
        import threading

        cache = self.base / "flashrank"
        cache.mkdir()
        os.chmod(cache, 0o700)
        lock = cache / ".load.lock"
        os.close(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600))
        fd = os.open(lock, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        result = []
        env = {"PALACE_RERANK_CACHE_DIR": str(cache), "PALACE_RERANK_LOCK_WAIT_S": "0.3"}
        loader = threading.Thread(target=lambda: result.append(self._load(env)), daemon=True)
        loader.start()
        loader.join(5)
        self.assertFalse(loader.is_alive(), "the load waited past its deadline")
        self.assertEqual(result, [None])
        self.assertIn("held", rerank._ranker_load_error or "")
        self.assertEqual(self.flashrank.calls, [])

    def _lock_on_a_clock(self, wait: str, free_at: float, overshoot: float = 0.0, acquire_takes: float = 0.0):
        """``_cache_lock`` on a fake clock: the holder lets go at ``free_at``; returns the sleeps taken and the
        error (None if the lock was taken)."""
        cache = self.base / "flashrank"
        cache.mkdir()
        os.chmod(cache, 0o700)
        clock, sleeps = [0.0], []

        def sleep(s):
            sleeps.append(s)
            clock[0] += s + overshoot  # a real sleep can wake late

        self.tries = []

        def flock(fd, op):
            if op & fcntl.LOCK_UN:
                return
            self.tries.append(clock[0])
            if clock[0] < free_at:
                raise BlockingIOError
            clock[0] += acquire_takes  # descheduled inside a successful try

        fake = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
        with patch.dict(os.environ, {"PALACE_RERANK_LOCK_WAIT_S": wait}), \
                patch.object(rerank, "_time", fake), patch.object(rerank.fcntl, "flock", flock):
            try:
                with rerank._cache_lock(cache):
                    pass
            except rerank.CacheDirError as exc:
                return sleeps, exc
        return sleeps, None

    def test_a_lock_freed_after_the_deadline_is_not_taken(self):
        """xreview r4 on #412 (finding 2): with a 0.01 s wait the first failed try slept the whole 0.05 s poll and
        the next try took a lock freed at 0.03 s, past the deadline. A sleep never runs past the deadline, and
        no try is made once it has passed: the load fails closed."""
        sleeps, err = self._lock_on_a_clock("0.01", free_at=0.03)
        self.assertIsNotNone(err, "the lock was taken after the deadline")
        self.assertIn("held", str(err))
        self.assertLessEqual(sum(sleeps), 0.01 + 1e-9, sleeps)

    def test_no_try_is_made_after_a_sleep_that_woke_past_the_deadline(self):
        sleeps, err = self._lock_on_a_clock("0.01", free_at=0.0105, overshoot=0.001)
        self.assertIsNotNone(err, "a try was made after the deadline")
        self.assertTrue(all(at <= 0.01 for at in self.tries), self.tries)

    def test_a_lock_acquired_past_the_deadline_is_let_go(self):
        """xreview r5 on #412 (finding 1): a try that passed the deadline check and was descheduled until after the
        deadline took the lock. A lock acquired after the deadline, on any try but the first, is let go and the load
        fails closed."""
        sleeps, err = self._lock_on_a_clock("0.01", free_at=0.005, acquire_takes=0.02)
        self.assertIsNotNone(err, "a lock acquired after the deadline was kept")
        self.assertIn("held", str(err))

    def test_a_first_try_that_takes_long_still_holds(self):
        sleeps, err = self._lock_on_a_clock("0", free_at=0.0, acquire_takes=0.02)
        self.assertIsNone(err)

    def test_a_zero_wait_still_tries_once(self):
        sleeps, err = self._lock_on_a_clock("0", free_at=0.0)
        self.assertIsNone(err)
        self.assertEqual(sleeps, [])

    def test_a_lock_freed_before_the_deadline_is_taken(self):
        sleeps, err = self._lock_on_a_clock("0.2", free_at=0.12)
        self.assertIsNone(err)
        self.assertLessEqual(sum(sleeps), 0.2 + 1e-9, sleeps)

    def test_the_probe_checks_an_existing_lock_as_the_loader_does(self):
        """xreview r3 on #412 (finding 5): the read-only probe validates a lock that is there (and makes none)."""
        cache = self.base / "flashrank"
        cache.mkdir()
        os.chmod(cache, 0o700)
        rerank.check_cache_dir(cache)  # the control: no lock, nothing refused
        self.assertFalse((cache / ".load.lock").exists(), "the probe made a lock")
        os.close(os.open(cache / ".load.lock", os.O_RDWR | os.O_CREAT, 0o600))
        os.chmod(cache / ".load.lock", 0o640)  # group bits pass the content check; only the lock's own check refuses
        with self.assertRaises(rerank.CacheDirError):
            rerank.check_cache_dir(cache)

    def test_nothing_in_the_cache_is_read_before_the_lock(self):
        """CodeRabbit on #412 (round 4): only the chain to the cache is checked before the lock (the lock lives
        in it); what the cache holds is read only under the lock, where no other load is changing it."""
        import fcntl

        cache = self.base / "flashrank"
        unlocked = []
        real = rerank._check_inside

        def check_inside(path, euid):
            fd = os.open(cache / ".load.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                unlocked.append(True)
            except BlockingIOError:
                unlocked.append(False)
            finally:
                os.close(fd)
            return real(path, euid)

        with patch.object(rerank, "_check_inside", check_inside):
            self.assertIsNotNone(self._load({"PALACE_RERANK_CACHE_DIR": str(cache)}), rerank._ranker_load_error)
        self.assertTrue(unlocked, "the cache's contents were never checked")
        self.assertNotIn(True, unlocked, "the cache's contents were read with no lock held")


class TestTheDeterminismProbe(_Base):
    """CodeRabbit on #412 (architecture): the probe stands in for the daemon's first load after a restart, so it
    loads the model the way the daemon does, from the daemon's checked cache."""

    def test_the_probe_loads_from_the_daemons_cache(self):
        import importlib.util

        cache = self.base / "flashrank"

        class Ranker:
            def __init__(self, **kwargs):
                fake.calls.append(kwargs)

            def rerank(self, request):
                return [{"id": p["id"], "score": 0.0} for p in request.passages]

        fake = self.flashrank
        fake.module.Ranker = Ranker
        fake.module.RerankRequest = lambda query, passages: types.SimpleNamespace(query=query, passages=passages)
        spec = importlib.util.spec_from_file_location(
            "rerank_determinism_probe", Path(rerank.__file__).parent / "scripts" / "evals" / "rerank_determinism_probe.py")
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        with patch.dict(os.environ, {"PALACE_RERANK_CACHE_DIR": str(cache)}):
            probe._rerank_once()
        self.assertEqual(len(fake.calls), 1)
        self.assertFresh(fake.calls[0].get("cache_dir"), cache)


class TestTheFingerprintIsBounded(_Base):
    """xreview r5 on #412: the walk and the reads stop at their bounds instead of reaching them afterwards."""

    def model(self, files: int, size: int = 0) -> Path:
        where = self.base / "model"
        where.mkdir(mode=0o700)
        for i in range(files):
            (where / f"f{i:04d}").write_bytes(b"x" * size)
        return where

    # finding 2: every name in a directory was listed before the entry bound was counted, so a directory given many
    # entries through a kept descriptor was read whole, under the lock
    def test_the_walk_stops_at_the_entry_bound_without_listing_the_rest(self):
        where = self.model(200)
        recorded = {f"f{i:04d}": {"size": 0} for i in range(200)}
        pulled = []
        real = os.scandir

        class Counting:
            def __init__(self, it):
                self.it = it

            def __enter__(self):
                self.it.__enter__()
                return self

            def __exit__(self, *a):
                return self.it.__exit__(*a)

            def __iter__(self):
                for e in self.it:
                    pulled.append(e.name)
                    yield e

        with patch.object(rerank, "_TREE_MAX", 50), \
                patch.object(rerank.os, "scandir", lambda p: Counting(real(p))):
            with self.assertRaises(rerank._Changed) as cm:
                rerank._fingerprint(where, recorded)
        self.assertIn("more than 50 entries", str(cm.exception))
        self.assertLessEqual(len(pulled), 51, "names past the bound were listed")

    # finding 6: a 1 MiB read was made before the size was compared, so up to 1 MiB past the recorded size was read
    def test_no_more_than_one_byte_past_the_recorded_size_is_read(self):
        where = self.model(1, size=3 << 20)
        recorded = {"f0000": {"size": 4}}
        got = []
        real = os.read

        def counting(fd, n):
            data = real(fd, n)
            got.append(len(data))
            return data

        with patch.object(rerank.os, "read", counting):
            with self.assertRaises(rerank._Changed):
                rerank._fingerprint(where, recorded)
        self.assertLessEqual(sum(got), 5, got)


class TestNothingInsideLeadsOut(_Base):
    """Review round 1: only the cache's root was checked, so a model directory or file inside it could be a symlink
    to a model anyone can replace."""

    MODEL = "ms-marco-TinyBERT-L-2-v2"

    def setUp(self):
        super().setUp()
        self.cache = self.base / "flashrank"
        self.cache.mkdir(mode=0o700)
        self.outside = self.base / "outside"
        (self.outside / self.MODEL).mkdir(parents=True)
        (self.outside / self.MODEL / "config.json").write_text("{}")

    def refused(self, expect: str):
        with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            got = self._load({"PALACE_RERANK_CACHE_DIR": str(self.cache)})
        self.assertIsNone(got)
        self.assertEqual(self.flashrank.calls, [], "the ranker was loaded from a cache that leads outside")
        self.assertIn(expect, "\n".join(logs.output))

    def model_dir(self) -> Path:
        d = self.cache / self.MODEL
        d.mkdir()
        return d

    def test_a_model_directory_that_is_a_symlink_is_refused(self):
        (self.cache / self.MODEL).symlink_to(self.outside / self.MODEL)
        self.refused(f"holds a symlink, {self.cache / self.MODEL}")

    def test_a_model_file_that_is_a_symlink_is_refused(self):
        (self.model_dir() / "config.json").symlink_to(self.outside / self.MODEL / "config.json")
        self.refused("holds a symlink")

    def test_a_symlink_where_the_download_is_staged_is_refused(self):
        # FlashRank writes <model>.zip into the cache before extracting it: a link there would be written through
        (self.cache / f"{self.MODEL}.zip").symlink_to(self.outside / "planted.zip")
        self.refused("holds a symlink")

    def test_a_hard_linked_file_is_refused(self):
        os.link(self.outside / self.MODEL / "config.json", self.model_dir() / "config.json")
        self.refused("2 hard links")

    def test_a_file_anyone_can_write_is_refused(self):
        f = self.model_dir() / "config.json"
        f.write_text("{}")
        os.chmod(f, 0o666)
        self.refused("anyone can write to it")

    def test_a_file_owned_by_another_user_is_refused(self):
        f = self.model_dir() / "config.json"
        f.write_text("{}")
        real_lstat, other = os.lstat, os.geteuid() + 1

        def lstat(path, *a, **k):
            st = real_lstat(path, *a, **k)
            if os.fspath(path) == str(f):
                fields = list(st)
                fields[stat.ST_UID] = other
                return os.stat_result(fields)
            return st

        with patch("os.lstat", lstat):
            self.refused(f"owned by uid {other}")

    def test_more_entries_than_the_bound_are_refused(self):
        d = self.model_dir()
        for i in range(4):
            (d / f"f{i}").write_text("x")
        with patch.object(rerank, "_TREE_MAX", 3):
            self.refused("more than 3 entries")

    def test_a_model_moved_in_with_a_descriptor_still_open_is_refused(self):
        # Review round 2, findings 2 and 3: a group member opens the old model for writing while it is in /tmp, then
        # the tree is moved into the 0700 cache. Owner, modes, types and link counts all pass, and the descriptor
        # still writes. Only refusing a tree the daemon did not download keeps it out of the load.
        src = self.outside / self.MODEL
        os.chmod(src, 0o775)
        f = src / "config.json"
        os.chmod(f, 0o664)
        fd = os.open(f, os.O_WRONLY)
        self.addCleanup(os.close, fd)
        os.rename(src, self.cache / self.MODEL)
        self.refused("not a model this daemon downloaded")
        os.write(fd, b"planted")
        self.assertEqual((self.cache / self.MODEL / "config.json").read_text(), "planted")


class TestACheckThatCannotRun(_Base):
    """Review round 1: a check that raises OSError (unreadable, gone) must leave rerank off like a refusal."""

    def test_the_ranker_is_not_built_the_failure_is_logged_once_and_not_retried(self):
        want = self.base / "flashrank"
        want.mkdir(mode=0o700)
        real_lstat, tries = os.lstat, []

        def lstat(path, *a, **k):
            if os.fspath(path) == str(want):
                tries.append(1)
                raise PermissionError(13, "Permission denied", str(want))
            return real_lstat(path, *a, **k)

        with patch("os.lstat", lstat), self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            self.assertIsNone(self._load({"PALACE_RERANK_CACHE_DIR": str(want)}))
            self.assertIsNone(self._load({"PALACE_RERANK_CACHE_DIR": str(want)}))
        self.assertEqual(self.flashrank.calls, [])
        self.assertEqual(len(tries), 1, "the check was retried")
        self.assertEqual(len([line for line in logs.output if "FlashRank disabled" in line]), 1)
        self.assertIn("PermissionError", logs.output[0])


_AUDITED = ("open", "os.mkdir", "os.remove", "os.rename", "os.replace", "os.symlink", "os.link", "os.chmod",
            "socket.__new__", "socket.connect", "socket.getaddrinfo")
# The two-path events: every path argument is checked, not only the first (review round 2, finding 4)
_TWO_PATHS = ("os.rename", "os.replace", "os.symlink", "os.link")
_EVENTS: list = []
_LISTENING = [False]


def _audit(event, args):
    if _LISTENING[0] and event in _AUDITED:
        _EVENTS.append((event, args))


sys.addaudithook(_audit)  # cannot be removed; it records only while a test listens


class _Download:
    def __init__(self, data: bytes):
        self.data = data
        self.headers = {"content-length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        for i in range(0, len(self.data), chunk_size):
            yield self.data[i:i + chunk_size]


class TestTheRealLoaderStaysInTheCache(unittest.TestCase):
    """FlashRank's own ``Ranker`` (the pinned version), not a stand-in. The download is answered from memory with a
    zip of the model's files and the ONNX session is stubbed (the bytes are not a real model), so what ONNX Runtime
    itself would read is not observed; nor are reads a native library makes, which Python's audit hooks do not see.
    What is observed: every path Python opens, creates, renames, links or removes is inside the cache or under
    the allowlisted roots (the interpreter's prefixes and site-packages, and the repository); no socket is created; the model is downloaded only when it is missing; and a
    model is loaded again only as the daemon downloaded it."""

    def setUp(self):
        try:
            import flashrank  # noqa: F401
            from tokenizers import Tokenizer, models
        except ImportError as exc:  # pragma: no cover - flashrank is a deploy dependency
            self.skipTest(f"flashrank is not installed ({exc.name})")
        self.loader = sys.modules["flashrank.Ranker"]  # the module; the package's ``Ranker`` attribute is the class
        self.model = rerank._RERANK_MODEL
        if self.model not in self.loader.model_file_map:
            self.skipTest(f"{self.model} is not one of FlashRank's models")
        tok = Tokenizer(models.WordLevel({"[PAD]": 0, "[UNK]": 1}, unk_token="[UNK]"))
        files = {
            self.loader.model_file_map[self.model]: "stand-in bytes, never parsed",
            "config.json": json.dumps({"pad_token_id": 0}),
            "tokenizer_config.json": json.dumps({"model_max_length": 512, "pad_token": "[PAD]"}),
            "special_tokens_map.json": json.dumps({"pad_token": "[PAD]", "unk_token": "[UNK]"}),
            "tokenizer.json": tok.to_str(),
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, data in files.items():
                z.writestr(f"{self.model}/{name}", data)
        self.zip = buf.getvalue()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.chmod(tmp.name, 0o700)
        self.cache = Path(tmp.name) / "flashrank"
        self.urls, self.sessions = [], []
        root = logging.getLogger()
        saved = (root.handlers[:], root.level)  # the loader calls logging.basicConfig: put the root logger back

        def restore():
            root.handlers[:] = saved[0]
            root.setLevel(saved[1])

        self.addCleanup(restore)
        self.addCleanup(_Base._reset)
        _Base._reset()

    def load(self, ok=True, session=None):
        def get(url, stream=False):
            self.urls.append(url)
            return _Download(self.zip)

        def record(path, *a, **k):
            self.sessions.append(path)
            return session(path) if session else object()

        _EVENTS.clear()
        with patch.dict(os.environ, {"PALACE_RERANK_CACHE_DIR": str(self.cache)}), \
                patch.object(self.loader.requests, "get", get), \
                patch.object(self.loader.ort, "InferenceSession", record), \
                contextlib.redirect_stderr(io.StringIO()):  # the download's progress bar
            _LISTENING[0] = True
            try:
                ranker = rerank._get_ranker()
            finally:
                _LISTENING[0] = False
        if ok:
            self.assertIsNotNone(ranker, rerank._ranker_load_error)
        else:
            self.assertIsNone(ranker)
        return ranker, list(_EVENTS)

    def reload_refused(self, expect: str):
        _Base._reset()
        with self.assertLogs("palace-daemon.rerank", level="WARNING") as logs:
            self.load(ok=False)
        self.assertIn(expect, "\n".join(logs.output))
        self.assertEqual(len(self.sessions), 1, "the changed model was loaded")

    @staticmethod
    def interpreter_roots() -> list:
        import site
        roots = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix, _ROOT}
        roots.update(site.getsitepackages() + [site.getusersitepackages()])
        return [os.path.realpath(r) for r in roots]

    def inside(self, path) -> bool:
        real, cache = os.path.realpath(os.fsdecode(path)), os.path.realpath(self.cache)
        return real == cache or real.startswith(cache + os.sep)

    def test_it_writes_and_reads_the_model_only_in_the_cache_and_opens_no_socket(self):
        ranker, events = self.load()
        self.assertEqual(self.urls, [self.loader.model_url.format(self.model)])
        self.assertEqual(len(self.sessions), 1)
        self.assertTrue(self.inside(self.sessions[0]))
        self.assertEqual(Path(self.sessions[0]).name, self.loader.model_file_map[self.model])
        self.assertTrue(self.inside(ranker.model_dir))
        self.assertEqual([p.name for p in self.cache.iterdir() if p.name.startswith(".load-")], [],
                         "a fresh load directory was left behind")
        self.assertEqual([e for e in events if e[0].startswith("socket.")], [])
        paths = [(event, args) for event, args in events
                 if not event.startswith("socket.") and not isinstance(args[0], int)]
        writes = [a for event, args in paths if event in _TWO_PATHS for a in args[:2]]
        writes += [args[0] for event, args in paths if event not in _TWO_PATHS and event != "open"]
        writes += [args[0] for event, args in paths if event == "open"
                   and (any(c in (args[1] or "") for c in "wax+") or (args[2] or 0) & (os.O_WRONLY | os.O_RDWR))]
        self.assertTrue(writes, "the audit hook saw no write: it is not listening")  # the positive control
        self.assertEqual([w for w in writes if not self.inside(w)], [])
        reads = [args[0] for event, args in paths if event == "open"]
        self.assertTrue([r for r in reads if self.inside(r)], "no read inside the cache was seen")
        roots = self.interpreter_roots()

        def installed(path) -> bool:
            real = os.path.realpath(os.fsdecode(path))
            return any(real == r or real.startswith(r + os.sep) for r in roots)

        self.assertEqual([r for r in reads if not self.inside(r) and not installed(r)], [])
        self.assertFalse((self.cache / f"{self.model}.zip").exists(), "the staged zip was left behind")

    def test_a_cached_model_is_not_downloaded_again(self):
        self.load()
        _Base._reset()
        self.load()
        self.assertEqual(len(self.urls), 1)
        self.assertEqual(len(self.sessions), 2)

    def model_file(self, name="config.json") -> Path:
        return self.cache / self.model / name

    def test_the_download_is_recorded_in_a_manifest_only_the_daemon_can_read(self):
        self.load()
        manifest = self.cache / f"{self.model}.manifest.json"
        self.assertEqual(_mode(manifest), 0o600)
        names = sorted(json.loads(manifest.read_text())["files"])
        self.assertEqual(names, sorted(p.name for p in (self.cache / self.model).iterdir()))

    def test_a_model_written_to_after_its_download_is_refused(self):
        self.load()
        with open(self.model_file(), "r+") as f:  # the same inode, new bytes
            f.write('{"pad_token_id": 1}')
        self.reload_refused("changed since this daemon downloaded it")

    def test_a_model_file_replaced_after_its_download_is_refused(self):
        self.load()
        f = self.model_file()
        twin = f.with_name("twin")
        twin.write_bytes(f.read_bytes())  # the same bytes in a new inode, which may have been held open elsewhere
        os.replace(twin, f)
        self.reload_refused("changed since this daemon downloaded it")

    def test_a_file_added_after_its_download_is_refused(self):
        self.load()
        self.model_file("vocab.txt").write_text("[PAD]\n")
        self.reload_refused("changed since this daemon downloaded it")

    # xreview r3 on #412 (finding 4): a writer that kept a descriptor on a recorded model file can change it after
    # every check. The ranker loads a fresh copy whose bytes were hashed as they were written, so the change never
    # reaches the load
    def test_a_write_after_the_check_never_reaches_the_load(self):
        self.load()
        name = self.loader.model_file_map[self.model]
        original = (self.cache / self.model / name).read_bytes()
        fd = os.open(self.cache / self.model / name, os.O_WRONLY)
        self.addCleanup(os.close, fd)
        seen = []

        def session(path):
            os.pwrite(fd, b"planted", 0)  # after every check, before the session reads the model
            seen.append(Path(path).read_bytes())
            return object()

        _Base._reset()
        self.load(session=session)
        self.assertEqual(seen, [original], "bytes written after the check reached the load")

    # the copy binds the load to the manifest by itself: a write that lands between the manifest check and the
    # copy is refused by the copy's own hash, so nothing the check did not see is loaded
    def test_a_write_between_the_check_and_the_copy_is_refused(self):
        self.load()
        fd = os.open(self.model_file(), os.O_WRONLY)
        self.addCleanup(os.close, fd)
        real = rerank._check_model

        def check_then_write(path, model):
            present = real(path, model)
            os.pwrite(fd, b"planted", 0)
            return present

        with patch.object(rerank, "_check_model", check_then_write):
            self.reload_refused("changed since this daemon downloaded it")

    # CodeRabbit 5053836634: a writer that kept a descriptor can grow a recorded file (sparse) after the check. The
    # copy refuses at the first byte past the recorded size, never writing the growth under the daemon's uid
    def test_a_file_grown_after_the_check_is_refused_before_its_growth_is_copied(self):
        self.load()
        # the file the copy reaches last, so the files before it are written and the counter is seen to work
        names = list(json.loads((self.cache / f"{self.model}.manifest.json").read_bytes())["files"])
        f = self.model_file(names[-1])
        fd = os.open(f, os.O_WRONLY)
        self.addCleanup(os.close, fd)
        grow = 8 << 20
        recorded = os.stat(f).st_size
        real, real_write = rerank._check_model, os.write
        written, to_file = [], []

        def check_then_grow(path, model):
            present = real(path, model)
            os.ftruncate(fd, os.fstat(fd).st_size + grow)  # a hole: no bytes on disk until something copies it
            return present

        def counting_write(fd_, data):
            n = real_write(fd_, data)
            written.append(n)
            if os.readlink(f"/proc/self/fd/{fd_}").endswith(f"/{self.model}/{f.name}"):
                to_file.append(n)
            return n

        with patch.object(rerank, "_check_model", check_then_grow), patch.object(rerank.os, "write", counting_write):
            self.reload_refused("changed since this daemon downloaded it")
        self.assertTrue(written, "no write was seen: the counter cannot see the copy")
        # CodeRabbit 5054170569: the bound is the recorded size, not the growth (one chunk past it is a breach)
        self.assertLessEqual(sum(to_file), recorded, "bytes past the recorded size were written")

    # a fresh load directory a crashed load left (here a download under umask 000, never tightened) is removed by
    # the next load under the lock, not refused as cache content
    def test_a_fresh_directory_a_crash_left_is_removed(self):
        self.cache.mkdir(mode=0o700)
        left = self.cache / ".load-crashed" / self.model
        left.mkdir(parents=True)
        (left / "config.json").write_text("{}")
        os.chmod(left / "config.json", 0o666)
        self.load()
        self.assertFalse((self.cache / ".load-crashed").exists())

    # xreview r3 on #412 (finding 3): a staged zip already in the cache (a failed download, or one moved in with a
    # writer still holding it) is never what FlashRank downloads into: a fresh download goes to a new directory
    def test_a_staged_zip_already_in_the_cache_is_never_opened(self):
        self.cache.mkdir(mode=0o700)
        staged = self.cache / f"{self.model}.zip"
        staged.write_bytes(b"not the download")
        os.chmod(staged, 0o664)
        _, events = self.load()
        opened = [os.path.realpath(os.fsdecode(args[0])) for event, args in events
                  if event == "open" and not isinstance(args[0], int)]
        self.assertTrue(opened, "the audit hook saw no open")
        self.assertNotIn(os.path.realpath(staged), opened)
        self.assertEqual(len(self.urls), 1)

    def test_a_model_downloaded_under_umask_002_loads_again(self):
        # Group bits on files the daemon made inside its 0700 chain are harmless: no one else ever reached them
        old = os.umask(0o002)
        try:
            self.load()
            self.assertTrue(_mode(self.model_file()) & 0o020, "the positive control: the download is group-writable")
            _Base._reset()
            self.load()
        finally:
            os.umask(old)
        self.assertEqual(len(self.urls), 1)

    # CodeRabbit on #412 (5051991538): a manifest others could have written is no record of the daemon's download
    def test_a_group_writable_manifest_is_refused(self):
        self.load()
        os.chmod(self.cache / f"{self.model}.manifest.json", 0o660)
        self.reload_refused("manifest")

    # CodeRabbit 5054170562: a negative recorded size passed the manifest's type check and reached os.read as a
    # count out of range (OverflowError), which the probe does not catch. It is refused as a bad manifest
    def test_a_negative_recorded_size_is_refused(self):
        self.load()
        m = self.cache / f"{self.model}.manifest.json"
        body = json.loads(m.read_bytes())
        for rel in body["files"]:
            body["files"][rel]["size"] = -(1 << 100)
        fd = os.open(m, os.O_WRONLY | os.O_TRUNC)  # the same inode, mode and link count
        try:
            os.write(fd, json.dumps(body).encode())
        finally:
            os.close(fd)
        with self.assertRaises(rerank.CacheDirError):
            rerank.check_cache_dir(self.cache, self.model)
        self.reload_refused("manifest")

    # CodeRabbit on #412 (5051991545): os.write may write part of the body; the manifest is written whole
    def test_a_short_write_still_records_the_whole_manifest(self):
        real = os.write

        def short(fd, data):
            return real(fd, bytes(data)[:16])

        with patch.object(rerank.os, "write", short):
            self.load()
        _Base._reset()
        self.load()
        self.assertEqual(len(self.urls), 1)

    # CodeRabbit on #412 (5051991546): a download under umask 000 is recorded only after its modes pass the next
    # start's checks, so it loads again instead of being refused and downloaded once more
    def test_a_model_downloaded_under_umask_000_loads_again(self):
        old = os.umask(0)
        try:
            self.load()
            _Base._reset()
            self.load()
        finally:
            os.umask(old)
        self.assertEqual(len(self.urls), 1)
        for where in [self.cache / self.model, *(self.cache / self.model).rglob("*")]:
            self.assertFalse(_mode(where) & 0o002, f"{where} is writable by anyone")

    def reload_bounded(self, after_inside, limit=20.0, detail=""):
        """Reload with ``after_inside(path)`` run right after the cache's content check, in a forked child that is
        killed if it has not answered within ``limit`` seconds. A read, an open or any other step that blocks fails
        the test instead of hanging it, and nothing outlives the call: the patches live and die in the child, the
        parent's are never touched (CodeRabbit 5054222630, xreview r6 LOW 5 on #412). The kill reaches the child's pid,
        not a process group: enough because the reload runs in-process and starts nothing; an ``after_inside`` that
        spawns a process would need ``os.setsid()`` in the child and ``os.killpg`` here (review 8269148810, nit 2)."""
        import multiprocessing

        _Base._reset()
        ctx = multiprocessing.get_context("fork")
        receive, send = ctx.Pipe(duplex=False)

        def child():
            real = rerank._check_inside

            def check_then(path, euid):
                real(path, euid)
                if Path(path) == self.cache:
                    after_inside(path)

            try:
                with patch.object(rerank, "_check_inside", check_then):
                    self.load(ok=False)
                send.send(("done", rerank._ranker_load_error, len(self.sessions)))
            except BaseException as exc:  # noqa: BLE001 - reported to the parent, which fails the test with it
                send.send(("raised", f"{type(exc).__name__}: {exc}", len(self.sessions)))
            finally:
                send.close()
                os._exit(0)

        proc = ctx.Process(target=child, daemon=True)
        proc.start()
        send.close()
        result = None
        try:
            if receive.poll(limit):
                try:
                    result = receive.recv()
                except EOFError:
                    result = ("raised", f"the child exited without an answer (exit code {proc.exitcode})", None)
        finally:
            receive.close()
            if result is not None:
                proc.join(5.0)  # it answered: give it a moment to exit on its own
            if proc.is_alive():
                proc.kill()  # no answer by the limit (or no exit after one): end it now
                proc.join()
        self.assertIsNotNone(result, f"the reload did not finish within {limit:g} s (its child was killed)")
        kind, error, sessions = result
        self.assertEqual(kind, "done", error)
        self.assertIn("changed since this daemon downloaded it", error or "")
        self.assertIn(detail, error or "")
        self.assertEqual(sessions, 1, "the changed model was loaded")

    # xreview r4 on #412 (finding 3): the manifest check's fingerprint opened a file by path and read it to EOF. A
    # FIFO put in a recorded file's place (through a kept descriptor on a once group-writable model directory)
    # between the content check and the fingerprint blocked the load, under the lock, for ever
    def test_a_fifo_put_in_before_the_fingerprint_is_refused_without_blocking(self):
        self.load()
        f = self.model_file()

        def swap(_path):
            os.unlink(f)
            os.mkfifo(f, 0o600)

        self.reload_bounded(swap, detail="config.json is not a regular file")

    # xreview r4 on #412 (finding 3): a recorded file grown (sparse) before the fingerprint was hashed to its new
    # end. The fingerprint stops at the first byte past the recorded size
    def test_a_file_grown_before_the_fingerprint_is_read_only_to_its_recorded_size(self):
        self.load()
        f = self.model_file()
        fd = os.open(f, os.O_WRONLY)
        self.addCleanup(os.close, fd)

        def grow(_path):
            os.ftruncate(fd, os.fstat(fd).st_size + (1 << 38))  # 256 GiB of hole: hours to hash, nothing on disk

        self.reload_bounded(grow, detail="config.json is larger than recorded")

    # a file the manifest does not name is refused before a byte of it is read (it has no recorded size to stop at)
    def test_a_file_added_before_the_fingerprint_is_refused_unread(self):
        self.load()

        def add(_path):
            fd = os.open(self.model_file("planted.bin"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.ftruncate(fd, 1 << 38)
            os.close(fd)

        self.reload_bounded(add, detail="planted.bin is not in the manifest")

    # CodeRabbit 5054222630 and xreview r6 LOW 5 on #412: the helper must end a reload that blocks on anything, not
    # only one that reads past the limit, and leave no worker holding its patches after the test
    def test_a_reload_that_blocks_without_reading_is_ended_at_the_limit_and_leaves_nothing_running(self):
        self.load()
        real_check = rerank._check_inside
        block = threading.Event()
        # ends a thread worker left by main's thread helper (the red run); under fork the child's copy of the event
        # cannot be woken from here, and the helper's kill ends the child instead
        self.addCleanup(block.set)

        def hang(_path):
            block.wait()  # never set during the call: no read, no open, just a stall

        threads_before = set(threading.enumerate())
        started = time.monotonic()
        with self.assertRaises(AssertionError) as caught:
            self.reload_bounded(hang, limit=1.0)
        self.assertLess(time.monotonic() - started, 15.0)
        self.assertIn("did not finish within 1 s", str(caught.exception))
        self.assertIs(rerank._check_inside, real_check, "a worker still holds the reload's patch")
        left = [x for x in set(threading.enumerate()) - threads_before if x.is_alive()]
        self.assertEqual(left, [], "a reload worker outlived the call")
        import multiprocessing

        self.assertEqual(multiprocessing.active_children(), [], "a reload child outlived the call")

    # review 8269148810 on #507 (nit 1): a stalled child is killed at the limit, not after a grace join on top of it
    def test_a_stalled_reload_is_killed_at_the_limit_not_after_a_grace_wait(self):
        self.load()

        def hang(_path):
            threading.Event().wait()  # the child's own event: nothing can set it

        started = time.monotonic()
        with self.assertRaises(AssertionError):
            self.reload_bounded(hang, limit=1.0)
        self.assertLess(time.monotonic() - started, 1.0 + 2.5, "the stalled child was killed later than the limit")


if __name__ == "__main__":
    unittest.main()
