"""A hold directory that cannot be read is treated as holding everything (fail closed, Sen 2026-12-26 10:51).

An unreadable hold FILE already refuses every wing write and pauses mining. The same answer is given when the
directory itself cannot be listed or stat'ed, and when the hold check fails. A directory that is not there, or a
plain-file lock, still names no wings.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bench_lock
import main

HOLD = "lane-why"
MONEY = [["money"]]


class _AsyncCM:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _LockDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / ".bench-active.lock"
        self.dir.mkdir()
        self.use(self.dir)
        bench_lock._WARNED_UNREADABLE.clear()
        self.addCleanup(bench_lock._WARNED_UNREADABLE.clear)

    def use(self, path):
        env = mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(path), "PALACE_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)

    def failing(self, call, code):
        """``os.<call>`` fails with ``code`` for the lock directory only."""
        real = getattr(os, call)

        def fake(path, *args, **kwargs):
            if str(path) == str(self.dir):
                raise OSError(code, os.strerror(code), str(path))
            return real(path, *args, **kwargs)

        patch = mock.patch.object(bench_lock.os, call, side_effect=fake)
        patch.start()
        self.addCleanup(patch.stop)

    def closed(self, path, mode=0):
        path.chmod(mode)
        self.addCleanup(path.chmod, 0o700)
        if os.access(path, os.R_OK):
            self.skipTest("running as a user that can read a 000 directory")


class HeldWings(_LockDir):
    def assert_refused(self):
        self.assertEqual(list(bench_lock.held_wings()), [bench_lock.UNREADABLE])
        got = bench_lock.refuse_if_held(MONEY)
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertTrue(got.payload()["unreadable"])  # a queued save it refuses is still owed
        self.assertNotIn(str(self.dir), json.dumps(got.payload()))

    def test_a_closed_directory_refuses_writes(self):
        self.closed(self.dir)
        self.assert_refused()

    def test_a_directory_under_a_closed_parent_refuses_writes(self):
        self.closed(self.dir.parent)
        self.assert_refused()

    def test_any_listing_error_refuses_writes(self):
        for code in (errno.EACCES, errno.EIO, errno.EMFILE, errno.ESTALE):
            with self.subTest(errno.errorcode[code]):
                self.failing("listdir", code)
                self.assert_refused()

    def test_it_is_logged_once_until_the_directory_is_read(self):
        self.failing("listdir", errno.EIO)
        with self.assertLogs("bench_lock", level="WARNING") as cm:
            bench_lock.held_wings()
            bench_lock.held_wings()
        self.assertEqual(len(cm.output), 1, cm.output)
        self.assertIn(str(self.dir), cm.output[0])
        mock.patch.stopall()
        self.use(self.dir)
        self.assertEqual(bench_lock.held_wings(), {})  # read: nothing held
        self.failing("listdir", errno.EIO)
        with self.assertLogs("bench_lock", level="WARNING"):
            bench_lock.held_wings()

    def test_no_directory_and_a_plain_file_hold_nothing(self):
        plain = self.dir.parent / "plain.lock"
        plain.write_text("wings: money\n", encoding="utf-8")
        for path in (self.dir / "absent", plain):
            with self.subTest(path.name), mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(path)}):
                self.assertEqual(bench_lock.held_wings(), {})
                self.assertIsNone(bench_lock.refuse_if_held(MONEY))


class TheGate(_LockDir):
    """The write gate itself: ``main._call`` and the shared helper."""

    def call(self, tool, arguments):
        """The refusal's payload, or None when the write reached the tool executor."""
        req = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        with (
            mock.patch.object(main, "_sem_for", return_value=_AsyncCM()),
            mock.patch.object(main._mp, "handle_request", side_effect=RuntimeError("reached")) as executor,
            mock.patch.object(main, "_drawer_wing_of", return_value="other"),
        ):
            out = asyncio.run(main._call(req))
        if executor.called:
            return None
        return json.loads(out["result"]["content"][0]["text"])

    WRITES = (
        ("mempalace_diary_write", {"wing": "money", "agent_name": "a", "entry": "x"}),
        ("mempalace_add_drawer", {"wing": "money", "room": "planning", "content": "x"}),
        ("mempalace_update_drawer", {"drawer_id": "d1", "content": "x"}),
        ("mempalace_rate_memory", {"drawer_id": "d1", "useful": True}),
        ("mempalace_mine", {"path": "/x"}),
    )

    def assert_every_write_refused(self):
        for tool, arguments in self.WRITES:
            with self.subTest(tool):
                payload = self.call(tool, arguments)
                self.assertIsNotNone(payload, "the write reached the tool")
                self.assertEqual(payload["error_code"], bench_lock.WING_HELD)
                self.assertTrue(payload["unreadable"])

    def test_writes_are_refused_while_the_directory_cannot_be_read(self):
        self.failing("listdir", errno.EACCES)
        self.assert_every_write_refused()

    def test_writes_are_refused_when_the_hold_check_fails(self):
        with mock.patch.object(main, "_held_wings", side_effect=RuntimeError("boom")):
            with self.assertLogs(main._log, level="WARNING"):
                self.assert_every_write_refused()

    def test_the_helper_refuses_when_the_hold_check_fails(self):
        with mock.patch.object(bench_lock, "held_wings", side_effect=RuntimeError("boom")):
            with self.assertLogs("bench_lock", level="WARNING"):
                got = bench_lock.refuse_if_held(MONEY)
        self.assertIsInstance(got, bench_lock.WingHeld)
        self.assertTrue(got.unreadable)

    def test_a_silent_save_refused_this_way_is_still_owed(self):
        self.failing("listdir", errno.EACCES)
        # never the real tool: an unrefused write would open a palace
        with mock.patch.object(main._mp, "tool_diary_write", return_value={"success": True}) as tool:
            out = asyncio.run(main._do_silent_save_write({"wing": "money", "entry": "x", "agent_name": "a"}))
        tool.assert_not_called()
        self.assertTrue(out["held"] and out["unreadable"], out)  # what the drain keeps for its next pass

    def test_an_open_directory_with_no_holds_lets_the_write_through(self):
        self.assertIsNone(self.call(*self.WRITES[1]))

    def test_a_read_is_not_gated(self):
        self.failing("listdir", errno.EACCES)
        self.assertIsNone(self.call("mempalace_search", {"query": "x"}))


