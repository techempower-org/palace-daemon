"""CHECK palace-refile-zero: a slice stopped at its budget resumes where it stopped, and wraps once read to its end.

The rotating slice is read in keyset pages by id until ``PALACE_REFILE_BUDGET_S``. Each run of a slice started at its
lowest id again, so a slice bigger than the budget had its tail never judged: seven runs of the same slice in a row
stopped at the same place. Now a budget stop leaves a resume point (the table and the last judged id) in a 0600 file
in the line dir, and the next run of that slice starts after it; a run that reads the slice to its end clears the
point, so the run after starts at the top again.

Fakes only: a connection answering the refile's queries over per-table rows, a fake redactor, and a fake clock that
lets a set number of pages through. No database, no real 2400 s.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

import secret_drawers  # noqa: E402,F401  (palace_secrets imports it lazily; it reads time.monotonic() at import)


def _load(name):
    spec = importlib.util.spec_from_file_location(f"resume_{name}", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


psec = _load("palace_secrets")
rz = _load("refile_zero")
rz.psec = psec

NEEDLE = "SECRETVALUE12"
NOW = dt.datetime(2026, 12, 26, 9, 0, tzinfo=dt.timezone.utc)
OLD = "2026-12-01T00:00:00+00:00"  # outside the 26 h window: only the slice reads these
N = 7


def fake_redact(text):
    return re.sub(r"AKIA[A-Z0-9]{16}", "[redacted fake key]", text.replace(NEEDLE, "[redacted fake]"))


def row(did, doc="plain", filed=OLD):
    return (did, "w", doc, {"filed_at": filed}, "a", "b", "c")


def slice_ids(k: int, count: int, prefix: str = "d") -> list:
    """``count`` ids in slice ``k`` of N, in id order (the order the keyset reads them)."""
    out = [f"{prefix}{i:06d}" for i in range(count * N * 3) if psec.slice_of(f"{prefix}{i:06d}", N) == k]
    return sorted(out)[:count]


class Conn:
    """The refile's queries over ``tables`` ({table: rows}): the window query, the slice query (id > last, slice k of
    n, ordered, limited) and the split-chunk query. Records each slice query as (table, last); a write fails."""

    def __init__(self, tables: dict):
        self.tables = {t: list(rows) for t, rows in tables.items()}
        self.slice_queries: list = []

    def execute(self, sql, params=None):
        assert not sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")), sql
        res = mock.MagicMock()
        if sql.lstrip().upper().startswith("SET"):
            return res
        table = re.search(r"FROM (\w+)", sql).group(1)
        rows = self.tables.get(table, [])
        if "mod(get_byte" in sql:
            last, n, k, limit = params
            self.slice_queries.append((table, last))
            res.fetchall.return_value = sorted(
                (r for r in rows if r[0] > last and psec.slice_of(r[0], n) == k), key=lambda r: r[0]
            )[:limit]
        elif "parent_drawer_id' = ANY" in sql:
            res.fetchall.return_value = []
        else:
            res.fetchall.return_value = list(rows)
        return res

    # body() opens it as a context manager
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def pages_then_stop(conn, pages: int):
    """A fake time.monotonic for palace_secrets: 0 until ``conn`` has answered ``pages`` more slice queries (an
    empty one that ends a table counts), then far past any deadline, so the budget stops before the next one."""
    start = len(conn.slice_queries)

    def monotonic():
        return 0.0 if len(conn.slice_queries) - start < pages else 1e9

    return monotonic


class _Base(unittest.TestCase):
    TABLES = ("mempalace_drawers",)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "palace-refile-zero.resume.json"
        for p in (
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "meta_redactor", lambda: list),
            mock.patch.object(psec, "TABLES", self.TABLES),
            mock.patch.object(psec, "strong_passes", lambda: (None, None)),
            mock.patch.object(rz.time, "monotonic", lambda: 0.0),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.k = rz.today_slice(NOW, N)

    def _point(self, k):
        try:
            data = json.loads(self.state.read_text())
        except FileNotFoundError:
            return None
        return data.get("points", {}).get(str(k))

    def measure(self, conn, pages=None, budget=60, **kw):
        # rz.time and psec.time are one module: this clock also sets the deadline (0 + budget), so pages >= 1
        clock = pages_then_stop(conn, pages) if pages is not None else (lambda: 0.0)
        with mock.patch.object(psec.time, "monotonic", clock):
            m = rz.measure(conn, NOW, n=N, budget=budget, page=20, resume_path=self.state, **kw)
        rz.keep_resume(m, self.state)  # body()'s next step once the run's line is saved
        return m


class ResumePoint(_Base):
    def test_a_budget_stop_leaves_a_resume_point_and_the_next_run_starts_after_it(self):
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        first = self.measure(conn, pages=1)
        self.assertTrue(first["b"]["stopped"])
        self.assertEqual(first["b"]["read"], 20)
        self.assertTrue(self.state.exists(), "a budget stop must leave a resume point")

        conn.slice_queries.clear()
        second = self.measure(conn)
        self.assertEqual(conn.slice_queries[0], ("mempalace_drawers", ids[19]), "the next run starts after it")
        self.assertEqual(second["b"]["read"], 30, "only the rest of the slice is read")
        self.assertTrue(second["b"]["complete"])
        self.assertTrue(second["b"]["resumed"])

    def test_the_tail_past_the_budget_is_judged_by_the_next_run(self):
        """The reported case: every run stopped at the same place, so a drawer in the tail was never judged."""
        ids = slice_ids(self.k, 50)
        rows = [row(i, doc=f"token {NEEDLE}" if i == ids[45] else "plain") for i in ids]
        conn = Conn({"mempalace_drawers": rows})
        # three runs of one page each: on main every one reads the first page again and finds nothing
        found = [self.measure(conn, pages=1)["b"]["found"] for _night in range(3)]
        self.assertEqual(found, [0, 0, 1], "the drawer past the first two pages must be judged by the third run")

    def test_a_slice_read_to_its_end_wraps_to_the_top(self):
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        self.measure(conn, pages=1)
        self.measure(conn)  # reads the rest, to the end
        self.assertFalse(self._point(self.k), "a slice read to its end leaves no resume point")
        conn.slice_queries.clear()
        third = self.measure(conn)
        self.assertEqual(conn.slice_queries[0], ("mempalace_drawers", ""), "the run after the end starts at the top")
        self.assertEqual(third["b"]["read"], 50)
        self.assertFalse(third["b"]["resumed"])

    def test_a_stop_before_any_page_keeps_the_point_where_it_was(self):
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        self.measure(conn, pages=1)
        before = self._point(self.k)
        stopped = self.measure(conn, budget=0)  # the deadline is now: stopped before the first page
        self.assertTrue(stopped["b"]["stopped"])
        self.assertEqual(stopped["b"]["read"], 0)
        self.assertEqual(self._point(self.k), before, "no page judged: the point must not move (nor reset)")

    def test_two_budget_stops_in_a_row_move_the_point_on(self):
        ids = slice_ids(self.k, 70)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        self.measure(conn, pages=1)
        self.assertEqual(self._point(self.k), ["mempalace_drawers", ids[19]])
        self.measure(conn, pages=1)
        self.assertEqual(self._point(self.k), ["mempalace_drawers", ids[39]])

    def test_each_slice_keeps_its_own_point(self):
        other = (self.k + 1) % N
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids + slice_ids(other, 50)]})
        self.measure(conn, pages=1)
        tomorrow = NOW + dt.timedelta(days=1)
        with mock.patch.object(psec.time, "monotonic", pages_then_stop(conn, 1)):
            m = rz.measure(conn, tomorrow, n=N, budget=60, page=20, resume_path=self.state)
        rz.keep_resume(m, self.state)
        self.assertEqual(self._point(self.k), ["mempalace_drawers", ids[19]], "another slice's run keeps this one's")
        self.assertIsNotNone(self._point(other))

    def test_a_point_saved_under_another_slice_count_is_not_used(self):
        ids = slice_ids(self.k, 50)
        self.state.write_text(json.dumps({"slices": N + 2, "points": {str(self.k): ["mempalace_drawers", ids[30]]}}))
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        self.measure(conn)
        self.assertEqual(conn.slice_queries[0], ("mempalace_drawers", ""))

    def test_an_unreadable_point_starts_at_the_top_and_the_check_still_reads(self):
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        for junk in ("not json", json.dumps({"slices": N, "points": {str(self.k): ["no_such_table", "x"]}}),
                     json.dumps({"slices": N, "points": {str(self.k): [1, 2]}})):
            with self.subTest(junk=junk[:20]):
                self.state.write_text(junk)
                conn.slice_queries.clear()
                m = self.measure(conn)
                self.assertEqual(conn.slice_queries[0], ("mempalace_drawers", ""))
                self.assertTrue(m["b"]["complete"])

    def test_load_refuses_a_point_that_is_not_a_table_and_an_id(self):
        """Each field is checked on its own: a gone table, an id that is not text, a slice past N, a bad key."""
        for points in ({str(self.k): ["mempalace_gone", "d00001"]},
                       {str(self.k): ["mempalace_drawers", 5]},
                       {str(self.k): ["mempalace_drawers"]},
                       {str(N + 1): ["mempalace_drawers", "d00001"]},
                       {"x": ["mempalace_drawers", "d00001"]}):
            with self.subTest(points=points):
                self.state.write_text(json.dumps({"slices": N, "points": points}))
                for k in range(N + 2):
                    self.assertIsNone(rz.load_resume(self.state, k, N))
        self.state.write_text(json.dumps({"slices": N, "points": {str(self.k): ["mempalace_drawers", "d00001"]}}))
        self.assertEqual(rz.load_resume(self.state, self.k, N), ("mempalace_drawers", "d00001"))

    def test_the_point_file_is_owner_only_and_holds_no_document_text(self):
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i, doc=f"body {NEEDLE}") for i in ids]})
        self.measure(conn, pages=1)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        text = self.state.read_text()
        self.assertNotIn(NEEDLE, text)
        self.assertNotIn("body", text)

    def test_the_line_says_it_resumed_and_prints_no_id(self):
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        line1 = rz.render(self.measure(conn, pages=1))
        self.assertIn("stopped at the budget", line1)
        self.assertIn("the next run of this slice resumes there", line1)
        line2 = rz.render(self.measure(conn))
        self.assertIn("read to its end", line2)
        self.assertIn("resumed", line2)
        for text in (line1, line2):
            for did in ids:
                self.assertNotIn(did, text)

    def test_a_point_that_cannot_be_saved_is_said_on_the_line(self):
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        blocker = Path(self.tmp.name) / "not-a-dir"
        blocker.write_text("x")
        self.state = blocker / "palace-refile-zero.resume.json"  # its parent is a file: the write fails
        m = self.measure(conn, pages=1)
        self.assertFalse(m["b"]["resume_saved"])
        text = rz.render(m)
        self.assertIn("its resume point could not be saved", text)
        self.assertNotIn("resumes there", text)

    def test_without_a_point_file_the_measurement_is_as_before(self):
        """measure() with no resume_path (the tests of the check, a by-hand run) reads from the top and saves none."""
        ids = slice_ids(self.k, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        with mock.patch.object(psec.time, "monotonic", pages_then_stop(conn, 1)):
            m = rz.measure(conn, NOW, n=N, budget=60, page=20)
        self.assertTrue(m["b"]["stopped"])
        self.assertFalse(self.state.exists())


class ResumeAcrossTables(_Base):
    TABLES = ("mempalace_closets", "mempalace_private_drawers", "mempalace_drawers")

    def test_a_stop_in_the_second_table_resumes_there_and_skips_the_first(self):
        closets = slice_ids(self.k, 10, "c")
        private = slice_ids(self.k, 50, "p")
        drawers = slice_ids(self.k, 10, "d")
        conn = Conn({"mempalace_closets": [row(i) for i in closets],
                     "mempalace_private_drawers": [row(i) for i in private],
                     "mempalace_drawers": [row(i) for i in drawers]})
        # query 1: the closets' 10; query 2: the empty one that ends them; query 3: private's first 20
        self.measure(conn, pages=3)
        self.assertEqual(self._point(self.k), ["mempalace_private_drawers", private[19]])
        conn.slice_queries.clear()
        m = self.measure(conn)
        self.assertEqual(conn.slice_queries[0], ("mempalace_private_drawers", private[19]))
        self.assertNotIn("mempalace_closets", {t for t, _last in conn.slice_queries})
        self.assertEqual(m["b"]["read"], 30 + 10)
        self.assertTrue(m["b"]["complete"])


class ResumePages(unittest.TestCase):
    """refile_pages itself: where it stopped, and a start point."""

    def setUp(self):
        for p in (
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "meta_redactor", lambda: list),
            mock.patch.object(psec, "TABLES", ("mempalace_drawers",)),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_a_budget_stop_records_the_table_and_the_last_judged_id(self):
        ids = slice_ids(2, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        progress: dict = {}
        with mock.patch.object(psec.time, "monotonic", pages_then_stop(conn, 2)):
            list(psec.refile_pages(conn, 2, N, {}, progress, stop_at=1.0, page=20))
        self.assertTrue(progress["stopped"])
        self.assertEqual(progress["resume"], ("mempalace_drawers", ids[39]))

    def test_a_start_point_reads_only_after_it_and_a_full_read_leaves_none(self):
        ids = slice_ids(2, 50)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        progress: dict = {}
        list(psec.refile_pages(conn, 2, N, {}, progress, page=20, start=("mempalace_drawers", ids[39])))
        self.assertEqual(conn.slice_queries[0], ("mempalace_drawers", ids[39]))
        self.assertEqual(progress["rows"], 10)
        self.assertTrue(progress["complete"])
        self.assertIsNone(progress["resume"])

    def test_a_start_point_in_a_table_that_is_gone_reads_from_the_top(self):
        ids = slice_ids(2, 30)
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        progress: dict = {}
        list(psec.refile_pages(conn, 2, N, {}, progress, page=20, start=("mempalace_gone", ids[10])))
        self.assertEqual(conn.slice_queries[0], ("mempalace_drawers", ""))
        self.assertEqual(progress["rows"], 30)


class BodyResumes(unittest.TestCase):
    """The nightly entry point keeps the point in the line dir between two runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env_file = Path(self.tmp.name) / "env"
        env_file.write_text("MEMPALACE_POSTGRES_DSN=postgresql://fake\n")
        self.lines: list = []
        for p in (
            mock.patch.dict(os.environ, {"PALACE_CHECKS_DSN_FILE": str(env_file),
                                         "PALACE_CHECKS_DIR": self.tmp.name,
                                         "PALACE_REFILE_SLICES": str(N)}),
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "meta_redactor", lambda: list),
            mock.patch.object(psec, "TABLES", ("mempalace_drawers",)),
            mock.patch.object(psec, "strong_passes", lambda: (None, None)),
            mock.patch.object(rz, "emit", lambda _n, t: self.lines.append(t)),
            mock.patch.object(rz, "saved", lambda _n: True),  # each line saved, as emit reports it
            mock.patch.object(rz.time, "monotonic", lambda: 0.0),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_the_second_nightly_run_starts_where_the_first_stopped(self):
        k = rz.today_slice(dt.datetime.now(dt.timezone.utc), N)
        ids = slice_ids(k, 4100)  # more than two 2000-row pages
        conn = Conn({"mempalace_drawers": [row(i) for i in ids]})
        fake = mock.MagicMock()
        fake.connect.return_value = conn
        with mock.patch.dict(sys.modules, {"psycopg": fake}):
            with mock.patch.object(psec.time, "monotonic", pages_then_stop(conn, 1)):
                rz.body()
            conn.slice_queries.clear()
            with mock.patch.object(psec.time, "monotonic", pages_then_stop(conn, 1)):
                rz.body()
        self.assertEqual(len(self.lines), 2, self.lines)
        self.assertIn("stopped at the budget", self.lines[0])
        self.assertEqual(conn.slice_queries[0], ("mempalace_drawers", ids[psec.PAGE - 1]),
                         "the second run must start after the first run's last judged id")


