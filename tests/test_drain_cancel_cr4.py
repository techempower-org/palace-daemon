"""pd#447 after CodeRabbit's review 6519005963 at 518bde96, and the Oracle's delta read 3 (comment 8112165856).

- Inline 5064316599 (Major): a recovery that fails (EMFILE opening the live queue once the lock is open, or any
  other OSError) returns 0 and leaves ``.processing`` in place. The claim that followed renamed the live queue over
  it, and every request in the orphaned batch was gone. A drain whose recovery leaves ``.processing`` behind now
  claims nothing; the next drain recovers the batch.
- Inline 5064316594 (minor): both dedups carry the group's highest ``pieces`` and ``drain_deferrals`` into the kept
  entry, but ``.processing`` was rewritten from the kept entry's original line, so a cancel or a restart before the
  target ran lost the carried counts. ``.processing`` now holds the entry as the dedup left it.
- Oracle delta3 Y5: ``_carry_pieces`` must never lower a count (``if p > kept`` → ``if p`` survived every test).
"""

import errno
import json
import os
import unittest
from unittest.mock import patch

import main
from tests import test_drain_mine_pieces as _pieces  # the module, so its TestPieces is not collected here too
from tests.test_drain_cancel_review import _Dir, _line


def _write(path, *lines):
    with open(path, "a", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")


def _entry(src, **extra):
    return {"payload": {"dir": src, "wing": "w", "mode": "convos"}, **extra}


class _Harness(unittest.IsolatedAsyncioTestCase):
    # TestPieces' fake files and fake miner, without its own tests.
    asyncSetUp = _pieces.TestPieces.asyncSetUp
    asyncTearDown = _pieces.TestPieces.asyncTearDown
    _spawn = _pieces.TestPieces._spawn
    _queued = _pieces.TestPieces._queued
    _drain = _pieces.TestPieces._drain

    def _second_source(self):
        other = os.path.join(self.tmp.name, "other.jsonl")
        with open(other, "wb") as f:
            f.write(b'{"type":"user"}\n' * 10)
        return other

    def _on_disk(self, path):
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]


class TestAFailedRecoveryStopsTheClaim(_Harness):
    def _emfile_once_on_the_live_queue(self):
        real_open = open
        fired = []

        def fake_open(file, mode="r", *args, **kwargs):
            if file == self.queue and mode == "r" and not fired:
                fired.append(1)
                raise OSError(errno.EMFILE, "Too many open files")
            return real_open(file, mode, *args, **kwargs)

        return patch.object(main, "open", fake_open, create=True), fired

    async def test_an_orphaned_request_survives_a_recovery_that_failed(self):
        a = self._second_source()
        proc = self.queue + ".processing"
        _write(proc, json.dumps(_entry(a)))  # request A, orphaned by a restart
        _write(self.queue, json.dumps(_entry(self.src)))  # request B, live
        emfile, fired = self._emfile_once_on_the_live_queue()
        with emfile:
            await self._drain(enqueue=False)
        self.assertEqual(fired, [1], "the fault never fired: the test proves nothing")
        on_disk = [e["payload"]["dir"] for e in self._on_disk(proc) + self._queued()]
        self.assertIn(a, on_disk, "request A was lost")
        self.assertEqual(self.cmds, [], "the drain claimed and ran a pass after its recovery failed")

    async def test_the_next_drain_recovers_the_batch_and_runs_both(self):
        a = self._second_source()
        proc = self.queue + ".processing"
        _write(proc, json.dumps(_entry(a)))
        _write(self.queue, json.dumps(_entry(self.src)))
        emfile, _fired = self._emfile_once_on_the_live_queue()
        with emfile:
            await self._drain(enqueue=False)
        await self._drain(enqueue=False)  # the fault has cleared
        ran = sorted(x for c in self.cmds for x in c if x in (a, self.src))
        self.assertEqual(ran, sorted([a, self.src]))
        self.assertFalse(os.path.exists(proc))


class TestTheCarriedCountsReachProcessing(_Harness):
    async def test_the_pass_dedup_writes_the_carried_pieces_and_deferrals(self):
        other = self._second_source()
        _write(self.queue,
               json.dumps(_entry(other)),
               json.dumps(_entry(self.src, pieces=2, drain_deferrals=3)),  # a continuation
               json.dumps(_entry(self.src)))  # a newer same-target repost, no counts
        proc = self.queue + ".processing"
        writes = []
        real_atomic = main._atomic_write_lines

        def spy(path, lines):
            lines = list(lines)
            if path == proc:
                writes.append([json.loads(ln) for ln in lines])
            return real_atomic(path, lines)

        with patch.object(main, "_drain_batch_size", return_value=1), patch.object(main, "_atomic_write_lines", spy):
            await self._drain(enqueue=False)
        self.assertTrue(writes, "no .processing rewrite: the cap did not defer the target")
        held = [e for e in writes[0] if e["payload"]["dir"] == self.src]
        self.assertEqual([(e.get("pieces"), e.get("drain_deferrals")) for e in held], [(2, 3)])


class TestTheBoundaryWritesTheCarriedCounts(_Dir):
    def _processing(self):
        with open(self.proc, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def test_the_boundary_dedup_writes_the_carried_pieces_and_deferrals(self):
        _write(self.live, _line("/t", "exchange", pieces=4, deferrals=2), _line("/t", "general"))
        main._rebalance_claim([], 5, self.live, self.proc)
        [held] = [e for e in self._processing() if e["payload"]["dir"] == "/t"]
        self.assertEqual((held["payload"]["extract"], held.get("pieces"), held.get("drain_deferrals")),
                         ("general", 4, 2))

    def test_an_entry_the_dedup_did_not_change_is_written_byte_for_byte(self):
        line = '{"payload": {"dir": "/u",   "wing": "w", "mode": "convos"}}'  # odd spacing survives
        _write(self.live, line)
        main._rebalance_claim([], 5, self.live, self.proc)
        with open(self.proc, encoding="utf-8") as f:
            self.assertEqual(f.read(), line + "\n")


class TestY5ACarryNeverLowersTheCount(_Dir):
    def test_an_older_lower_count_does_not_overwrite_a_newer_higher_one(self):
        _write(self.live, _line("/t", "exchange", pieces=1), _line("/t", "general", pieces=3))
        keep, _absorbed, _displaced = main._rebalance_claim([], 5, self.live, self.proc)
        [(_ln, entry)] = [(ln, e) for ln, e in keep if e["payload"]["dir"] == "/t"]
        self.assertEqual(entry.get("pieces"), 3)


if __name__ == "__main__":
    unittest.main()