class MiningPauses(_LockDir):
    def test_a_directory_that_cannot_be_listed_pauses_mining(self):
        (self.dir / f"{HOLD}.hold").write_text("why\n", encoding="utf-8")
        self.closed(self.dir)
        active, why = bench_lock.bench_lock_active()
        self.assertTrue(active, why)
        self.assertIn("listdir failed", why)

    def test_a_listing_error_pauses_mining(self):
        self.failing("listdir", errno.EIO)
        self.assertTrue(bench_lock._refcount_active(str(self.dir), 21600.0)[0])
        self.assertIsNotNone(main._mine_pause_problem())

    def test_a_stat_error_pauses_mining(self):
        for code in (errno.EACCES, errno.EIO):
            with self.subTest(errno.errorcode[code]):
                self.failing("stat", code)
                active, why = bench_lock.bench_lock_active()
                self.assertTrue(active, why)
                self.assertIn("stat failed", why)

    def test_the_shape_is_read_from_the_one_stat(self):
        # an old directory stays a directory: only one stat decides
        (self.dir / f"{HOLD}.hold").write_text("why\n", encoding="utf-8")
        os.utime(self.dir, (1, 1))
        with mock.patch.object(bench_lock.os.path, "isdir", return_value=False):
            active, why = bench_lock.bench_lock_active()
        self.assertTrue(active, why)
        self.assertIn(f"holds={HOLD}", why)

    def test_a_directory_gone_since_the_stat_pauses_nothing(self):
        self.failing("listdir", errno.ENOENT)
        self.assertFalse(bench_lock._refcount_active(str(self.dir), 21600.0)[0])

    def test_no_lock_and_no_directory_above_it_pause_nothing(self):
        plain = self.dir.parent / "plain"
        plain.write_text("", encoding="utf-8")
        for path in (self.dir / "absent", plain / "lock"):  # ENOENT, ENOTDIR
            with self.subTest(str(path)), mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(path)}):
                self.assertFalse(bench_lock.bench_lock_active()[0])


if __name__ == "__main__":
    unittest.main()