class FailingConn(Conn):
    """A Conn whose slice query raises once it has answered ``ok`` of them (a statement timeout partway)."""

    def __init__(self, tables: dict, ok: int):
        super().__init__(tables)
        self.ok = ok

    def execute(self, sql, params=None):
        if "mod(get_byte" in sql and len(self.slice_queries) >= self.ok:
            raise TimeoutError("fake statement timeout")
        return super().execute(sql, params)


class BodySavesThePointAfterTheLine(unittest.TestCase):
    """The point moves only after the run's line is saved (pd#519 r1): a line that is not saved, or a kill between the
    line and the point, leaves the point where it was, so the next run judges those pages again and names their hits
    on a saved line. A read that fails partway keeps the point too."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env_file = Path(self.tmp.name) / "env"
        env_file.write_text("MEMPALACE_POSTGRES_DSN=postgresql://fake\n")
        self.state = Path(self.tmp.name) / rz.RESUME_FILE
        self.lines: list = []  # (text, the point on disk when the line was emitted)
        self.line_saved = True
        for p in (
            mock.patch.dict(os.environ, {"PALACE_CHECKS_DSN_FILE": str(env_file),
                                         "PALACE_CHECKS_DIR": self.tmp.name,
                                         "PALACE_REFILE_SLICES": str(N)}),
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "meta_redactor", lambda: list),
            mock.patch.object(psec, "TABLES", ("mempalace_drawers",)),
            mock.patch.object(psec, "strong_passes", lambda: (None, None)),
            mock.patch.object(rz, "emit", lambda _n, t: self.lines.append((t, self.point()))),
            mock.patch.object(rz, "saved", lambda _n: self.line_saved),
            mock.patch.object(rz.time, "monotonic", lambda: 0.0),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.k = rz.today_slice(dt.datetime.now(dt.timezone.utc), N)
        self.ids = slice_ids(self.k, 4100)  # more than two 2000-row pages

    def point(self):
        try:
            return json.loads(self.state.read_text()).get("points", {}).get(str(self.k))
        except (FileNotFoundError, IsADirectoryError):
            return None

    def run_body(self, conn, pages=1):
        fake = mock.MagicMock()
        fake.connect.return_value = conn
        with (mock.patch.dict(sys.modules, {"psycopg": fake}),
              mock.patch.object(psec.time, "monotonic", pages_then_stop(conn, pages))):
            rz.body()

    def conn(self):
        return Conn({"mempalace_drawers": [row(i) for i in self.ids]})

    def test_the_line_is_emitted_before_the_point_moves(self):
        self.run_body(self.conn())
        self.assertEqual(len(self.lines), 1, self.lines)
        text, point_then = self.lines[0]
        self.assertIn("stopped at the budget", text)
        self.assertIsNone(point_then, "a kill right after the point moved would lose this run's line")
        self.assertEqual(self.point(), ["mempalace_drawers", self.ids[psec.PAGE - 1]])

    def test_a_first_run_whose_line_was_not_saved_keeps_no_point(self):
        self.line_saved = False
        self.run_body(self.conn())
        self.assertIsNone(self.point())
        self.assertFalse(self.state.exists())

    def test_a_line_that_was_not_saved_leaves_the_point_where_it_was(self):
        self.run_body(self.conn())
        before = self.point()
        self.assertIsNotNone(before)
        self.line_saved = False
        self.run_body(self.conn())
        self.assertEqual(self.point(), before, "the unsaved run's pages are judged again by the next run")

    def test_a_point_that_cannot_be_saved_after_the_line_is_said_on_a_second_line(self):
        self.state.mkdir()  # a directory where the file goes: the save fails
        self.run_body(self.conn())
        self.assertEqual(len(self.lines), 2, [t for t, _ in self.lines])
        self.assertIn("resumes there", self.lines[0][0])
        self.assertIn("its resume point could not be saved", self.lines[1][0])
        self.assertNotIn("resumes there", self.lines[1][0])

    def test_a_point_that_cannot_be_cleared_after_a_full_read_is_said_on_a_second_line(self):
        self.ids = slice_ids(self.k, 50)  # one page: the run reads the slice to its end
        self.state.mkdir()  # a directory where the file goes: clearing it fails
        self.run_body(self.conn(), pages=5)
        self.assertEqual(len(self.lines), 2, [t for t, _ in self.lines])
        self.assertIn("read to its end", self.lines[0][0])
        second = self.lines[1][0]
        self.assertIn("read to its end; its resume point could not be cleared", second)
        self.assertTrue(second.startswith("CHECK palace-refile-zero warn "), second)

    def test_the_line_of_a_full_read_whose_point_was_not_cleared_is_a_warn(self):
        from collections import Counter

        def part():
            return {"read": 1, "found": 0, "refused": Counter(), "wings": Counter(), "kinds": Counter(), "undated": 0}

        m = {"slice": 0, "slices": N, "window_h": 26, "a": part(), "b": part()}
        m["b"].update(stopped=False, complete=True, resumed=True, resume_saved=False)
        text = rz.render(m)
        self.assertIn("read to its end, resumed where its last run stopped; its resume point could not be cleared",
                      text)
        self.assertTrue(text.startswith("CHECK palace-refile-zero warn "), text)
        m["b"]["resume_saved"] = True
        self.assertTrue(rz.render(m).startswith("CHECK palace-refile-zero ok "), "a cleared point stays ok")
        del m["b"]["resume_saved"]  # a measurement built without it (no resume file): nothing to clear
        text = rz.render(m)
        self.assertTrue(text.startswith("CHECK palace-refile-zero ok "), text)
        self.assertNotIn("could not be cleared", text)

    def test_a_read_that_fails_partway_keeps_the_point(self):
        self.run_body(self.conn())
        before = self.point()
        self.assertIsNotNone(before)
        conn = FailingConn({"mempalace_drawers": [row(i) for i in self.ids]}, ok=1)
        self.run_body(conn, pages=5)
        self.assertEqual(len(conn.slice_queries), 1, "one page answered, the next raised")
        self.assertIn("the refile dry run failed", self.lines[-1][0])
        self.assertEqual(self.point(), before, "a failed read must not move the point past pages it did not report")


if __name__ == "__main__":
    unittest.main()
