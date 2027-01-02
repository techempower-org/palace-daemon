"""CodeRabbit's review 6518714309 on pd#464, and one leftover of 6518361052.

5064066203: a recovery that finds every owed line in the pending file already must get them on disk before it removes
``.requeue``: they may be there from an append whose fsync failed. 5064066202: a ``.requeue`` that cannot be read may
name lines the pending file holds, so nothing is drained. 5064066204: the lookup of a drawer's wing runs inside a write
slot, so it gets the tool timeout, on threads of its own. 5063799455: the hold tests' ``call`` helper took any error
envelope for "the executor was reached".
"""

from __future__ import annotations

import asyncio
import threading
import unittest
from unittest import mock

import main
from tests.test_holds_bind_every_writer import _AsyncCM, _LockDir, _Reached
from tests.test_pd464_requeue_faults import _Owed, _Plan


class _Disk:
    """What reached the disk of one file: a write is dirty until an fsync, and an fsync that failed marks it clean
    without keeping it (Linux reports a failed writeback once; the next fsync answers success)."""

    def __init__(self, path, fail_fsync=False):
        self.path, self.fail_fsync = str(path), fail_fsync
        self.events: list[str] = []
        self.rewritten = b""

    def __enter__(self):
        real_open, real_fsync, real_remove = open, main.os.fsync, main.os.remove
        disk, fds = self, set()

        class File:
            def __init__(self, fh):
                self._fh = fh

            def write(self, data):
                disk.events.append("write")
                disk.rewritten += data
                return self._fh.write(data)

            def __getattr__(self, name):
                return getattr(self._fh, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._fh.close()

        def fake_open(file, mode="r", *a, **kw):
            fh = real_open(file, mode, *a, **kw)
            if str(file) == disk.path and ("+" in mode or "a" in mode):
                fds.add(fh.fileno())
                return File(fh)
            return fh

        def fake_fsync(fd):
            if fd in fds:
                disk.events.append("fsync")
                if disk.fail_fsync:
                    raise OSError(5, "Input/output error")
            return real_fsync(fd)

        def fake_remove(path, *a, **kw):
            if str(path) == disk.path + ".requeue":
                disk.events.append("remove")
            return real_remove(path, *a, **kw)

        self._patches = [
            mock.patch.object(main, "open", fake_open, create=True),
            mock.patch.object(main.os, "fsync", side_effect=fake_fsync),
            mock.patch.object(main.os, "remove", side_effect=fake_remove),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        return False


class TheRecoveryFileOutlivesAnUnconfirmedCopy(_Owed):
    def both(self):
        """The state a recovery leaves when its fsync failed and its cut failed as well: every line in both files."""
        self.owe(self.requeue)
        with _Plan(self.pending, fsync_at=1, stuck=True):
            self.drain()
        self.assertEqual(self.pending.read_text(encoding="utf-8"), self.requeue.read_text(encoding="utf-8"))

    def test_the_lines_are_written_again_and_synced_before_the_recovery_file_goes(self):
        self.both()
        with _Disk(self.pending) as disk:
            self.assertTrue(main._recover_pending_requeue(str(self.pending)))
        self.assertEqual(disk.events, ["write", "fsync", "remove"])
        for ln in self.lines:
            self.assertIn(ln.encode("utf-8"), disk.rewritten)
        self.assertEqual(self.on_disk(), self.lines)

    def test_when_that_sync_fails_the_recovery_file_stays_and_nothing_is_drained(self):
        self.both()
        with _Disk(self.pending, fail_fsync=True):
            self.assertEqual(self.drain(), 0)
        self.assertEqual(self.filed(), [])
        self.assertEqual(self.requeue.read_text(encoding="utf-8").splitlines(), self.lines)
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_partly_present_batch_confirms_what_is_there_before_it_appends_the_rest(self):
        self.owe(self.requeue)
        self.pending.write_text(self.lines[0] + "\n", encoding="utf-8")
        with _Disk(self.pending) as disk:
            self.assertTrue(main._recover_pending_requeue(str(self.pending)))
        self.assertEqual(disk.events, ["write", "fsync", "write", "fsync", "remove"])
        self.assertEqual(self.on_disk(), self.lines)

    def test_a_save_behind_the_owed_lines_is_not_written_over(self):
        """/silent-save appends from a worker thread and may cut its own failed line: only the bytes up to the last
        owed line are written again."""
        self.both()
        with open(self.pending, "a", encoding="utf-8") as f:
            f.write(self.entry("palace_nemotron", "later") + "\n")
        with _Disk(self.pending) as disk:
            self.assertTrue(main._recover_pending_requeue(str(self.pending)))
        self.assertNotIn(b"later", disk.rewritten)
        self.assertEqual(len(self.on_disk()), 4)


class ARecoveryFileThatCannotBeReadNow(_Owed):
    def _unreadable_once(self):
        real_open = open

        def fake_open(file, mode="r", *a, **kw):
            if str(file) == str(self.requeue):
                raise OSError(5, "Input/output error")
            return real_open(file, mode, *a, **kw)

        return mock.patch.object(main, "open", fake_open, create=True)

    def test_nothing_is_drained_so_a_line_in_both_files_is_filed_once(self):
        self.owe()
        self.owe(self.requeue)
        with self._unreadable_once():
            self.assertEqual(self.drain(), 0)
        self.assertEqual(self.filed(), [])
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_file_with_a_line_that_does_not_decode_files_a_shared_line_once(self):
        self.owe()
        self.requeue.write_bytes(self.lines[1].encode("utf-8") + b"\n\xff\xfe\n")
        self.assertEqual(self.drain(), 3)
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertFalse(self.requeue.exists())
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])


