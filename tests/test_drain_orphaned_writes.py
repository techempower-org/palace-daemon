"""The drain of queued saves keeps what an interrupted drain left behind (Flow 847f94a1; CodeRabbit review 6518714309 on
pd#464, architecture major; oracle delta6 L1, comment 8114382269).

The drain renames the pending file to ``.processing``. A crash, a cancel or an error on the way left that file there,
and the next drain's rename replaced it: the saves in it, already acknowledged to their callers, were gone. With no new
pending file they were never looked at again. A line that is not UTF-8, in any of the three files, must cost no other
line.
"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

import main
from tests.test_pd464_requeue_faults import _Owed, _Plan

BAD = b'{"payload": "\xff\xfe"}'


class _Orphan(_Owed):
    def setUp(self):
        super().setUp()
        self.processing = Path(str(self.pending) + ".processing")

    def left_behind(self, lines):
        self.processing.write_text("".join(ln + "\n" for ln in lines), encoding="utf-8")

    def queued(self, lines):
        self.pending.write_text("".join(ln + "\n" for ln in lines), encoding="utf-8")

    def quarantined_bytes(self):
        return b"".join((Path(self.tmp.name) / f).read_bytes() for f in self.quarantined())


class ACrashLeftBatchIsDrained(_Orphan):
    def test_it_survives_a_drain_of_new_saves(self):
        self.left_behind(self.lines[:2])
        self.queued(self.lines[2:])
        self.assertEqual(self.drain(), 3)
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertEqual(self.files(), [])

    def test_it_is_drained_when_nothing_new_is_queued(self):
        self.left_behind(self.lines)
        self.assertEqual(self.drain(), 3)
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertEqual(self.files(), [])

    def test_the_older_saves_are_filed_first(self):
        self.left_behind(self.lines[1:])
        self.queued(self.lines[:1])
        self.drain()
        self.assertEqual([c.kwargs["entry"] for c in self.tool.call_args_list], ["text 1", "text 2", "text 0"])

    def test_a_line_in_the_pending_file_as_well_is_filed_once(self):
        """A crash after the requeue and before ``.processing`` went leaves the requeued lines in both."""
        self.left_behind(self.lines)
        self.queued(self.lines[1:])
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_line_in_the_recovery_file_as_well_is_filed_once(self):
        self.left_behind(self.lines)
        self.requeue.write_text(self.lines[1] + "\n", encoding="utf-8")
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertEqual(self.files(), [])


class WhenItCannotBePutBackNothingIsDrained(_Orphan):
    def test_a_failed_write_leaves_both_files_as_they_were(self):
        self.left_behind(self.lines[:2])
        self.queued(self.lines[2:])
        real = main.os.replace

        def full(src, dst):
            if str(dst) == str(self.pending):
                raise OSError(28, "No space left on device")
            return real(src, dst)

        with mock.patch.object(main.os, "replace", side_effect=full):
            self.assertEqual(self.drain(), 0)
        self.assertEqual(self.filed(), [])
        self.assertEqual(self.processing.read_text(encoding="utf-8").splitlines(), self.lines[:2])
        self.assertEqual(self.pending.read_text(encoding="utf-8").splitlines(), self.lines[2:])
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_batch_that_cannot_be_read_is_not_replaced(self):
        self.left_behind(self.lines[:2])
        self.queued(self.lines[2:])
        real_open = open

        def fake_open(file, mode="r", *a, **kw):
            if str(file) == str(self.processing):
                raise OSError(5, "Input/output error")
            return real_open(file, mode, *a, **kw)

        with mock.patch.object(main, "open", fake_open, create=True):
            self.assertEqual(self.drain(), 0)
        self.assertEqual(self.processing.read_text(encoding="utf-8").splitlines(), self.lines[:2])
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_save_accepted_while_it_is_put_back_is_kept(self):
        """/silent-save appends from a worker thread; one that lands between the read and the rename must not go."""
        self.left_behind(self.lines[:2])
        self.queued(self.lines[2:])
        saver = threading.Thread(
            target=lambda: asyncio.run(main._enqueue_pending_write({"wing": "palace_nemotron", "entry": "meanwhile"}))
        )
        real = main.os.replace

        def replace(src, dst):
            if str(dst) == str(self.pending) and saver.ident is None:
                saver.start()
                saver.join(0.5)
            return real(src, dst)

        with mock.patch.object(main.os, "replace", side_effect=replace):
            self.drain()
        self.assertIsNotNone(saver.ident, "the batch was never put back")
        saver.join(10)
        self.drain()
        self.assertEqual(self.filed(), ["meanwhile", "text 0", "text 1", "text 2"])


class ASaveBeingAppendedDuringTheRename(_Orphan):
    def test_it_is_not_left_in_the_batch_after_the_read(self):
        """Flow 0bae99f0 (oracle read 8110090670): /silent-save opened the pending file just before the rename, so its
        line lands in ``.processing`` after the drain has read it, and goes with that file."""
        self.queued(self.lines[:1])
        opened, let_go = threading.Event(), threading.Event()
        real_open, real_write = open, main._do_silent_save_write

        class Slow:
            def __init__(self, fh):
                self._fh = fh

            def write(self, data):
                opened.set()
                let_go.wait(1)
                return self._fh.write(data)

            def __getattr__(self, name):
                return getattr(self._fh, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._fh.close()

        def fake_open(file, mode="r", *a, **kw):
            fh = real_open(file, mode, *a, **kw)
            return Slow(fh) if threading.current_thread() is not threading.main_thread() and "a" in mode else fh

        saver = threading.Thread(
            target=lambda: asyncio.run(main._enqueue_pending_write({"wing": "palace_nemotron", "entry": "just now"}))
        )

        async def after_the_read(payload):
            let_go.set()
            saver.join(10)
            return await real_write(payload)

        with (
            mock.patch.object(main, "open", fake_open, create=True),
            mock.patch.object(main, "_do_silent_save_write", after_the_read),
        ):
            saver.start()
            self.assertTrue(opened.wait(10))
            self.drain()
            saver.join(10)
        self.drain()
        self.assertEqual(self.filed(), ["just now", "text 0"])


class AnInterruptedDrainFilesNothingTwice(_Orphan):
    def test_after_a_cancel_only_what_was_not_filed_is_replayed(self):
        self.queued(self.lines)
        real, calls = main._do_silent_save_write, []

        async def cut_off(payload):
            calls.append(payload)
            if len(calls) == 3:
                raise asyncio.CancelledError
            return await real(payload)

        with mock.patch.object(main, "_do_silent_save_write", cut_off), self.assertRaises(asyncio.CancelledError):
            self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1"])
        self.assertEqual(self.drain(), 1)
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_save_that_failed_before_the_cancel_is_still_owed(self):
        self.queued(self.lines)
        real, calls = main._do_silent_save_write, []

        async def cut_off(payload):
            calls.append(payload)
            if len(calls) == 1:
                return {"success": False, "error": "not now"}
            if len(calls) == 3:
                raise asyncio.CancelledError
            return await real(payload)

        with mock.patch.object(main, "_do_silent_save_write", cut_off), self.assertRaises(asyncio.CancelledError):
            self.drain()
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])

    def test_a_held_save_that_was_dropped_is_not_left_on_disk_by_a_cancel(self):
        self.hold()
        self.queued([self.entry("money", "held text"), *self.lines])
        real, calls = main._do_silent_save_write, []

        async def cut_off(payload):
            calls.append(payload)
            if len(calls) == 2:
                raise asyncio.CancelledError
            return await real(payload)

        with mock.patch.object(main, "_do_silent_save_write", cut_off), self.assertRaises(asyncio.CancelledError):
            self.drain()
        self.assertNotIn("held text", self.processing.read_text(encoding="utf-8"))
        self.assertEqual(self.processing.read_text(encoding="utf-8").splitlines(), self.lines)

    def test_a_progress_note_that_cannot_be_written_does_not_stop_the_drain(self):
        self.queued(self.lines)
        real = main.os.replace

        def full(src, dst):
            if str(dst) == str(self.processing):
                raise OSError(28, "No space left on device")
            return real(src, dst)

        with mock.patch.object(main.os, "replace", side_effect=full):
            self.assertEqual(self.drain(), 3)
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertEqual(self.files(), [])

    def test_two_drains_at_once_do_not_share_a_batch(self):
        """The rebuild flag is cleared before the drain, so a second rebuild can end while the first one's drain runs."""
        self.queued(self.lines)
        real = main._do_silent_save_write

        async def slow(payload):
            await asyncio.sleep(0.02)
            return await real(payload)

        async def both():
            first = asyncio.create_task(main._drain_pending_writes())
            await asyncio.sleep(0.01)
            await main._enqueue_pending_write({"wing": "palace_nemotron", "entry": "later"})
            return await asyncio.gather(first, main._drain_pending_writes())

        with mock.patch.object(main, "_do_silent_save_write", slow):
            self.assertEqual(sum(asyncio.run(both())), 4)
        self.assertEqual(self.filed(), ["later", "text 0", "text 1", "text 2"])
        self.assertEqual(self.files(), [])


