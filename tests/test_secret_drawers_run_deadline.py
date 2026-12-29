"""CHECK palace-secret-drawers keeps to a whole-run deadline and still writes its line (Flow da26f153).

The unit runs under TimeoutStartSec=15min. Over a 24 h window of 192,742 drawers the deployed check took
1727 s at nice 15, and the #478 version went past 1800 s twice: systemd kills it and it writes no line at all.
Now the run stops RUN_DEADLINE_S after the process started (the monotonic clock). It stops inside the window
scan and the split pass, and it still writes one CHECK line. That line names how far the run got: drawers
judged of the drawers in the window, and wings finished. It is a warn at least, never ok. The split pass's
own deadline is cut to the run's. A run that finishes in time prints exactly what it printed before.

Everything here runs on a fake clock that the fake redactor advances, and on a stub psycopg: no database.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CHECKS = ROOT / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"check_{name}", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sd = _load("secret_drawers")
psec = _load("palace_secrets")

# A fixed "now" for body(), so its line can be compared byte for byte (the line prints the window's start).
FIXED_NOW = dt.datetime(2026, 12, 27, 20, 0, tzinfo=dt.timezone.utc)
STAMP = "2026-12-27T19:00:00Z"  # an hour before FIXED_NOW: inside the 24 h window
OLD = "2026-12-20T19:00:00Z"  # a week before: a split drawer's chunks may be any age


class _FixedDateTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW if tz is None else FIXED_NOW.astimezone(tz)


class _FakeDt:
    """``secret_drawers.dt`` with a fixed now; everything else is the real datetime module."""

    datetime = _FixedDateTime
    timedelta = dt.timedelta
    timezone = dt.timezone


class RunDeadline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="secret-drawers-deadline."))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        try:
            from mempalace import redact as redact_mod
        except ImportError:
            self.skipTest("mempalace not importable")
        self.redact_mod = redact_mod
        self.real_redact = redact_mod.redact
        self.now = [0.0]  # the fake monotonic clock, in seconds since the process started
        self.redactions = 0
        # The line prints the window's start in local time: pin the zone so the expected text is fixed.
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()

        def restore_tz():
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

        self.addCleanup(restore_tz)

    def slow_redact(self, step: float):
        """The production redactor, with each call advancing the fake clock by ``step`` seconds."""

        def redact(text):
            self.redactions += 1
            self.now[0] += step
            return self.real_redact(text)

        return redact

    def run_body(self, window_rows, split_rows=(), redact=None, private_rows=(), row_step=None):
        """body() through a stub psycopg, on the fake clock. Returns (stdout, the saved .line, what was read).

        ``window_rows`` are (wing, filed_at, document, metadata, too_big) for mempalace_drawers and
        ``private_rows`` the same for mempalace_private_drawers. A cursor that reads only (wing, filed_at)
        gets the same rows cut to those two columns. ``split_rows`` are (parent, index, wing, filed_at,
        document). ``read`` counts the rows each named cursor handed out, and holds the names opened.
        ``row_step`` maps a cursor name to the seconds each row it hands out advances the fake clock.
        Every named cursor opened must be closed by the time body() returns, cut run or not (CodeRabbit on #486:
        a server-side cursor left open holds its portal and snapshot until the connection closes)."""
        read = collections.Counter()
        clock, steps = self.now, row_step or {}
        opened, closed = [], []

        class Cur:
            def __init__(self, name=None):
                self.name = name
                self.rows = []
                self.itersize = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.close()
                return False

            def close(self):
                if self.name and not getattr(self, "_closed", False):
                    self._closed = True
                    closed.append(self.name)

            def fetchall(self):
                return self.rows

            def execute(self, sql, params=None):
                if "parent_drawer_id" in sql:
                    self.rows = [r + (False,) for r in split_rows]
                    return self
                table = list(private_rows if "mempalace_private_drawers" in sql else window_rows)
                if "document" in sql:
                    # the hashed query (conn.execute) finds nothing; the window's rows end in the drawer's id
                    self.rows = [(*r, f"d{i:05d}") for i, r in enumerate(table)] if self.name else []
                else:
                    self.rows = [r[:2] for r in table]
                return self

            def __iter__(self):
                for r in self.rows:
                    read[self.name] += 1
                    clock[0] += steps.get(self.name, 0.0)
                    yield r

        class Conn:
            read_only = False

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                return Cur().execute(sql, params)

            def cursor(self, name=None):
                assert name, "every drawer stream is a named (server-side) cursor"
                opened.append(name)
                return Cur(name)

        fake_pg = type(sys)("psycopg")
        fake_pg.connect = lambda *a, **k: Conn()
        dsn = self.tmp / "env"
        dsn.write_text("MEMPALACE_POSTGRES_DSN=postgresql://u@h/db\n")
        buf = io.StringIO()
        with (
            mock.patch.dict(sys.modules, {"psycopg": fake_pg}),
            mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(self.tmp), "PALACE_CHECKS_DSN_FILE": str(dsn)}),
            mock.patch.object(sd, "daemon_start", lambda: None),
            mock.patch.object(sd, "daemon_redact_sha", lambda: None),  # never the host's daemon
            mock.patch.object(sd, "dt", _FakeDt),
            mock.patch.object(sd.time, "monotonic", lambda: self.now[0]),
            mock.patch.object(sd, "PROCESS_STARTED", 0.0, create=True),
            mock.patch.object(sd, "WORKERS", 1, create=True),  # a worker cannot see this clock
            mock.patch.object(self.redact_mod, "redact", redact or self.real_redact),
            contextlib.redirect_stdout(buf),
        ):
            assert sd.main() == 0
        saved = (self.tmp / "palace-secret-drawers.line").read_text(encoding="utf-8")
        assert sorted(closed) == sorted(opened), ("a cursor left open", opened, closed)
        read["opened"] = opened
        return buf.getvalue(), saved, read

    @staticmethod
    def rows(wing, k, doc="clean text"):
        return [(wing, STAMP, f"{doc} {i}", None, False) for i in range(k)]

    @staticmethod
    def split(parent, wing, docs, stamp=OLD):
        return [(parent, i, wing, stamp, d) for i, d in enumerate(docs)]

    # --- a window that outlasts the deadline

    def test_a_window_that_outlasts_the_deadline_still_writes_one_warn_line_naming_how_far_it_got(self):
        # 100 s a redaction, 720 s budget: rows 1..8 are judged (the 9th is reached at 800 s and not judged).
        window = self.rows("w1", 3) + self.rows("w2", 17)
        out, saved, read = self.run_body(window, self.split("p1", "w1", ["a", "b"]), self.slow_redact(100.0))
        lines = out.splitlines()
        assert len(lines) == 1 and lines[0].startswith("CHECK palace-secret-drawers warn · "), out
        assert saved.strip() == lines[0]
        assert "8 of 20 drawers filed since" in out, out
        assert "1 of 2 wings finished" in out, out
        assert "run deadline (12 min)" in out and "the split drawers not joined" in out, out
        # The run stopped: it did not judge on past the deadline, and the split stream was never opened.
        assert self.redactions == 8, self.redactions
        assert read["secret_drawers_mempalace_drawers"] <= 9, read
        assert "secret_drawers_split" not in read["opened"], read["opened"]

    def test_a_secret_found_before_the_deadline_still_fails_and_says_the_run_was_cut(self):
        fake = psec.make_fakes()["aws"]
        window = [("w1", STAMP, f"key {fake} here", None, False)] + self.rows("w1", 19)
        out, _saved, _read = self.run_body(window, redact=self.slow_redact(100.0))
        assert out.startswith("CHECK palace-secret-drawers fail · "), out
        assert "run deadline (12 min)" in out and "8 of 20 drawers" in out, out
        assert fake not in out

    def test_a_run_cut_at_the_deadline_is_never_ok(self):
        out, _saved, _read = self.run_body(self.rows("w1", 30), redact=self.slow_redact(50.0))
        assert " ok · " not in out and out.startswith("CHECK palace-secret-drawers warn · "), out
        assert "15 of 30 drawers" in out and "0 of 1 wings finished" in out, out

    def test_the_deadline_counts_from_the_process_start_not_from_body(self):
        # The process started 700 s before body(): only 20 s of budget is left, so one row is judged.
        self.now[0] = 700.0
        out, _saved, _read = self.run_body(self.rows("w1", 5), redact=self.slow_redact(100.0))
        assert out.startswith("CHECK palace-secret-drawers warn · "), out
        assert "1 of 5 drawers" in out, out

    def test_the_count_of_the_window_is_cut_at_the_deadline_too(self):
        # Past the deadline before anything is counted: nothing is judged and the totals are unknown.
        self.now[0] = 721.0
        out, _saved, read = self.run_body(self.rows("w1", 5), redact=self.slow_redact(100.0))
        assert out.startswith("CHECK palace-secret-drawers warn · "), out
        assert "0 of ? drawers" in out and "wings finished unknown" in out, out
        assert self.redactions == 0 and sum(v for k, v in read.items() if k != "opened") <= 2, read
        # The scan is not started once the count expired (CodeRabbit 5068661978 on #486).
        assert "secret_drawers_mempalace_drawers" not in read["opened"], read["opened"]

    # --- rows the SQL lets in but the window cut rejects still meet the clock (CodeRabbit 5068661972 on #486)

    @staticmethod
    def outside(k):
        # Inside the 14 h wider fetch, before the window's start (FIXED_NOW - 24 h = 12-26 20:00).
        return [("w1", "2026-12-26T10:00:00Z", f"old {i}", None, False) for i in range(k)]

    def test_a_count_of_only_rejected_rows_stops_at_the_deadline(self):
        out, _saved, read = self.run_body(
            self.outside(1000), row_step={"secret_drawers_count_mempalace_drawers": 1.0}
        )
        assert out.startswith("CHECK palace-secret-drawers warn · "), out
        assert "0 of ? drawers" in out and "wings finished unknown" in out, out
        assert read["secret_drawers_count_mempalace_drawers"] <= 722, read
        assert "secret_drawers_mempalace_drawers" not in read["opened"], read["opened"]

    def test_a_scan_of_only_rejected_rows_stops_at_the_deadline(self):
        out, _saved, read = self.run_body(self.outside(1000), row_step={"secret_drawers_mempalace_drawers": 1.0})
        assert out.startswith("CHECK palace-secret-drawers warn · "), out
        assert "0 of 0 drawers" in out and "run deadline (12 min) reached" in out, out
        assert read["secret_drawers_mempalace_drawers"] <= 722, read
        assert "secret_drawers_split" not in read["opened"], read["opened"]

    # --- the split pass's deadline fits inside the run's

    def test_the_split_deadline_never_passes_the_run_deadline(self):
        assert sd._deadlines(0.0, 0.0) == (sd.RUN_DEADLINE_S, min(sd.SPLIT_DEADLINE_S, sd.RUN_DEADLINE_S))
        with mock.patch.object(sd, "SPLIT_DEADLINE_S", 3600):
            run, split = sd._deadlines(0.0, 30.0)
        assert run == sd.RUN_DEADLINE_S and split == run
        assert sd._deadlines(0.0, 30.0)[1] <= sd._deadlines(0.0, 30.0)[0]

    def test_a_split_pass_that_runs_into_the_run_deadline_stops_there(self):
        # A split budget longer than the run's: the window takes 200 s, each split drawer 100 s. Under the
        # run deadline the pass stops at 720 s and says the rest unread; it never runs on to SPLIT_DEADLINE_S.
        split = []
        for k in range(10):
            split += self.split(f"p{k:02d}", "w1", [f"x{k}", f"y{k}"])
        with mock.patch.object(sd, "SPLIT_DEADLINE_S", 3600):
            out, _saved, _read = self.run_body(self.rows("w1", 2), split, self.slow_redact(100.0))
        assert out.startswith("CHECK palace-secret-drawers warn · "), out
        assert "the rest of the split drawers unread at the deadline" in out, out
        assert self.redactions < 2 + 10, self.redactions

    # --- a run that finishes in time prints what it printed before (b9f64ba3), byte for byte

    def test_an_ok_run_in_time_prints_todays_line(self):
        window = self.rows("w1", 3) + self.rows("w2", 2)
        out, _saved, _read = self.run_body(window, self.split("p1", "w1", ["one clean", "two clean", "three"]))
        assert out == (
            "CHECK palace-secret-drawers ok · 0 new secrets, 0 raw in 5 drawers filed since Sat 20:00 and 1 split "
            "drawers joined (2 chunk boundaries, any age); 0 unhashed redactions · owner palace lane\n"
        ), out

    def test_a_fail_run_in_time_prints_todays_line(self):
        fake = psec.make_fakes()["aws"]
        window = [("w1", STAMP, f"key {fake} here", None, False)] + self.rows("w2", 2)
        out, _saved, _read = self.run_body(window, redact=self.slow_redact(1.0))
        assert out == (
            "CHECK palace-secret-drawers fail · 1 raw secret-shaped run(s) in 3 drawers filed since Sat 20:00 and "
            "0 split drawers joined (0 chunk boundaries, any age): w1 (aws×1) · owner palace lane: redact those "
            "drawers in place and find the writer that skipped redaction\n"
        ), out

    def test_a_warn_run_in_time_prints_todays_line(self):
        window = [("w1", STAMP, "clean", None, True)] + self.rows("w1", 1)
        out, _saved, _read = self.run_body(window, self.split("p1", "w2", ["a"]))
        assert out == (
            "CHECK palace-secret-drawers warn · 1 chunk boundaries not joined, so split-drawer coverage is "
            "incomplete (lone 1); 1 drawer(s) whose metadata was too deep or too large to scan in full: w1 "
            "(other_metadata.unscanned×1) (2 drawers filed since Sat 20:00 and 0 split drawers joined (0 chunk "
            "boundaries, any age)) · palace lane: look at those drawers' metadata and its writer; palace lane: "
            "look at the split drawers' chunk indices and sizes\n"
        ), out

    def test_the_window_stream_is_closed_at_the_deadline_not_read_on(self):
        closed = []

        class Stream:
            def __init__(self, rows):
                self.it = iter(rows)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.it)

            def close(self):
                closed.append(True)

        progress = sd.WindowProgress()
        with mock.patch.object(sd.time, "monotonic", lambda: 11.0):
            sd.scan_window(Stream([("w1", STAMP, "x", None)]), self.real_redact, None, deadline=10.0, progress=progress)
        assert progress.late and closed == [True], (progress.late, closed)

    def test_scan_window_with_a_deadline_ahead_returns_what_it_returned_without_one(self):
        fake = psec.make_fakes()["aws"]
        rows = [("w1", STAMP, f"key {fake}", {"aaak_source": "x"}), ("w2", STAMP, "clean", None)]
        before = sd.scan_window(list(rows), self.real_redact, None)
        with mock.patch.object(sd.time, "monotonic", lambda: 0.0):
            after = sd.scan_window(list(rows), self.real_redact, None, deadline=10.0, progress=sd.WindowProgress())
        assert after == before


if __name__ == "__main__":
    unittest.main()
