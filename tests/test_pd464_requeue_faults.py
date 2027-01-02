"""The oracle's delta read on pd#464 (comment 8109071690): faults inside the requeue of owed saves.

F1: a write that fails part-way leaves half a line, and the next append is glued onto it, so the drain quarantines an
owed save. F2: a line whose write landed and whose fsync failed is in the pending file AND in ``.requeue``, and a
recovery whose fsync failed is appended again: a duplicate diary save. Gap: two failed requeues in a row.

The faults are simulated by a wrapper around the file ``main`` opens for appending; no real disk is filled.
"""

from __future__ import annotations

import asyncio
import json
import resource
import threading
import unittest
from pathlib import Path
from unittest import mock

import main
from tests.test_pd464_coderabbit_round import _unreadable
from tests.test_pd464_round2 import _Drain


class _Faulty:
    """A file opened for appending whose ``at``-th write or fsync fails; ``stuck``: truncate fails as well."""

    def __init__(self, fh, plan):
        self._fh, self._plan = fh, plan

    def write(self, data):
        plan = self._plan
        plan.writes += 1
        if plan.torn_at == plan.writes:
            self._fh.write(data[: len(data) // 2])
            self._fh.flush()
            if plan.meanwhile:
                plan.meanwhile()
            raise OSError(28, "No space left on device")
        return self._fh.write(data)

    def writelines(self, lines):
        for ln in lines:
            self.write(ln)

    def truncate(self, *a):
        if self._plan.stuck:
            raise OSError(5, "Input/output error")
        return self._fh.truncate(*a)

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()
        return False


class _Plan:
    def __init__(self, path, torn_at=0, fsync_at=0, stuck=False, meanwhile=None):
        self.path, self.torn_at, self.fsync_at, self.stuck = str(path), torn_at, fsync_at, stuck
        self.meanwhile = meanwhile
        self.writes = self.fsyncs = 0
        self.fds: set[int] = set()

    def __enter__(self):
        real_open, real_fsync = open, main.os.fsync

        def fake_open(file, mode="r", *a, **kw):
            fh = real_open(file, mode, *a, **kw)
            if str(file) == self.path and "a" in mode:
                self.fds.add(fh.fileno())
                return _Faulty(fh, self)
            return fh

        def fake_fsync(fd):
            if fd in self.fds:
                self.fsyncs += 1
                if self.fsyncs == self.fsync_at:
                    raise OSError(5, "Input/output error")
            return real_fsync(fd)

        self._patches = [
            mock.patch.object(main, "open", fake_open, create=True),
            mock.patch.object(main.os, "fsync", side_effect=fake_fsync),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        return False


class _Owed(_Drain):
    def setUp(self):
        super().setUp()
        self.requeue = Path(str(self.pending) + ".requeue")
        self.lines = [self.entry("palace_nemotron", f"text {i}") for i in range(3)]

    def owe(self, path=None):
        (path or self.pending).write_text("\n".join(self.lines) + "\n", encoding="utf-8")

    def hold_unreadable(self):
        _unreadable(self.dir)

    def lift(self):
        (self.dir / "x-why.hold").rmdir()

    def drain(self):
        return asyncio.run(main._drain_pending_writes())

    def on_disk(self):
        out = []
        for p in (self.pending, self.requeue):
            if p.exists():
                out += [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return out

    def filed(self):
        return sorted(c.kwargs["entry"] for c in self.tool.call_args_list)

    def quarantined(self):
        return [f for f in self.files() if "failed" in f]


class ATornLineCostsNoOwedSave(_Owed):
    def test_a_write_that_fails_part_way_leaves_no_half_line(self):
        self.owe()
        self.hold_unreadable()
        with _Plan(self.pending, torn_at=2):
            self.drain()
        self.assertEqual(sorted(self.on_disk()), sorted(self.lines))
        self.lift()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertEqual(self.quarantined(), [])

    def test_when_the_half_line_cannot_be_cut_off_the_next_append_starts_a_new_line(self):
        self.owe()
        self.hold_unreadable()
        with _Plan(self.pending, torn_at=2, stuck=True):
            self.drain()
        self.lift()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_the_requeue_starts_a_new_line_after_someone_elses_half_line(self):
        self.pending.write_text('{"payload": {"wi', encoding="utf-8")
        self.assertEqual(main._requeue_pending_writes(str(self.pending), self.lines), [])
        self.assertEqual(self.pending.read_text(encoding="utf-8").splitlines()[1:], self.lines)

    def test_a_silent_save_starts_a_new_line_after_a_half_line(self):
        self.pending.write_text('{"payload": {"wi', encoding="utf-8")
        asyncio.run(main._enqueue_pending_write({"entry": "new"}))
        last = self.pending.read_text(encoding="utf-8").splitlines()[-1]
        self.assertEqual(json.loads(last)["payload"], {"entry": "new"})

    def test_a_silent_save_whose_own_append_fails_raises_and_leaves_no_half_line(self):
        self.owe()
        with _Plan(self.pending, torn_at=1), self.assertRaises(OSError):
            asyncio.run(main._enqueue_pending_write({"entry": "new"}))
        self.assertEqual(self.on_disk(), self.lines)

    def test_a_silent_save_accepted_during_the_failure_is_not_cut_off(self):
        """The append runs in a worker thread, so cutting the half line off must not take a save that landed after it."""
        self.owe()
        self.hold_unreadable()
        saver = threading.Thread(target=lambda: asyncio.run(main._enqueue_pending_write({"entry": "meanwhile"})))

        def meanwhile():
            saver.start()
            saver.join(0.5)

        with _Plan(self.pending, torn_at=2, meanwhile=meanwhile):
            self.drain()
            saver.join(10)
        got = [json.loads(ln)["payload"]["entry"] for ln in self.on_disk()]
        self.assertEqual(sorted(got), ["meanwhile", "text 0", "text 1", "text 2"])


class AFailedSyncMakesNoDuplicate(_Owed):
    def test_a_requeued_line_whose_sync_failed_is_in_one_place(self):
        self.owe()
        self.hold_unreadable()
        with _Plan(self.pending, fsync_at=2):
            self.drain()
        self.assertEqual(sorted(self.on_disk()), sorted(self.lines))

    def test_a_line_left_in_both_files_is_filed_once(self):
        self.owe()
        self.hold_unreadable()
        with _Plan(self.pending, fsync_at=2, stuck=True):
            self.drain()
        self.lift()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_recovery_whose_sync_failed_is_not_appended_twice(self):
        self.owe(self.requeue)
        self.hold_unreadable()
        with _Plan(self.pending, fsync_at=1):
            self.drain()
        self.assertEqual(sorted(self.on_disk()), sorted(self.lines))
        self.lift()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_recovery_that_cannot_be_undone_waits_for_the_next_drain(self):
        """Draining now would file the lines while .requeue still owes them: the next drain would file them again."""
        self.owe(self.requeue)
        with _Plan(self.pending, fsync_at=1, stuck=True):
            self.drain()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertFalse(self.requeue.exists())

    def test_a_failed_recovery_with_a_line_in_both_files_waits_for_the_next_drain(self):
        self.owe(self.requeue)
        self.pending.write_text(self.lines[0] + "\n", encoding="utf-8")
        with _Plan(self.pending, fsync_at=1):
            self.drain()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_recovery_file_that_cannot_be_removed_is_not_filed_twice(self):
        self.owe(self.requeue)
        real = main.os.remove

        def stuck(path, *a, **kw):
            if str(path) == str(self.requeue):
                raise OSError(5, "Input/output error")
            return real(path, *a, **kw)

        with mock.patch.object(main.os, "remove", side_effect=stuck):
            self.drain()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])


class TwoFailedRequeuesInARow(_Owed):
    def test_the_second_recovery_file_keeps_the_first(self):
        first, second = self.lines[:2], self.lines[2:]
        for batch in (first, second):
            with _Plan(self.pending, torn_at=1):
                self.assertEqual(main._requeue_pending_writes(str(self.pending), batch), [])
        self.assertEqual(self.requeue.read_text(encoding="utf-8").splitlines(), self.lines)
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])