class ALineThatIsNotUtf8CostsNoOther(_Orphan):
    def test_in_the_pending_file_it_alone_is_quarantined(self):
        self.pending.write_bytes(self.lines[0].encode() + b"\n" + BAD + b"\n" + self.lines[1].encode() + b"\n")
        self.assertEqual(self.drain(), 2)
        self.assertEqual(self.filed(), ["text 0", "text 1"])
        self.assertEqual(self.quarantined_bytes(), BAD + b"\n")
        self.assertFalse(self.processing.exists())

    def test_in_a_batch_left_behind_it_alone_is_quarantined(self):
        self.processing.write_bytes(BAD + b"\n" + self.lines[0].encode() + b"\n")
        self.queued(self.lines[1:])
        self.assertEqual(self.drain(), 3)
        self.assertEqual(self.quarantined_bytes(), BAD + b"\n")

    def test_in_the_recovery_file_it_costs_no_save_a_failed_requeue_adds(self):
        """L1: the requeue read an earlier ``.requeue`` as text, so the error skipped the quarantine as well."""
        self.requeue.write_bytes(BAD + b"\n")
        with _Plan(self.pending, torn_at=1):
            self.assertEqual(main._requeue_pending_writes(str(self.pending), self.lines), [])
        self.assertEqual(self.requeue.read_bytes().splitlines(), [BAD, *(ln.encode() for ln in self.lines)])
        self.drain()
        self.assertEqual(self.filed(), ["text 0", "text 1", "text 2"])
        self.assertEqual(self.quarantined_bytes(), BAD + b"\n")
        self.assertFalse(self.requeue.exists())


