"""CHECK palace-secret-drawers: what a run cut at its deadline did not judge, the next run judges first (Flow 74811eb2).

A run stops at 12 min. The next one looked at a fresh 24 h only, so a drawer the cut run had not reached could age out
without ever being judged (CodeRabbit on #486). Now a cut run keeps its window and the last drawer up to which every
one was judged, and the next run reads the rest of that window before its own.

The database is a fake that filters, orders and resumes as the SQL's named parameters say; the clock is a fake that the
redactor advances.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"check_{name}", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sd = _load("secret_drawers")
psec = _load("palace_secrets")

SHARED, PRIVATE = sd.TABLES
NIGHT = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.timezone.utc)  # the first run
HOUR = dt.timedelta(hours=1)
Drawer = collections.namedtuple("Drawer", "id wing filed doc table")


def drawers(wing, count, hours_ago=2.0, table=SHARED, at=NIGHT):
    """``count`` clean drawers of one wing, a second apart; each document is the drawer's own id."""
    start = at - dt.timedelta(hours=hours_ago)
    out = []
    for i in range(count):
        name = f"{wing}-{table[10:13]}-{hours_ago:g}-{i:03d}"
        out.append(Drawer(name, wing, (start + dt.timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), name, table))
    return out


class ResumeCutWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="secret-drawers-resume."))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        try:
            from mempalace import redact as redact_mod
        except ImportError:
            self.skipTest("mempalace not importable")
        self.redact_mod = redact_mod
        self.real = redact_mod.redact
        self.palace: list[Drawer] = []
        self.state = self.tmp / "palace-secret-drawers.carried.json"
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

    def run_at(self, now, budget=None, started=0.0, during=None, fail=None):
        """One run at ``now`` that can judge ``budget`` drawers (None: all). Returns (its line, the documents judged,
        in order). ``during`` is called at the first redaction; ``fail`` is raised at the first window query."""
        palace, clock, seen = self.palace, [started], []
        step = 0.0 if budget is None else sd.RUN_DEADLINE_S / budget

        def redact(text):
            if during is not None and not seen:
                during()
            seen.append(text)
            clock[0] += step * 1.0001
            return self.real(text)

        class Cur:
            rows = ()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def fetchall(self):
                return []

            def execute(self, sql, params=None):
                if params is None or "parent_drawer_id" in sql or "regexp_matches" in sql:
                    return self
                if fail is not None and "document" in sql:
                    raise fail
                table = PRIVATE if PRIVATE in sql else SHARED
                named = params if isinstance(params, dict) else {"low": params[-1]}
                got = [d for d in palace if d.table == table and d.filed >= named["low"]]
                if "high" in named:
                    got = [d for d in got if d.filed < named["high"]]
                if "id" in named:
                    after = (named["wing"], named["filed"], named["id"])
                    past = ", id) > (" in sql
                    got = [d for d in got if (d.wing, d.filed, d.id) > after or (not past and (d.wing, d.filed, d.id) == after)]
                # No order asked for: any may come. Here the last filed first, in the reverse of the ids.
                got.sort(key=lambda d: (d.wing, d.filed, d.id), reverse="order by wing, metadata->>'filed_at', id" not in sql)
                if "document" not in sql:
                    self.rows = [(d.wing, d.filed) for d in got]
                else:
                    self.rows = [(d.wing, d.filed, d.doc, None, False, d.id)[: 6 if ", id from" in sql else 5] for d in got]
                return self

            def __iter__(self):
                return iter(self.rows)

        class Conn(Cur):
            def cursor(self, name=None):
                return Cur()

        class Fixed(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.astimezone(tz)

        fixed = type("dt", (), {"datetime": Fixed, "timedelta": dt.timedelta, "timezone": dt.timezone})
        pg = type(sys)("psycopg")
        pg.connect = lambda *a, **k: Conn()
        dsn = self.tmp / "env"
        dsn.write_text("MEMPALACE_POSTGRES_DSN=postgresql://u@h/db\n")
        buf = io.StringIO()
        with (
            mock.patch.dict(sys.modules, {"psycopg": pg}),
            mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(self.tmp), "PALACE_CHECKS_DSN_FILE": str(dsn)}),
            mock.patch.object(sd, "daemon_start", lambda: None),
            mock.patch.object(sd, "daemon_redact_sha", lambda: None),
            mock.patch.object(sd, "dt", fixed),
            mock.patch.object(sd.time, "monotonic", lambda: clock[0]),
            mock.patch.object(sd, "PROCESS_STARTED", 0.0),
            mock.patch.object(sd, "WORKERS", 1),  # a worker cannot see this clock
            mock.patch.object(self.redact_mod, "redact", redact),
            contextlib.redirect_stdout(buf),
        ):
            self.assertEqual(sd.main(), 0)
        return buf.getvalue(), seen

    def ids(self):
        return sorted(d.doc for d in self.palace)

    # --- the order's case

    def test_a_run_25_h_after_a_cut_one_still_judges_what_it_left(self):
        fake = psec.make_fakes()["aws"]
        self.palace = drawers("w1", 5) + drawers("w2", 5)
        self.palace[-1] = self.palace[-1]._replace(doc=f"key {fake} here")
        cut, _ = self.run_at(NIGHT, budget=4)
        self.assertIn(" warn · ", cut)
        self.assertNotIn("aws", cut)
        line, _ = self.run_at(NIGHT + 25 * HOUR)
        self.assertIn(" fail · ", line)
        self.assertIn("w2 (aws×1)", line)
        self.assertNotIn(fake, line)

    def test_the_next_run_starts_after_the_last_judged_drawer_and_then_judges_its_own_window(self):
        self.palace = drawers("w1", 5) + drawers("w2", 5) + drawers("w1", 3, table=PRIVATE)
        _, first = self.run_at(NIGHT, budget=7)
        self.assertEqual(len(first), 7)
        fresh = drawers("a0", 4, hours_ago=1, at=NIGHT + 25 * HOUR)
        self.palace += fresh
        line, second = self.run_at(NIGHT + 25 * HOUR)
        self.assertEqual(sorted(first + second), self.ids())  # every drawer once over the two runs
        self.assertEqual(second[-4:], [d.doc for d in fresh])  # its own window last, though its wing sorts first
        self.assertIn(" ok · ", line)
        self.assertIn("4 drawers filed since Sun 13:00 and 6 left by a cut run (filed since Sat 12:00)", line)
        self.assertFalse(self.state.exists())

    def test_a_backlog_over_several_cut_runs_is_judged_in_the_end(self):
        self.palace = drawers("w1", 6) + drawers("w2", 6, table=PRIVATE)
        judged = self.run_at(NIGHT, budget=3)[1]
        for night in (1, 2):
            self.palace += drawers("w1", 3, at=NIGHT + night * 24 * HOUR)
            line, seen = self.run_at(NIGHT + night * 24 * HOUR, budget=4)
            self.assertIn(" warn · ", line)
            judged += seen
        line, seen = self.run_at(NIGHT + 96 * HOUR)
        self.assertIn(" ok · ", line)
        self.assertEqual(sorted(judged + seen), self.ids())
        self.assertFalse(self.state.exists())

    def test_the_cut_line_says_how_far_it_got_and_that_the_rest_is_kept(self):
        self.palace = drawers("w1", 5) + drawers("w2", 5)
        line, _ = self.run_at(NIGHT, budget=7)
        self.assertIn("1 of 2 wings finished, the rest of the window not judged, kept for the next run", line)
        self.assertIn("7 of 10 drawers filed since Sat 12:00", line)
        self.assertIn("the next run judges the rest first", line)
        self.palace += drawers("w3", 2, at=NIGHT + 24 * HOUR)
        line, _ = self.run_at(NIGHT + 24 * HOUR, budget=2)
        self.assertIn("0 of 2 drawers filed since Sun 12:00 and 2 of 3 left by a cut run (filed since Sat 12:00)", line)

    # --- no drawer is judged twice in one run, none is dropped

    def test_a_rerun_soon_after_a_cut_run_judges_each_drawer_once(self):
        # The new window covers nearly all of the old one: only what is older than its start is carried.
        self.palace = drawers("w1", 3, hours_ago=23.75) + drawers("w2", 5)
        self.run_at(NIGHT, budget=1)
        line, seen = self.run_at(NIGHT + HOUR)
        self.assertEqual(sorted(seen), self.ids()[1:])
        self.assertIn(" ok · ", line)
        self.assertFalse(self.state.exists())

    def test_a_run_cut_before_its_scan_keeps_the_whole_window(self):
        self.palace = drawers("w1", 5)
        line, seen = self.run_at(NIGHT, started=sd.RUN_DEADLINE_S + 1.0)
        self.assertEqual(seen, [])
        self.assertIn("0 of ? drawers", line)
        self.assertEqual(sorted(self.run_at(NIGHT + 25 * HOUR)[1]), self.ids())

    def test_a_drawer_filed_after_the_cut_run_is_not_part_of_what_it_left(self):
        self.palace = drawers("w1", 2)
        self.run_at(NIGHT, budget=1)
        self.palace += drawers("w1", 1, hours_ago=-0.5)  # half an hour after the cut run
        _, seen = self.run_at(NIGHT + 2 * HOUR)
        self.assertEqual(len(seen), len(set(seen)))

    def test_a_drawer_with_no_readable_time_is_judged_by_the_run_s_own_window_only(self):
        self.palace = drawers("w1", 3)
        self.run_at(NIGHT, budget=1)
        self.palace.append(Drawer("odd", "w9", "sometime", "odd", SHARED))
        _, seen = self.run_at(NIGHT + 25 * HOUR)
        self.assertEqual(seen.count("odd"), 1)

    def test_a_drawer_with_no_readable_time_that_a_cut_run_left_is_judged_by_the_next(self):
        # The next run asks for its own window from 14 h before its start. "old" sorts below that as text, "new" does not.
        self.palace = drawers("w1", 3)
        self.palace += [Drawer(i, "w9", at, i, SHARED) for i, at in (("old", "2026-12-26T14:99Z"), ("new", "2026-12-27T10:99Z"))]
        self.run_at(NIGHT, budget=1)
        line, seen = self.run_at(NIGHT + 25 * HOUR)
        self.assertEqual(sorted(seen), sorted([self.palace[1].doc, self.palace[2].doc, "old", "new"]))
        self.assertIn(" ok · ", line)

    def test_a_drawer_with_no_readable_time_between_the_carried_and_the_own_window_is_judged(self):
        # "gap" sorts more than 14 h after the cut run's end, and below what a run three days later asks for.
        self.palace = drawers("w1", 3) + [Drawer("gap", "w9", "2026-12-28T10:99Z", "gap", SHARED)]
        self.run_at(NIGHT, budget=1)
        _, seen = self.run_at(NIGHT + 72 * HOUR)
        self.assertEqual(seen, [self.palace[1].doc, self.palace[2].doc, "gap"])

    def test_a_drawer_filed_between_two_windows_is_not_taken_for_a_carried_one(self):
        self.palace = drawers("w1", 3)
        self.run_at(NIGHT, budget=1)
        self.palace += drawers("w1", 1, hours_ago=-22)  # after the cut run, and before the next one's window
        line, seen = self.run_at(NIGHT + 72 * HOUR)
        self.assertEqual(seen, [d.doc for d in self.palace[1:3]])
        self.assertIn("2 left by a cut run", line)

    def test_the_oldest_carried_window_is_judged_first(self):
        self.palace = drawers("w9", 3)
        self.run_at(NIGHT, budget=1)
        self.palace += drawers("w1", 3, at=NIGHT + 24 * HOUR)
        # Cut before its scan: the first night's rest and this night's whole window are both carried.
        self.run_at(NIGHT + 24 * HOUR, started=sd.RUN_DEADLINE_S + 1.0)
        self.assertEqual(len(json.loads(self.state.read_text())["windows"]), 2)
        _, seen = self.run_at(NIGHT + 49 * HOUR)
        self.assertEqual(seen, [d.doc for d in self.palace[1:]])

    # --- the clock was set back: a carried window begins inside the run's own, which has no upper end

    def test_after_the_clock_was_set_back_the_run_s_own_window_judges_what_a_cut_run_left(self):
        self.palace = drawers("w1", 3) + drawers("w2", 3, hours_ago=1)  # w2: filed after the second run's clock
        self.run_at(NIGHT, budget=1)
        line, seen = self.run_at(NIGHT - 2 * HOUR)
        self.assertEqual(seen, [d.doc for d in self.palace])
        self.assertIn(" ok · ", line)
        self.assertFalse(self.state.exists())

    def test_a_cut_run_whose_clock_was_set_back_keeps_the_later_end(self):
        self.palace = drawers("w1", 3) + drawers("w2", 3, hours_ago=1)
        self.run_at(NIGHT, budget=1)
        self.run_at(NIGHT - 2 * HOUR, budget=1)
        _, seen = self.run_at(NIGHT + 25 * HOUR)  # its own window begins after every one of them
        self.assertEqual(seen, [d.doc for d in self.palace[1:]])

    # --- answers come in any order from the workers

    def test_the_position_kept_is_before_the_first_drawer_without_an_answer(self):
        for order in ((3, 0, 1, 4), (3, 1, 0, 4)):  # 2 is still out at the deadline; 0 last moves it past 1 as well
            with self.subTest(order):
                self.assertEqual(self.position_after(order), [(SHARED, "w1", "t", "id1")])

    def position_after(self, order):
        """What is left of a window of five drawers when only those of ``order`` were answered, in that order."""
        window = sd.Window(NIGHT - 24 * HOUR, NIGHT)

        class Workers:
            def map(self, kind, jobs, deadline):
                keeps = [keep for keep, _job in jobs]
                for i in order:
                    yield keeps[i], (0, {})
                yield keeps[min(set(range(5)) - set(order))], sd.LATE

        progress = sd.WindowProgress([window])
        rows = []

        def stream():
            for i in range(5):
                rows.append(i)
                progress.handed(window, (SHARED, "w1", "t", f"id{i}"))
                yield "w1", "2026-12-27T10:00:00Z", "x", None

        *_, n = sd.scan_window(stream(), str, None, progress=progress, workers=Workers())
        self.assertEqual(n, len(order))
        self.assertTrue(progress.late)
        return [w.at for w in progress.left()]

    # --- the file

    def test_the_file_is_the_owner_s_alone_and_holds_no_drawer_text(self):
        self.palace = [d._replace(doc="TEXT " + d.doc) for d in drawers("w1", 3)]
        self.run_at(NIGHT, budget=1)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertNotIn("TEXT", self.state.read_text())
        self.assertEqual([p.name for p in self.tmp.glob("*.tmp")], [])

    def test_a_file_that_cannot_be_read_is_said_once_never_ok(self):
        good = {"start": "2026-12-26T12:00:00+00:00", "end": "2026-12-27T12:00:00+00:00", "at": None}
        for bad in (
            "not json",
            "{}",
            '{"windows": 3}',
            json.dumps({"windows": [{**good, "start": "2026-12-26T12:00:00"}]}),
            json.dumps({"windows": [{**good, "at": ["pg_authid", "w", "t", "i"]}]}),
            json.dumps({"windows": [{**good, "at": [SHARED, "w", "t"]}]}),
            json.dumps({"windows": [{"start": 1, "end": 2, "at": None}]}),
        ):
            with self.subTest(bad):
                self.palace = drawers("w1", 1)
                self.state.write_text(bad)
                line, _ = self.run_at(NIGHT)
                self.assertIn(" warn · ", line)
                self.assertIn("what an earlier cut run left cannot be read", line)
                self.assertIn(" ok · ", self.run_at(NIGHT)[0])

    def test_a_file_that_cannot_be_written_is_said(self):
        self.palace = drawers("w1", 3)
        with mock.patch.object(sd, "_save_json", side_effect=OSError):
            line, _ = self.run_at(NIGHT, budget=1)
        self.assertIn("the rest of the window not judged and NOT kept for the next run", line)
        self.assertNotIn("the next run judges the rest first", line)
        self.assertNotIn("could not be updated", line)  # said once, in the words of a cut run

    def test_a_file_that_cannot_be_removed_is_said_and_never_ok(self):
        self.palace = drawers("w1", 3)
        self.run_at(NIGHT, budget=1)
        unlink = Path.unlink

        def refuse(path, *a, **k):
            if path == self.state:
                raise PermissionError
            return unlink(path, *a, **k)

        with mock.patch.object(Path, "unlink", refuse):
            line, seen = self.run_at(NIGHT + 25 * HOUR)
        self.assertEqual(len(seen), 2)
        self.assertIn(" warn · ", line)
        self.assertIn("the file of what cut runs left could not be updated, so the next run judges it again", line)
        self.assertNotIn("run deadline", line)
        self.assertIn(" ok · ", self.run_at(NIGHT + 25 * HOUR)[0])

    def test_a_failed_run_leaves_what_was_carried_as_it_was(self):
        self.palace = drawers("w1", 3)
        self.run_at(NIGHT, budget=1)
        before = self.state.read_text()
        line, _ = self.run_at(NIGHT + 25 * HOUR, fail=RuntimeError("no"))
        self.assertIn(" fail · ", line)
        self.assertEqual(self.state.read_text(), before)
        self.assertEqual(len(self.run_at(NIGHT + 26 * HOUR)[1]), 2)

    def test_a_window_another_run_left_meanwhile_is_not_lost(self):
        self.palace = drawers("w1", 3) + drawers("w2", 3)
        self.run_at(NIGHT, budget=2)
        other = {"start": "2026-12-20T00:00:00+00:00", "end": "2026-12-21T00:00:00+00:00", "at": None}

        def another():
            data = json.loads(self.state.read_text())
            data["windows"].append(other)
            self.state.write_text(json.dumps(data))

        self.run_at(NIGHT + 25 * HOUR, during=another)
        self.assertEqual(json.loads(self.state.read_text()), {"windows": [other]})


if __name__ == "__main__":
    unittest.main()
