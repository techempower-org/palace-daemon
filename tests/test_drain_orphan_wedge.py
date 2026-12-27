"""Flow 9f55e3a0, after pd#447 merged (7982caac).

- Oracle delta4 L1 (comment 8114418103): since #447 a drain whose recovery leaves ``.processing`` behind claims
  nothing, so a batch recovery can never read (EACCES, EIO) wedged the mine drain: one warning every 20 s and no mine
  ran until an operator fixed the file. After ``_ORPHAN_PROCESSING_PASSES`` passes in a row that find it still there,
  the drain renames it aside to ``.processing.orphan-<ts>`` (kept, like a quarantine), logs at ERROR and claims; the
  wedge shows on /mine/status.
- Oracle delta4 Info and CodeRabbit 5064671443: ``json.loads(line) == entry`` treats ``true == 1`` and ``1.0 == 1``,
  so a count the carry raised from ``true`` (or ``1.0``) to 1 compared equal and the original line was written back.
  The carried count fields are compared by type as well as value.
- CodeRabbit 5064671445: a ``RecursionError`` from ``json.dumps(entry)`` in ``_processing_line`` escaped
  ``_write_processing``, which catches only ``OSError``, after ``_rebalance_claim`` had removed ``.merge``. The
  original line is kept when the fallback serialization fails.
"""

import errno
import functools
import glob
import json
import logging
import os
import stat
import unittest
from unittest.mock import patch

import main
from tests.test_drain_cancel_cr4 import _entry, _Harness, _write

K = getattr(main, "_ORPHAN_PROCESSING_PASSES", 3)


def _orphans(proc):
    return sorted(glob.glob(glob.escape(proc) + ".orphan-*"))


def _read_bytes(path):
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    with open(path, "rb") as f:
        return f.read()