class TheWingLookupIsBounded(_LockDir):
    CALLS = [
        ("mempalace_update_drawer", {"drawer_id": "d1", "content": "y"}),
        ("mempalace_rate_memory", {"drawer_id": "d1", "useful": True}),
    ]

    def setUp(self):
        super().setUp()
        self.hold()
        self.go = threading.Event()
        self.addCleanup(self.go.set)
        self.threads: list[str] = []

    def _stalled(self, drawer_id):
        self.threads.append(threading.current_thread().name)
        self.go.wait(30)
        return "palace_nemotron"

    def _run(self, tool, args, calls=1, timeout=0.2, release_after=5.0):
        """(outcomes, whether the lookup was still stalled when the last call returned)"""
        req = {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        timer = threading.Timer(release_after, self.go.set)
        timer.daemon = True

        async def go():
            timer.start()
            out = [await main._call(req) for _ in range(calls)]
            still_stalled = not self.go.is_set()
            self.go.set()  # asyncio.run joins the default executor's threads
            return out, still_stalled

        with (
            mock.patch.object(main, "PALACE_MCP_TOOL_TIMEOUT_SECONDS", timeout),
            mock.patch.object(main, "_sem_for", return_value=_AsyncCM()),
            mock.patch.object(main._mp, "handle_request", side_effect=_Reached(tool)) as reached,
            mock.patch.object(main, "_drawer_wing_of", side_effect=self._stalled),
        ):
            out, still_stalled = asyncio.run(go())
        timer.cancel()
        return out, still_stalled, reached.called

    def test_a_stalled_lookup_refuses_the_write_within_the_tool_timeout(self):
        for tool, args in self.CALLS:
            with self.subTest(tool=tool):
                self.go.clear()
                out, still_stalled, reached = self._run(tool, args)
                self.assertTrue(still_stalled, "the call waited for the lookup, holding its write slot")
                self.assertFalse(reached)
                self.assertIn("wing_held", out[0]["result"]["content"][0]["text"])

    def test_stalled_lookups_never_take_the_shared_threads(self):
        """A thread outlives its timeout: on the default executor every retry would park one more of the threads the
        rest of the daemon uses."""
        n = main.PALACE_MAX_WRITE_CONCURRENCY + 2
        _, still_stalled, reached = self._run(*self.CALLS[0], calls=n, timeout=0.1, release_after=20.0)
        self.assertTrue(still_stalled)
        self.assertFalse(reached)
        self.assertLessEqual(len(self.threads), main.PALACE_MAX_WRITE_CONCURRENCY)
        self.assertTrue(all(t.startswith("palace-hold") for t in self.threads), self.threads)

    def test_a_timeout_of_zero_still_means_none(self):
        _, still_stalled, reached = self._run(*self.CALLS[0], timeout=0.0, release_after=0.5)
        self.assertFalse(still_stalled)
        self.assertTrue(reached, "the lookup answered an unheld wing: the write goes on")


class TheHelperProvesTheExecutorRan(_LockDir):
    def test_a_busy_refusal_is_not_taken_for_a_write_that_got_through(self):
        self.hold()
        with mock.patch.object(main, "PALACE_MCP_TOOL_MAX_INFLIGHT", 0), self.assertRaises(AssertionError):
            self.call("mempalace_add_drawer", {"wing": "palace_nemotron", "room": "r", "content": "x"})


if __name__ == "__main__":
    unittest.main()
