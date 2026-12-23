"""The replay journal drains from save children, not only at session start (Flow c031d026; xreview #395 r1).

The drain ran only from hook_session_start, and the plugin's SessionStart hook has been off since it deadlocked Claude
Code cold starts, so a journal written during an outage was never replayed (2873 entries for 35 transcripts on the
palace host, 2026-12-14; 20 of the transcripts were gone by then). These tests pin _maybe_drain_journal, the shared
drain body and the journal lock: a drain runs only in a detached child, with journal files present, under one host
drain lock shared with session start, at most once per DRAIN_EVERY_S (read under that lock, stamped only when the
daemon answered), within a cap and a time budget; an append during a drain is never lost; a crashed drain's aside
file is given back; and nothing raises into a save.
"""

import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENTS = os.path.join(os.path.dirname(_HERE), "clients")
if _CLIENTS not in sys.path:
    sys.path.insert(0, _CLIENTS)

import hook  # noqa: E402


def _mkdtemp_preferred(prefix):
    for var in ("TMPDIR", "XDG_RUNTIME_DIR"):
        base = os.environ.get(var)
        if base:
            try:
                return tempfile.mkdtemp(prefix=prefix, dir=base)
            except OSError:
                continue
    return tempfile.mkdtemp(prefix=prefix)