class _WedgeHarness(_Harness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        state = getattr(main, "_MINE_PROCESSING_WEDGE", None)
        if state is not None:
            p = patch.dict(state, {"stuck_passes": 0, "stuck_since": None, "last_orphan": None,
                                   "last_orphaned_at": None})
            p.start()
            self._patches.append(p)
        self.a = self._second_source()
        self.proc = self.queue + ".processing"
        self.a_line = json.dumps(_entry(self.a))
        _write(self.proc, self.a_line)  # request A, orphaned by a restart
        _write(self.queue, json.dumps(_entry(self.src)))  # request B, live

    async def asyncTearDown(self):
        for p in [self.proc] + _orphans(self.proc):
            if os.path.lexists(p):
                os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
        await super().asyncTearDown()

    def _unreadable(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-000 file")
        os.chmod(self.proc, 0)
        try:
            with open(self.proc, encoding="utf-8"):
                pass
        except PermissionError:
            return
        self.skipTest("this filesystem lets a mode-000 file be read: the probe proves nothing")

    def _ran(self):
        return [c for c in self.cmds if any(self.src in str(a) for a in c)]


class TestAnUnreadableBatchIsSetAside(_WedgeHarness):
    async def test_the_queue_moves_after_k_passes_and_the_batch_is_kept(self):
        self._unreadable()
        for _ in range(K - 1):
            await self._drain(enqueue=False)
        self.assertEqual(self.cmds, [], "the drain claimed before the batch had been stuck for K passes")
        self.assertTrue(os.path.lexists(self.proc))
        self.assertEqual(_orphans(self.proc), [], "set aside before K passes")
        with self.assertLogs(main._log, level=logging.ERROR) as logs:
            await self._drain(enqueue=False)
        # recovery logs its own failure at ERROR every pass; the line that says the batch was set aside must be one
        self.assertTrue(any(r.levelno >= logging.ERROR and "set aside" in r.getMessage() for r in logs.records),
                        "setting the batch aside was not logged at ERROR")
        self.assertNotEqual(self._ran(), [], "request B never ran: the drain is still wedged")
        orphans = _orphans(self.proc)
        self.assertEqual(len(orphans), 1, orphans)
        self.assertEqual(_read_bytes(orphans[0]), (self.a_line + "\n").encode(), "the batch set aside was not kept")
        self.assertFalse(os.path.lexists(self.proc) and _read_bytes(self.proc) == (self.a_line + "\n").encode())

    async def test_a_second_orphan_keeps_the_first(self):
        self._unreadable()
        for _ in range(K):
            await self._drain(enqueue=False)
        self.assertEqual(len(_orphans(self.proc)), 1)
        second = json.dumps(_entry(self.a, n=2))
        _write(self.proc, second)
        os.chmod(self.proc, 0)
        _write(self.queue, json.dumps(_entry(self.src, n=3)))
        for _ in range(K):
            await self._drain(enqueue=False)
        orphans = _orphans(self.proc)
        self.assertEqual(len(orphans), 2, orphans)
        held = sorted(_read_bytes(p) for p in orphans)
        self.assertEqual(held, sorted([(self.a_line + "\n").encode(), (second + "\n").encode()]))

    async def test_a_rename_aside_that_fails_claims_nothing(self):
        self._unreadable()
        real_rename = os.rename

        def fake_rename(src, dst, *args, **kwargs):
            if ".orphan-" in str(dst):
                raise OSError(errno.EIO, "Input/output error")
            return real_rename(src, dst, *args, **kwargs)

        with patch.object(main.os, "rename", fake_rename):
            for _ in range(K + 1):
                await self._drain(enqueue=False)
        self.assertEqual(self.cmds, [], "the drain claimed over a batch it could neither recover nor set aside")
        self.assertEqual(_read_bytes(self.proc), (self.a_line + "\n").encode())
        self.assertEqual([e["payload"]["dir"] for e in self._queued()], [self.src])


class TestARecoveryThatClearsResetsTheCount(_WedgeHarness):
    async def test_the_count_restarts_after_a_pass_that_recovers(self):
        self._unreadable()
        for _ in range(K - 1):
            await self._drain(enqueue=False)
        os.chmod(self.proc, stat.S_IRUSR | stat.S_IWUSR)
        await self._drain(enqueue=False)  # recovers A, runs A and B
        self.assertEqual(_orphans(self.proc), [])
        _write(self.proc, json.dumps(_entry(self.a, n=2)))
        os.chmod(self.proc, 0)
        _write(self.queue, json.dumps(_entry(self.src, n=3)))
        ran = len(self.cmds)
        for _ in range(K - 1):
            await self._drain(enqueue=False)
        self.assertEqual(_orphans(self.proc), [], "a pass that recovered did not restart the count")
        self.assertEqual(len(self.cmds), ran)


class TestTheWedgeShowsOnMineStatus(_WedgeHarness):
    async def test_status_reports_the_stuck_passes_then_the_orphan(self):
        self._unreadable()
        await self._drain(enqueue=False)
        out = await main.mine_status(x_api_key=None)
        wedge = out.get("processing_wedge")
        self.assertIsNotNone(wedge, "/mine/status does not show the wedge")
        self.assertEqual(wedge["stuck_passes"], 1)
        self.assertEqual(wedge["threshold"], K)
        self.assertIsNotNone(wedge["stuck_since"])
        self.assertIsNone(wedge["last_orphan"])
        for _ in range(K - 1):
            await self._drain(enqueue=False)
        wedge = (await main.mine_status(x_api_key=None))["processing_wedge"]
        self.assertEqual(wedge["stuck_passes"], 0)
        self.assertIsNone(wedge["stuck_since"])
        self.assertEqual(wedge["last_orphan"], os.path.basename(_orphans(self.proc)[0]))
        self.assertIsNotNone(wedge["last_orphaned_at"])


class TestACarriedCountIsComparedByType(unittest.TestCase):
    def _assert_rewritten(self, field, original, carried):
        line = json.dumps({"payload": {"dir": "/a", "wing": "w", "mode": "convos"}, field: original})
        entry = json.loads(line)
        entry[field] = carried
        out = json.loads(main._processing_line(line, entry))
        self.assertIs(type(out[field]), int, f"{field}: {original!r} raised to {carried!r} was written as {out[field]!r}")
        self.assertEqual(out[field], carried)

    def test_a_bool_pieces_raised_to_one(self):
        self._assert_rewritten("pieces", True, 1)

    def test_a_float_pieces_raised_to_one(self):
        self._assert_rewritten("pieces", 1.0, 1)

    def test_a_bool_deferral_count_raised_to_one(self):
        self._assert_rewritten("drain_deferrals", True, 1)

    def test_an_unchanged_entry_keeps_its_bytes_whatever_its_types(self):
        line = '{"payload": {"dir": "/a", "wing": "w"},  "pieces": true, "drain_deferrals": 1.0}'
        self.assertEqual(main._processing_line(line, json.loads(line)), line)

    def test_the_carry_through_a_drain_reads_back_as_one(self):
        kept = {"payload": {"dir": "/a", "wing": "w", "mode": "convos"}, "pieces": True}
        dropped = {"payload": {"dir": "/a", "wing": "w", "mode": "convos"}, "pieces": 1}
        line = json.dumps(kept)
        main._carry_pieces(kept, dropped)
        self.assertEqual(main._entry_pieces(json.loads(main._processing_line(line, kept))), 1)


def _hop(n, fn):
    """``fn()`` called ``n`` C-mediated calls deeper: each one takes a C recursion level, as a frame of the daemon's
    own call chain does, which Python-to-Python calls in 3.12 do not."""
    if n == 0:
        return fn()
    return functools.reduce(lambda _acc, _x: _hop(n - 1, fn), [0], None)


class TestAFailedFallbackSerializationKeepsTheLine(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = os.path.join(self.tmp.name, "pending-mines.jsonl.processing")

    def _deepest_line(self):
        def line(n):
            return '{"payload": {"dir": "/a", "wing": "w", "deep": ' + "[" * n + "]" * n + "}}"

        lo, hi = 1, 1 << 20
        while lo < hi:
            mid = (lo + hi + 1) // 2
            try:
                json.loads(line(mid))
                lo = mid
            except RecursionError:
                hi = mid - 1
        return line(lo)

    def test_a_line_that_parses_but_fails_dumps_deeper_is_kept(self):
        ln = self._deepest_line()
        entry = json.loads(ln)  # it parses here, as the dedup parsed it
        entry["pieces"] = 2  # the carry changed it, so the fallback serializes
        for hops in range(1, 200):
            try:
                _hop(hops, lambda: json.dumps(entry))
            except RecursionError:
                break
        else:
            self.skipTest("json.dumps never failed deeper: the probe proves nothing on this Python")
        _hop(hops, lambda: main._write_processing(self.proc, [(ln, entry)]))
        with open(self.proc, encoding="utf-8") as f:
            self.assertEqual(f.read(), ln + "\n")


if __name__ == "__main__":
    unittest.main()