class ARealShortWrite(_Owed):
    """No mock: a file-size limit makes the kernel write half of the second line, then refuse."""

    def test_the_half_the_kernel_wrote_is_cut_off_and_the_rest_is_kept(self):
        size = len(self.lines[0]) + 1 + len(self.lines[1]) // 2
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))
        try:
            done, cut, err = main._append_pending_writes(str(self.pending), [ln + "\n" for ln in self.lines])
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        self.assertEqual((done, cut), (1, True))
        self.assertIsInstance(err, OSError)
        self.assertEqual(self.pending.read_text(encoding="utf-8"), self.lines[0] + "\n")


class EveryLineIsSynced(_Owed):
    def test_a_requeue_syncs_each_line(self):
        with _Plan(self.pending) as plan:
            self.assertEqual(main._requeue_pending_writes(str(self.pending), self.lines), [])
        self.assertEqual(plan.fsyncs, 3)


class ARecoveryFileNobodyCanRead(_Owed):
    def test_it_does_not_stop_the_drain_and_its_bytes_are_kept(self):
        """Its lines go back as bytes and the one that is not UTF-8 is quarantined alone (Flow 847f94a1); before, the
        whole file stayed behind, and with it every good line in it."""
        self.owe()
        self.requeue.write_bytes(b"\xff\xfe not utf-8\n")
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertFalse(self.requeue.exists())
        kept = [(self.pending.parent / f).read_bytes() for f in self.quarantined()]
        self.assertEqual(kept, [b"\xff\xfe not utf-8\n"])


if __name__ == "__main__":
    unittest.main()