class _StateDir(unittest.TestCase):
    def setUp(self):
        # Under TMPDIR, else the per-user runtime dir, before tempfile's own default (a bare /tmp, a small shared tmpfs
        # on some hosts); a base that is set but unusable is skipped. The cleanup is registered at once, so a setUp
        # that fails after this line still removes the dir.
        self._tmp = _mkdtemp_preferred("hook-drain-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self._orig = {"STATE_DIR": hook.STATE_DIR, "PENDING_DIR": hook.PENDING_DIR, "_DETACHED": hook._DETACHED}
        hook.STATE_DIR = Path(self._tmp)
        hook.PENDING_DIR = hook.STATE_DIR / "pending"
        hook.STATE_DIR.mkdir(parents=True, exist_ok=True)
        hook._DETACHED = True  # as in a child _detach_for_async_work detached

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(hook, k, v)

    def transcript(self, name="t"):
        p = Path(self._tmp) / f"{name}.jsonl"
        p.write_bytes(b'{"message": {"role": "user", "content": "%s"}}\n' % (b"x" * 120))
        return str(p)

    def journal(self, entries, day="2026-12-14"):
        hook.PENDING_DIR.mkdir(parents=True, exist_ok=True)
        path = hook.PENDING_DIR / f"{day}.jsonl"
        with open(path, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return path

    def gone(self, n=1):
        return [{"transcript_path": f"/nonexistent/{i}.jsonl", "wing": "w", "session_id": str(i),
                 "ts": "2026-12-14T00:00:00"} for i in range(n)]

    def marker(self):
        return hook.STATE_DIR / hook.DRAIN_MARKER_NAME

    def entries(self, path):
        return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()] if path.exists() else []


class MaybeDrain(_StateDir):
    def test_not_detached_never_drains(self):
        hook._DETACHED = False
        self.journal(self.gone())
        with patch.object(hook, "_drain_locked") as d:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        d.assert_not_called()

    def test_no_journal_no_drain(self):
        with patch.object(hook, "_drain_locked") as d:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        d.assert_not_called()
        hook.PENDING_DIR.mkdir(parents=True)
        with patch.object(hook, "_drain_locked") as d:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        d.assert_not_called()

    def test_drain_is_bounded_and_stamps_when_the_daemon_answered(self):
        self.journal(self.gone())
        with patch.object(hook, "_drain_locked", return_value=1) as d:
            self.assertTrue(hook._maybe_drain_journal("http://d", now=10_000.0))
        args = d.call_args[0]
        self.assertEqual(args[1], hook.DRAIN_MAX_ENTRIES)
        self.assertIsNotNone(args[2])  # a deadline
        self.assertLessEqual(args[2] - time.monotonic(), hook.DRAIN_BUDGET_S + 1)
        self.assertEqual(self.marker().stat().st_mtime, 10_000.0)

    def test_no_cooldown_when_the_daemon_did_not_answer(self):
        self.journal(self.gone())
        with patch.object(hook, "_drain_locked", return_value=None):
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        self.assertFalse(self.marker().exists())

    def test_no_cooldown_when_the_drain_raised(self):
        self.journal(self.gone())
        with patch.object(hook, "_drain_locked", side_effect=RuntimeError("boom")), patch.object(hook, "_log") as log:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        self.assertFalse(self.marker().exists())
        self.assertTrue(any("raised" in str(c) for c in log.call_args_list))

    def test_rate_limited_per_host(self):
        self.journal(self.gone())
        with patch.object(hook, "_drain_locked", return_value=1) as d:
            self.assertTrue(hook._maybe_drain_journal("http://d", now=10_000.0))
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0 + hook.DRAIN_EVERY_S - 1))
            self.assertTrue(hook._maybe_drain_journal("http://d", now=10_000.0 + hook.DRAIN_EVERY_S + 1))
        self.assertEqual(d.call_count, 2)

    def test_the_marker_is_read_again_under_the_lock(self):
        # Two children saw an expired marker; the first drained and stamped before the second took the lock.
        self.journal(self.gone())
        real_flock = hook._Flock

        class StampThenLock(real_flock):
            def __enter__(inner):
                r = super().__enter__()
                if inner.path.name == hook.DRAIN_LOCK_NAME:
                    os.utime(self.marker(), (10_000.0, 10_000.0)) if self.marker().exists() else (
                        self.marker().touch(), os.utime(self.marker(), (10_000.0, 10_000.0)))
                return r

        with patch.object(hook, "_Flock", StampThenLock), patch.object(hook, "_drain_locked", return_value=1) as d:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0 + 5))
        d.assert_not_called()

    def test_one_drainer_per_host_including_session_start(self):
        self.journal(self.gone())
        fd = os.open(hook.STATE_DIR / hook.DRAIN_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another drain holds it
            with patch.object(hook, "_drain_locked") as d:
                self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
                hook._drain_pending_journal("http://d")  # session start's entry point
            d.assert_not_called()
            self.assertFalse(self.marker().exists())
        finally:
            os.close(fd)


class DrainBody(_StateDir):
    def test_gone_transcripts_are_discarded_and_the_file_cleared(self):
        path = self.journal(self.gone(3))
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon") as ing:
            self.assertEqual(hook._drain_locked("http://d", 10, None), 3)
        ing.assert_not_called()
        self.assertFalse(path.exists())
        self.assertEqual(list(hook.PENDING_DIR.glob("*" + hook.DRAINING_SUFFIX)), [])

    def test_an_append_during_the_drain_is_kept(self):
        # xreview #395 r1.1: a save that fails while a drain replays must not be lost to the drain's write-back.
        a = self.transcript("a")
        path = self.journal([{"transcript_path": a, "wing": "w", "session_id": "s", "ts": "2026-12-14T01:00:00"}])
        late = self.transcript("late")

        def ingest(url, tp, wing, **kw):
            hook._journal_failed_ingest(late, "w2", "s2")  # another child journals meanwhile, same day file
            return False  # and the replayed entry fails too

        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", side_effect=ingest), \
                patch.object(hook, "datetime") as dt:
            dt.now.return_value = __import__("datetime").datetime(2026, 12, 14, 9, 0, 0)
            hook._drain_locked("http://d", 10, None)
        kept = {e["transcript_path"] for e in self.entries(path)}
        self.assertEqual(kept, {a, late})

    def test_cap_and_deadline_keep_the_rest_for_later(self):
        ts = [self.transcript(f"t{i}") for i in range(4)]
        path = self.journal([{"transcript_path": t, "wing": "w", "session_id": "s", "ts": f"2026-12-14T0{i}:00:00"}
                             for i, t in enumerate(ts)])
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", return_value=True) as ing:
            self.assertEqual(hook._drain_locked("http://d", 2, None), 2)
        self.assertEqual(ing.call_count, 2)
        self.assertEqual(len(self.entries(path)), 2)
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", return_value=True) as ing:
            self.assertEqual(hook._drain_locked("http://d", 10, time.monotonic() - 1), 0)  # budget already spent
        ing.assert_not_called()
        self.assertEqual(len(self.entries(path)), 2)

    def test_the_budget_stops_new_replays_mid_file(self):
        ts = [self.transcript(f"m{i}") for i in range(3)]
        path = self.journal([{"transcript_path": t, "wing": "w", "session_id": "s", "ts": f"2026-12-14T0{i}:00:00"}
                             for i, t in enumerate(ts)])
        clock = [100.0]

        def ingest(url, tp, wing, **kw):
            clock[0] += 50.0  # each replay takes 50 s
            return True

        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", side_effect=ingest) as ing, \
                patch.object(hook.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(hook._drain_locked("http://d", 10, 120.0), 1)  # 100 < 120: one; then 150 >= 120: stop
        self.assertEqual(ing.call_count, 1)
        self.assertEqual(len(self.entries(path)), 2)

    def test_unhealthy_daemon_returns_none_and_keeps_everything(self):
        path = self.journal(self.gone(2))
        with patch.object(hook, "_daemon_healthy", return_value=False):
            self.assertIsNone(hook._drain_locked("http://d", 10, None))
        self.assertEqual(len(self.entries(path)), 2)

    def test_a_crashed_drains_aside_file_is_given_back(self):
        hook.PENDING_DIR.mkdir(parents=True)
        aside = hook.PENDING_DIR / ("2026-12-13.jsonl" + hook.DRAINING_SUFFIX)
        t = self.transcript("x")
        aside.write_text(json.dumps({"transcript_path": t, "wing": "w", "session_id": "s",
                                     "ts": "2026-12-13T01:00:00"}) + "\n")
        with patch.object(hook, "_daemon_healthy", return_value=False):
            hook._drain_locked("http://d", 10, None)  # recovery runs before the health gate
        self.assertFalse(aside.exists())
        self.assertEqual([e["transcript_path"] for e in self.entries(hook.PENDING_DIR / "2026-12-13.jsonl")], [t])

    def test_a_day_with_an_unresolved_aside_is_not_taken(self):
        # xreview #395 r2.1: the aside holds A and cannot go back; the day file holds B; taking the day would replace A.
        hook.PENDING_DIR.mkdir(parents=True)
        a, b = self.transcript("a"), self.transcript("b")
        aside = hook.PENDING_DIR / ("2026-12-14.jsonl" + hook.DRAINING_SUFFIX)
        aside.write_text(json.dumps({"transcript_path": a, "ts": "2026-12-14T01:00:00"}) + "\n")
        day = self.journal([{"transcript_path": b, "wing": "w", "session_id": "s", "ts": "2026-12-14T02:00:00"}])
        with patch.object(hook, "_give_back", return_value=False), \
                patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", return_value=True) as ing:
            hook._drain_locked("http://d", 10, None)
        ing.assert_not_called()
        self.assertEqual([e["transcript_path"] for e in self.entries(aside)], [a])
        self.assertEqual([e["transcript_path"] for e in self.entries(day)], [b])

    def test_a_failed_give_back_keeps_the_aside(self):
        hook.PENDING_DIR.mkdir(parents=True)
        aside = hook.PENDING_DIR / ("2026-12-14.jsonl" + hook.DRAINING_SUFFIX)
        aside.write_text('{"transcript_path": "/x"}\n')
        with patch.object(hook, "_append_journal_lines", side_effect=OSError("ro")):
            self.assertFalse(hook._give_back(hook.PENDING_DIR / "2026-12-14.jsonl", aside, [{"transcript_path": "/x"}]))
        self.assertTrue(aside.exists())

    def test_nothing_to_drain_is_not_the_daemon_answering(self):
        # xreview #395 r2.3: an empty aside recovered to nothing leaves no files; that must not stamp a cooldown.
        hook.PENDING_DIR.mkdir(parents=True)
        (hook.PENDING_DIR / ("2026-12-14.jsonl" + hook.DRAINING_SUFFIX)).write_text("")
        with patch.object(hook, "_daemon_healthy") as health:
            self.assertIsNone(hook._drain_locked("http://d", 10, None))
        health.assert_not_called()
        self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        self.assertFalse(self.marker().exists())

    def test_one_transcript_on_two_days_is_mined_once(self):
        t = self.transcript("twice")
        self.journal([{"transcript_path": t, "wing": "w", "session_id": "s", "ts": "2026-12-13T01:00:00"}], "2026-12-13")
        self.journal([{"transcript_path": t, "wing": "w", "session_id": "s", "ts": "2026-12-14T01:00:00"}], "2026-12-14")
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", return_value=True) as ing:
            hook._drain_locked("http://d", 10, None)
        self.assertEqual(ing.call_count, 1)
        self.assertEqual(list(hook.PENDING_DIR.glob("*.jsonl")), [])

    def test_session_start_drain_has_a_budget(self):
        with patch.object(hook, "_drain_locked") as d:
            hook._drain_pending_journal("http://d")
        deadline = d.call_args[0][2]
        self.assertIsNotNone(deadline)
        self.assertLessEqual(deadline - time.monotonic(), hook.SESSION_START_DRAIN_BUDGET_S + 1)

    def test_the_writer_waits_a_bounded_time_then_appends(self):
        # xreview #395 r2.6: a stuck drain never holds a save's journal write forever.
        hook.PENDING_DIR.mkdir(parents=True)
        fd = os.open(hook.PENDING_DIR / hook.JOURNAL_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with patch.object(hook, "JOURNAL_LOCK_WAIT_S", 0.2), patch.object(hook, "_log") as log:
                t0 = time.monotonic()
                hook._journal_failed_ingest("/tmp/x.jsonl", "w", "s")
                self.assertLess(time.monotonic() - t0, 2.0)
            self.assertTrue(any("of its own" in str(c) for c in log.call_args_list))
            self.assertEqual(sum(len(self.entries(p)) for p in hook.PENDING_DIR.glob("*.jsonl")), 1)
        finally:
            os.close(fd)

    def test_the_writer_holds_the_journal_lock(self):
        hook.PENDING_DIR.mkdir(parents=True)
        fd = os.open(hook.PENDING_DIR / hook.JOURNAL_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        seen = []
        real = hook._Flock

        class Probe(real):
            def __enter__(inner):
                seen.append((inner.path.name, inner.blocking))
                os.close(fd)  # release so the blocking writer can proceed
                return super().__enter__()

        with patch.object(hook, "_Flock", Probe), patch.object(hook, "_log") as log:
            hook._journal_failed_ingest("/tmp/x.jsonl", "w", "s")
        self.assertEqual(seen, [(hook.JOURNAL_LOCK_NAME, True)])
        self.assertFalse(any("of its own" in str(c) for c in log.call_args_list))  # it took the lock


class CallSites(unittest.TestCase):
    """Both detached save children drain last, after all their own work, and only when their ingest succeeded."""

    def setUp(self):
        self.src = Path(hook.__file__).read_text(encoding="utf-8")

    def test_stop_child_drains_last_after_a_successful_ingest(self):
        m = re.search(r'_desktop_notify\("MemPalace", f"Auto-saved at \{exchange_count\} msgs \(\{trigger\}\)"\)\n'
                      r"(?:        #.*\n)*        if ok:\n            _maybe_drain_journal\(daemon_url\)\n", self.src)
        self.assertIsNotNone(m)

    def test_precompact_child_drains_last_after_a_successful_ingest(self):
        m = re.search(r'_desktop_notify\("MemPalace", "Pre-compaction checkpoint triggered"\)\n\n'
                      r"(?:    #.*\n)*    if ingest_ok:\n        _maybe_drain_journal\(daemon_url\)\n", self.src)
        self.assertIsNotNone(m)

    def test_exactly_two_call_sites(self):
        self.assertEqual(self.src.count("_maybe_drain_journal(daemon_url)"), 2)

    def test_the_detached_child_marks_itself(self):
        body = self.src[self.src.index("def _detach_for_async_work"):self.src.index("def _read_last_save_ts")]
        self.assertIn("os.setsid()\n        _DETACHED = True", body)
        self.assertEqual(body.count("_DETACHED = True"), 1)


if __name__ == "__main__":
    unittest.main()


class RoundThree(_StateDir):
    """xreview #395 r3: no unlocked append into a file a drain may rename; session start never drains inline; the
    drain's own lock waits are bounded."""

    def hold_journal_lock(self):
        hook.PENDING_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(hook.PENDING_DIR / hook.JOURNAL_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_a_writer_without_the_lock_writes_a_whole_file_of_its_own(self):
        day_file = self.journal(self.gone(1))  # an existing day file a drain could be renaming
        before = day_file.read_text()
        fd = self.hold_journal_lock()
        try:
            with patch.object(hook, "JOURNAL_LOCK_WAIT_S", 0.1), patch.object(hook, "_log"):
                hook._journal_failed_ingest("/tmp/late.jsonl", "w", "s")
        finally:
            os.close(fd)
        self.assertEqual(day_file.read_text(), before)  # the day file was not touched
        own = [p for p in hook.PENDING_DIR.glob("*.jsonl") if p != day_file]
        self.assertEqual(len(own), 1)
        self.assertRegex(own[0].name, r"^\d{4}-\d\d-\d\d-\d+-\d+\.jsonl$")
        self.assertEqual([e["transcript_path"] for e in self.entries(own[0])], ["/tmp/late.jsonl"])
        self.assertEqual([p.name for p in hook.PENDING_DIR.iterdir() if p.name.endswith(".tmp")], [])

    def test_a_drain_replays_a_file_of_its_own_too(self):
        t = self.transcript("own")
        hook.PENDING_DIR.mkdir(parents=True)
        hook._write_own_journal_file("2026-12-14", {"transcript_path": t, "wing": "w", "session_id": "s",
                                                    "ts": "2026-12-14T01:00:00"})
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", return_value=True) as ing:
            hook._drain_locked("http://d", 10, None)
        ing.assert_called_once()
        self.assertEqual(list(hook.PENDING_DIR.glob("*.jsonl")), [])

    def test_take_and_give_back_wait_a_bounded_time(self):
        day_file = self.journal(self.gone(1))
        aside = day_file.with_name(day_file.name + hook.DRAINING_SUFFIX)
        fd = self.hold_journal_lock()
        try:
            with patch.object(hook, "JOURNAL_LOCK_WAIT_S", 0.1):
                t0 = time.monotonic()
                self.assertIsNone(hook._take_journal_file(day_file))
                self.assertFalse(hook._give_back(day_file, aside, [{"transcript_path": "/x"}]))
                self.assertLess(time.monotonic() - t0, 2.0)
        finally:
            os.close(fd)
        self.assertTrue(day_file.exists())  # nothing was taken

    def test_session_start_starts_a_detached_drain_process(self):
        self.journal(self.gone(1))
        with patch.object(hook.subprocess, "Popen") as popen:
            self.assertTrue(hook._spawn_journal_drain())
        args, kw = popen.call_args
        self.assertEqual(args[0][1:], [os.path.abspath(hook.__file__), "--hook", "drain-journal", "--harness", "palace"])
        self.assertTrue(kw["start_new_session"])
        for k in ("stdin", "stdout", "stderr"):
            self.assertIs(kw[k], hook.subprocess.DEVNULL)

    def test_session_start_starts_nothing_with_no_journal(self):
        with patch.object(hook.subprocess, "Popen") as popen:
            self.assertFalse(hook._spawn_journal_drain())
        popen.assert_not_called()

    def test_session_start_never_drains_inline(self):
        src = Path(hook.__file__).read_text(encoding="utf-8")
        body = src[src.index("def hook_session_start"):]
        body = body[: body.index("\ndef ", 1)]
        self.assertIn("_spawn_journal_drain()", body)
        self.assertNotIn("_drain_pending_journal(", body)
        self.assertNotIn("_drain_locked(", body)

    def test_the_drain_process_runs_the_rate_limited_drain_detached(self):
        hook._DETACHED = False
        with patch.object(hook, "_maybe_drain_journal") as m, \
                patch.object(hook, "_load_hook_settings", return_value={"daemon_url": "http://d:1"}):
            hook._run_drain_process({}, "palace")
        m.assert_called_once_with("http://d:1")
        self.assertTrue(hook._DETACHED)


class RoundFour(_StateDir):
    """xreview #395 r4.1: a replay whose mine slot is not claimed keeps its entry; a live save keeps its old behaviour."""

    def test_the_drain_asks_for_strict_slot_handling(self):
        t = self.transcript("slot")
        self.journal([{"transcript_path": t, "wing": "w", "session_id": "s", "ts": "2026-12-14T01:00:00"}])
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon", return_value=False) as ing:
            hook._drain_locked("http://d", 10, None)
        self.assertIs(ing.call_args.kwargs.get("slot_held_ok"), False)

    def test_an_unclaimed_slot_keeps_the_replayed_entry(self):
        t = self.transcript("held")
        path = self.journal([{"transcript_path": t, "wing": "w", "session_id": "s", "ts": "2026-12-14T01:00:00"}])
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_validate_transcript_path", side_effect=lambda p: Path(p)), \
                patch.object(hook, "_try_claim_mine_slot", return_value=None), \
                patch.object(hook, "_post_mine") as post:
            hook._drain_locked("http://d", 10, None)
        post.assert_not_called()
        self.assertEqual([e["transcript_path"] for e in self.entries(path)], [t])

    def test_a_live_save_still_reads_a_held_slot_as_done(self):
        t = self.transcript("live")
        with patch.object(hook, "_validate_transcript_path", side_effect=lambda p: Path(p)), \
                patch.object(hook, "_try_claim_mine_slot", return_value=None):
            self.assertTrue(hook._ingest_transcript_via_daemon("http://d", t, "w"))
            self.assertFalse(hook._ingest_transcript_via_daemon("http://d", t, "w", slot_held_ok=False))