class AValidSaveWithNonAsciiTextIsFiled(_Orphan):
    """oracle 507 on #473 (8209272782): a drain decoding lines as ASCII passed every row above, since each valid save
    there is ASCII. A save written with raw UTF-8 bytes (json.dumps with ensure_ascii=False) is valid and is filed."""

    TEXT = "caf\u00e9 \u2713 \u65e5\u672c"

    def raw_line(self):
        return json.dumps(
            {"payload": {"wing": "palace_nemotron", "entry": self.TEXT, "agent_name": "c"}}, ensure_ascii=False
        ).encode("utf-8")

    def test_in_the_pending_file_it_is_filed_not_quarantined(self):
        line = self.raw_line()
        self.assertNotEqual(line, line.decode("utf-8").encode("ascii", "backslashreplace"))  # raw bytes, not escapes
        self.pending.write_bytes(self.lines[0].encode() + b"\n" + line + b"\n")
        self.assertEqual(self.drain(), 2)
        self.assertEqual(self.filed(), sorted(["text 0", self.TEXT]))
        self.assertEqual(self.quarantined(), [])

    def test_in_a_batch_left_behind_it_is_filed_not_quarantined(self):
        self.processing.write_bytes(self.raw_line() + b"\n")
        self.queued(self.lines[:1])
        self.assertEqual(self.drain(), 2)
        self.assertEqual(self.filed(), sorted(["text 0", self.TEXT]))
        self.assertEqual(self.quarantined(), [])


if __name__ == "__main__":
    unittest.main()
