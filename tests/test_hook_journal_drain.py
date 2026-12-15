"""The replay journal drains from save children, not only at session start (Flow c031d026).

The drain ran only from hook_session_start, and the plugin's SessionStart hook has been off since it deadlocked Claude
Code cold starts, so a journal written during an outage was never replayed (2873 entries for 35 transcripts on the
palace host, 2026-12-14; 20 of the transcripts were gone by then). These tests pin _maybe_drain_journal and its
two call sites: it drains only with journal files present, at most once per DRAIN_EVERY_S per host, one drainer at a
time, a bounded number of entries, and it never raises into a save.
"""

import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENTS = os.path.join(os.path.dirname(_HERE), "clients")
if _CLIENTS not in sys.path:
    sys.path.insert(0, _CLIENTS)

import hook  # noqa: E402


class _StateDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="hook-drain-")
        self._orig = {"STATE_DIR": hook.STATE_DIR, "PENDING_DIR": hook.PENDING_DIR}
        hook.STATE_DIR = Path(self._tmp)
        hook.PENDING_DIR = hook.STATE_DIR / "pending"
        hook.STATE_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(hook, k, v)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def journal(self, n=1):
        hook.PENDING_DIR.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"transcript_path": f"/nonexistent/{i}.jsonl", "wing": "w", "session_id": str(i),
                             "ts": "2026-12-14T00:00:00"}) for i in range(n)]
        (hook.PENDING_DIR / "2026-12-14.jsonl").write_text("\n".join(lines) + "\n")

    def marker(self):
        return hook.STATE_DIR / hook.DRAIN_MARKER_NAME


class MaybeDrain(_StateDir):
    def test_no_journal_no_drain(self):
        with patch.object(hook, "_drain_pending_journal") as d:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        d.assert_not_called()
        self.assertFalse(self.marker().exists())

    def test_empty_pending_dir_no_drain(self):
        hook.PENDING_DIR.mkdir(parents=True)
        with patch.object(hook, "_drain_pending_journal") as d:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        d.assert_not_called()

    def test_journal_drains_bounded_and_stamps_marker(self):
        self.journal()
        with patch.object(hook, "_drain_pending_journal") as d:
            self.assertTrue(hook._maybe_drain_journal("http://d", now=10_000.0))
        d.assert_called_once_with("http://d", max_entries=hook.DRAIN_MAX_ENTRIES)
        self.assertEqual(self.marker().stat().st_mtime, 10_000.0)
        self.assertLessEqual(hook.DRAIN_MAX_ENTRIES, 50)

    def test_rate_limited_per_host(self):
        self.journal()
        with patch.object(hook, "_drain_pending_journal") as d:
            self.assertTrue(hook._maybe_drain_journal("http://d", now=10_000.0))
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0 + hook.DRAIN_EVERY_S - 1))
            self.assertTrue(hook._maybe_drain_journal("http://d", now=10_000.0 + hook.DRAIN_EVERY_S + 1))
        self.assertEqual(d.call_count, 2)

    def test_one_drainer_per_host(self):
        self.journal()
        fd = os.open(hook.STATE_DIR / hook.DRAIN_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another session holds the drain
            with patch.object(hook, "_drain_pending_journal") as d:
                self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
            d.assert_not_called()
            self.assertFalse(self.marker().exists())  # a skipped drain does not push the next one back
        finally:
            os.close(fd)

    def test_a_raising_drain_never_reaches_the_save(self):
        self.journal()
        with patch.object(hook, "_drain_pending_journal", side_effect=RuntimeError("boom")), \
                patch.object(hook, "_log") as log:
            self.assertFalse(hook._maybe_drain_journal("http://d", now=10_000.0))
        self.assertTrue(any("raised" in str(c) for c in log.call_args_list))

    def test_real_drain_discards_gone_transcripts_and_clears_the_file(self):
        # End to end with the real _drain_pending_journal: entries whose transcript is gone are discarded, so the
        # journal file goes away (the daemon is never asked for them).
        self.journal(3)
        with patch.object(hook, "_daemon_healthy", return_value=True), \
                patch.object(hook, "_ingest_transcript_via_daemon") as ing:
            self.assertTrue(hook._maybe_drain_journal("http://d", now=10_000.0))
        ing.assert_not_called()
        self.assertEqual(list(hook.PENDING_DIR.glob("*.jsonl")), [])


class CallSites(unittest.TestCase):
    """Both detached save children drain after their own ingest reached the daemon, and only then."""

    def setUp(self):
        self.src = Path(hook.__file__).read_text(encoding="utf-8")

    def test_stop_child_drains_only_after_a_successful_ingest(self):
        m = re.search(r"\n        if not ok:\n(?:.*\n){1,3}?        else:\n            _maybe_drain_journal\(daemon_url\)",
                      self.src)
        self.assertIsNotNone(m, "hook_stop's child must call _maybe_drain_journal in the else of `if not ok:`")

    def test_precompact_child_drains_only_after_a_successful_ingest(self):
        m = re.search(r"\n    if not ingest_ok:\n.*\n    else:\n        _maybe_drain_journal\(daemon_url\)", self.src)
        self.assertIsNotNone(m, "hook_precompact's child must call _maybe_drain_journal in the else of `if not ingest_ok:`")

    def test_exactly_two_call_sites(self):
        self.assertEqual(self.src.count("_maybe_drain_journal(daemon_url)"), 2)


if __name__ == "__main__":
    unittest.main()
