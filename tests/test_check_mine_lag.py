"""CHECK palace-mine-lag (scripts/checks/mine_lag.py), judged from fictional transcripts and a fake database."""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))
_spec = importlib.util.spec_from_file_location("check_mine_lag", CHECKS / "mine_lag.py")
ml = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ml)

SHAPE = r"^CHECK palace-mine-lag (ok|warn|fail) · .+ · .+$"
UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 14, 21, 0, tzinfo=UTC)
HOME = str(Path.home()).replace("/", "-")
# the fake driver's cancel class: the check recognises a cancel by isinstance of psycopg.errors.QueryCanceled
QC = type("QueryCanceled", (Exception,), {})
TIMEOUT_MSG = "canceling statement due to statement timeout"
USER_MSG = "canceling statement due to user request"


def _write(path: Path, first_ts: str | None = "2026-12-14T08:00:00Z", size: int = 200, age_h: float = 1.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "summary"})]
    if first_ts:
        lines.append(json.dumps({"type": "user", "timestamp": first_ts}))
    text = "\n".join(lines) + "\n"
    path.write_text(text + "x" * max(0, size - len(text)))
    t = time.time() - age_h * 3600
    os.utime(path, (t, t))
    return str(path)


@contextlib.contextmanager
def _tz(name):
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


class Recent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        for d in [self.root, *self.root.iterdir()]:
            if d.is_dir() and not d.is_symlink():
                os.chmod(d, 0o700)
                for f in d.iterdir():
                    if f.is_file() and not f.is_symlink():
                        os.chmod(f, 0o600)
        self.tmp.cleanup()

    def scan(self, now=None, window_h=24):
        return ml.recent_transcripts(self.root, now or time.time(), window_h)

    def test_only_session_files_one_level_deep_in_the_window(self):
        keep = _write(self.root / "-p-a" / "s1.jsonl")
        _write(self.root / "-p-a" / "old.jsonl", age_h=30)
        _write(self.root / "-p-a" / "tiny.jsonl", size=10)
        _write(self.root / "-p-a" / "s1" / "subagents" / "agent-x.jsonl")  # deeper: a subagent, not a session
        _write(self.root / "-p-a" / "notes.txt")
        (self.root / "-p-b").mkdir()
        os.symlink(keep, self.root / "-p-b" / "link.jsonl")  # a symlinked file is not followed
        os.symlink(self.root / "-p-a", self.root / "-p-linkdir")  # nor a symlinked project dir
        (self.root / "loose.jsonl").write_text("x" * 200)  # a file at the root is not a project
        got, unreadable = self.scan()
        self.assertEqual(set(got), {keep})
        self.assertEqual(got[keep], (os.path.getsize(keep), dt.datetime(2026, 12, 14, 8, tzinfo=UTC)))
        self.assertEqual(unreadable, 0)

    def test_window_is_honoured_and_inclusive(self):
        p = _write(self.root / "-p-a" / "s.jsonl", age_h=30)
        now = time.time()
        self.assertEqual(self.scan(now)[0], {})
        self.assertEqual(set(self.scan(now, 48)[0]), {p})
        exact = os.stat(p).st_mtime + 24 * 3600
        self.assertEqual(set(self.scan(exact)[0]), {p})

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_an_unreadable_project_or_transcript_is_counted_not_dropped(self):
        _write(self.root / "-p-ok" / "s.jsonl")
        _write(self.root / "-p-locked" / "s.jsonl")
        os.chmod(self.root / "-p-locked", 0)
        locked = _write(self.root / "-p-ok" / "locked.jsonl")
        os.chmod(locked, 0)
        got, unreadable = self.scan()
        self.assertEqual(len(got), 1)
        self.assertEqual(unreadable, 2)

    def test_a_project_swapped_for_a_symlink_after_listing_is_not_followed(self):
        _write(self.root / "-p-a" / "s.jsonl")
        elsewhere = self.root.parent / (self.root.name + "-elsewhere")
        real_scandir = os.scandir
        calls = []

        def swapping_scandir(target):
            it = real_scandir(target)
            if not calls:  # after root is listed, before the project is opened
                calls.append(1)
                listed = list(it)
                os.rename(self.root / "-p-a", elsewhere)
                os.symlink(elsewhere, self.root / "-p-a")
                return contextlib.nullcontext(listed)
            return it

        try:
            with mock.patch.object(ml.os, "scandir", swapping_scandir):
                got, unreadable = self.scan()
        finally:
            os.unlink(self.root / "-p-a")
            os.rename(elsewhere, self.root / "-p-a")
        self.assertEqual(got, {})
        self.assertEqual(unreadable, 0)

    def test_a_transcript_swapped_for_a_symlink_after_listing_is_not_followed(self):
        _write(self.root / "-p-a" / "s.jsonl")
        decoy = _write(self.root / "-p-b" / "decoy.jsonl")
        real_scandir = os.scandir
        swapped = []

        def swapping_scandir(target):
            with real_scandir(target) as it:
                listed = list(it)
            if not swapped and any(e.name == "s.jsonl" for e in listed):  # listed, not yet opened
                swapped.append(1)
                os.unlink(self.root / "-p-a" / "s.jsonl")
                os.symlink(decoy, self.root / "-p-a" / "s.jsonl")
            return contextlib.nullcontext(listed)

        with mock.patch.object(ml.os, "scandir", swapping_scandir):
            got, unreadable = self.scan()
        self.assertTrue(swapped)
        self.assertEqual(set(got), {decoy})
        self.assertEqual(unreadable, 0)

    def test_missing_root_raises_never_zero(self):
        with self.assertRaises(OSError):
            ml.recent_transcripts(self.root / "absent", time.time(), 24)

    def test_first_timestamp_skips_lines_without_one_and_parses_offsets(self):
        head = b'{"type": "summary"}\nnot json\n{"timestamp": "2026-12-14T08:00:00Z"}\n'
        self.assertEqual(ml.first_timestamp(head), dt.datetime(2026, 12, 14, 8, tzinfo=UTC))
        self.assertIsNone(ml.first_timestamp(b'{"type": "summary"}\n{"timestamp": "garbage"}\n'))
        self.assertIsNone(ml.first_timestamp(b""))


class Times(unittest.TestCase):
    def test_offsets_compare_as_instants(self):
        # text order says the first is later; as instants it is 13 h earlier (xreview r1, finding 1)
        a = ml.instant("2026-12-13T12:00:00+14:00")
        b = ml.instant("2026-12-12T23:00:00-12:00")
        self.assertGreater("2026-12-13T12:00:00+14:00", "2026-12-12T23:00:00-12:00")
        self.assertLess(a, b)
        self.assertEqual(b - a, dt.timedelta(hours=13))

    def test_naive_is_local_time_and_dst_does_not_skew_elapsed(self):
        with _tz("America/Los_Angeles"):
            before = ml.instant("2026-03-08T01:30:00")  # PST, the night clocks spring forward at 02:00
            after = ml.instant("2026-03-08T03:30:00")  # PDT
            self.assertEqual(after - before, dt.timedelta(hours=1))  # one real hour, not two
            self.assertEqual(before.utcoffset(), dt.timedelta(hours=-8))

    def test_unparseable_is_none(self):
        self.assertIsNone(ml.instant("not a time"))
        self.assertIsNone(ml.instant(None))

    def test_strict_shapes(self):
        naive, aware = re.compile(ml.NAIVE_RX), re.compile(ml.AWARE_RX)
        for ok in ("2026-12-14T08:00:00", "2026-12-14T08:00:00.123456"):
            self.assertTrue(naive.match(ok), ok)
            self.assertFalse(aware.match(ok), ok)
        for ok in ("2026-12-14T08:00:00Z", "2026-12-14T08:00:00.5+00:00", "2026-12-14T08:00:00-0800"):
            self.assertTrue(aware.match(ok), ok)
            self.assertFalse(naive.match(ok), ok)
        for bad in ("9999-zz", "2026-12-14 08:00:00", "2026-12-14T08:00", "2026-12-14T08:00:00junk", ""):
            self.assertFalse(naive.match(bad) or aware.match(bad), bad)

    def test_sql_maximises_offset_values_as_instants(self):
        self.assertIn("max((d.metadata->>'filed_at')::timestamptz) FILTER (WHERE d.metadata->>'filed_at' ~ "
                      f"{ml._lit(ml.AWARE_RX)})", ml.SQL)
        self.assertIn("ORDER BY d.metadata->>'filed_at' DESC LIMIT 1", ml.SQL)

    def test_the_query_repeats_each_index_predicate_text_for_text(self):
        # a partial index serves a query only when the planner can prove its predicate from the WHERE clause
        naive_pred = f"(metadata->>'filed_at') ~ {ml._lit(ml.NAIVE_RX)}"
        self.assertTrue(all(naive_pred in cols for cols in ml.INDEXES.values()))
        self.assertIn(f"AND (d.metadata->>'filed_at') ~ {ml._lit(ml.NAIVE_RX)}", ml.SQL)
        self.assertIn(f"AND NOT ((d.metadata->>'filed_at') ~ {ml._lit(ml.NAIVE_RX)})", ml.SQL)
        self.assertEqual(len(ml.INDEX_DDL), 2)
        self.assertTrue(all(d.startswith("CREATE INDEX CONCURRENTLY ") for d in ml.INDEX_DDL))
        self.assertFalse(any("IF NOT EXISTS" in d for d in ml.INDEX_DDL))  # an index that appears is never skipped

    def test_newest_takes_the_later_of_the_two_forms_and_counts_the_rest(self):
        class Conn:
            def execute(self, sql, params=None):
                if sql == ml.INDEX_SQL:
                    return types.SimpleNamespace(fetchall=lambda: [(n,) for n in ml.INDEXES])
                self.params = params
                return types.SimpleNamespace(fetchall=lambda: [
                    ("/a.jsonl", "2026-12-14T12:00:00", NOW + dt.timedelta(hours=1), 0),
                    ("/b.jsonl", "2026-12-10T12:00:00", None, 2),
                    ("/c.jsonl", None, None, 1),
                ])

        conn = Conn()
        with _tz("UTC"):
            got, excluded = ml.newest_drawers(conn, ["/a.jsonl", "/b.jsonl", "/c.jsonl"])
            self.assertEqual(got["/b.jsonl"], dt.datetime(2026, 12, 10, 12, tzinfo=UTC))
        self.assertEqual(got["/a.jsonl"], NOW + dt.timedelta(hours=1))
        self.assertNotIn("/c.jsonl", got)
        self.assertEqual(excluded, 3)
        self.assertEqual(conn.params, {"paths": ["/a.jsonl", "/b.jsonl", "/c.jsonl"]})

    def test_no_lookup_unless_both_indexes_are_built_and_valid(self):
        for have in ([], [ml.NAIVE_IDX], [ml.OTHER_IDX]):
            class Conn:
                calls = []

                def execute(self, sql, params=None, have=have):
                    self.calls.append(sql)
                    return types.SimpleNamespace(fetchall=lambda: [(n,) for n in have])

            conn = Conn()
            with self.assertRaises(ml.IndexesMissing):
                ml.newest_drawers(conn, ["/a.jsonl"])
            self.assertEqual(conn.calls, [ml.INDEX_SQL])  # the catalog only; the lookup never ran
        self.assertIn("i.indisvalid AND i.indisready", ml.INDEX_SQL)

    def test_the_builders_plan_report(self):
        self.assertIsNone(ml.plan_problem(good_plan()))
        bad = {
            "a forward scan (another definition: a sort)": good_plan(direction="Forward"),
            "the naive index under a longer name": good_plan(naive=ml.NAIVE_IDX + "_replacement"),
            "a backward scan of the naive name not keyed on source_file": good_plan(naive_cond=""),
            "the other index under a longer name": good_plan(other=ml.OTHER_IDX + "_replacement"),
            "the other index not keyed on source_file": good_plan(other_cond=""),
            "a sequential scan": good_plan(extra={"Node Type": "Seq Scan", "Relation Name": ml.TABLE}),
        }
        for what, plan in bad.items():
            self.assertIsNotNone(ml.plan_problem(plan), what)

    def test_the_fallback_is_capped_at_20_s(self):
        # with the indexes gone or wrong the lookup may do repeated scans; this timeout is what cuts it off
        self.assertLessEqual(ml.QUERY_TIMEOUT_S, 20)
        self.assertGreater(ml.QUERY_TIMEOUT_S, 0)

    def test_literals_do_not_depend_on_standard_conforming_strings(self):
        lit = ml._lit(ml.NAIVE_RX)
        self.assertTrue(lit.startswith("E'"))
        self.assertIn(r"(\\.[0-9]{1,6})", lit)  # the backslash doubled inside an escape string
        self.assertEqual(ml._lit("a'b"), r"E'a\'b'")


def good_plan(direction="Backward", naive=ml.NAIVE_IDX, other=ml.OTHER_IDX,
              naive_cond="((metadata ->> 'source_file'::text) = p.path)",
              other_cond="((metadata ->> 'source_file'::text) = p.path)", extra=None):
    """The shape of the real EXPLAIN (FORMAT JSON) (postgres 16, the live test's fixture), trimmed."""
    sub = {"Node Type": "Limit", "Plans": [{"Node Type": "Index Scan", "Scan Direction": direction,
                                             "Index Name": naive, "Relation Name": ml.TABLE,
                                             "Index Cond": naive_cond}]}
    agg = {"Node Type": "Aggregate", "Plans": [{"Node Type": "Bitmap Heap Scan", "Relation Name": ml.TABLE,
                                                 "Plans": [{"Node Type": "Bitmap Index Scan", "Index Name": other,
                                                            "Index Cond": other_cond}]}]}
    plans = [{"Node Type": "Function Scan"}, agg, sub] + ([extra] if extra else [])
    return [{"Plan": {"Node Type": "Nested Loop", "Plans": plans}}]

class Assess(unittest.TestCase):
    P = f"/r/{HOME}-Projects-raven/135bb02c-98cb-45a2-87e8-77ef384bc01e.jsonl"
    Q = f"/r/{HOME}-Projects-dreamteam/88cd5146-535b.jsonl"
    N = f"/r/{HOME}/new-session.jsonl"

    def a(self, recent, newest, first=None, unreadable=0):
        return ml.assess(recent, newest, first or {}, NOW, 24, 2, unreadable)

    def test_a_stale_transcript_is_named_by_project_with_age_and_size(self):
        state, fact = self.a({self.P: 266 * 2**20, self.Q: 10}, {self.P: NOW - dt.timedelta(days=16.1),
                                                                   self.Q: NOW - dt.timedelta(hours=3)})
        self.assertEqual(state, "warn")
        self.assertIn("1 lagging over 2 d: raven/135bb02c (16.1 d, 266 MiB)", fact)
        self.assertIn("1 mined within 2 d", fact)
        self.assertNotIn(HOME, fact)

    def test_boundary_is_strictly_over_lag_days_for_drawers_and_first_messages(self):
        two = dt.timedelta(days=2)
        self.assertEqual(self.a({self.P: 1}, {self.P: NOW - two})[0], "ok")
        self.assertEqual(self.a({self.P: 1}, {self.P: NOW - two - dt.timedelta(seconds=1)})[0], "warn")
        fresh = {self.Q: NOW}
        self.assertEqual(self.a({self.N: 1, self.Q: 1}, fresh, {self.N: NOW - two})[0], "ok")
        self.assertEqual(self.a({self.N: 1, self.Q: 1}, fresh, {self.N: NOW - two - dt.timedelta(seconds=1)})[0],
                         "warn")

    def test_never_mined_lags_only_once_its_session_is_older_than_lag_days(self):
        recent = {self.N: 500, self.Q: 10}
        fresh = {self.Q: NOW}
        young = self.a(recent, fresh, {self.N: NOW - dt.timedelta(hours=5)})
        self.assertEqual(young[0], "ok")
        self.assertIn("1 new and not mined yet", young[1])
        old = self.a(recent, fresh, {self.N: NOW - dt.timedelta(days=3)})
        self.assertEqual(old[0], "warn")
        self.assertIn("home/new-sess (no drawer, started 3.0 d ago", old[1])

    def test_no_drawer_and_no_timestamp_is_incomplete_never_ok(self):
        state, fact = self.a({self.N: 500, self.Q: 10}, {self.Q: NOW}, {self.N: None})
        self.assertEqual(state, "warn")
        self.assertIn("incomplete: 1 with no drawer and no timestamp", fact)

    def test_unreadable_inputs_are_incomplete_never_ok(self):
        state, fact = self.a({self.Q: 10}, {self.Q: NOW}, unreadable=2)
        self.assertEqual(state, "warn")
        self.assertIn("incomplete: 2 project dirs or transcripts unreadable", fact)
        self.assertEqual(self.a({}, {}, unreadable=1)[0], "warn")

    def test_a_future_timestamp_is_incomplete_not_fresh(self):
        state, fact = self.a({self.P: 1, self.Q: 1}, {self.P: NOW + dt.timedelta(hours=3), self.Q: NOW})
        self.assertEqual(state, "warn")
        self.assertIn("1 with a timestamp in the future", fact)
        self.assertEqual(self.a({self.P: 1}, {self.P: NOW + dt.timedelta(minutes=5)})[0], "ok")  # within skew

    def test_nothing_written_is_blind(self):
        self.assertEqual(self.a({}, {}), ("warn", "0 session transcripts written in the last 24 h (blind?)"))

    def test_no_fresh_drawer_anywhere_is_blind_even_with_nothing_lagging(self):
        state, fact = self.a({self.N: 500}, {}, {self.N: NOW - dt.timedelta(hours=1)})
        self.assertEqual(state, "warn")
        self.assertIn("blind?", fact)

    def test_nothing_judged_but_some_not_judged_is_incomplete_and_counts_them(self):
        """pd#446 r2 #4 (Flow d088772d): assess({}, ..., not_judged=N) is not blind and not ok."""
        state, fact = ml.assess({}, {}, {}, NOW, 24, 2, not_judged=3)
        self.assertEqual(state, "warn")
        self.assertEqual(fact, "3 session transcripts written in the last 24 h: 0 mined within 2 d, 0 new and not mined"
                               " yet, 3 not judged (lookup cancelled or not run)")
        self.assertNotIn("blind", fact)

    def test_names_are_capped_and_the_rest_counted(self):
        recent = {f"/r/-p{i}/s{i:08d}.jsonl": 1 for i in range(9)}
        newest = {p: NOW - dt.timedelta(days=5) for p in recent}
        state, fact = self.a(recent, newest)
        self.assertEqual(state, "warn")
        self.assertIn("9 lagging", fact)
        self.assertIn("+3 more", fact)
        self.assertEqual(fact.count(" d, 0 MiB)"), ml.NAMED_MAX)

    def test_odd_path_characters_are_labelled(self):
        p = "/r/-p;rm -rf/s$(x).jsonl"
        _, fact = self.a({p: 1}, {p: NOW - dt.timedelta(days=9)})
        self.assertIn("-p?rm?-rf/s??x? (9.0 d", fact)
        self.assertNotIn("$(", fact)
        self.assertNotIn("rm -rf", fact)


class Body(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "projects-secret-token-xyz"
        self.out = Path(self.tmp.name) / "checks"
        self.env_file = Path(self.tmp.name) / "env"
        self.env_file.write_text("MEMPALACE_POSTGRES_DSN=postgresql://fake@127.0.0.1:1/none\n")
        self.patches = [
            mock.patch.dict(os.environ, {"PALACE_MINE_LAG_ROOT": str(self.root), "PALACE_CHECKS_DIR": str(self.out)}),
            mock.patch.object(ml, "ENV_FILE", self.env_file),
            mock.patch.object(ml, "_memory_hold_journal", return_value=[]),   # never the test host's journal
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _run(self, rows=None, raise_exc=None, indexes=None, query_exc=None, slow=0.0):
        """rows: (path, naive, aware, other) per path; each lookup (one path) gets its own row. indexes: the valid
        lookup indexes the catalog reports (default both). query_exc: raised by the lookup itself (after the SET and
        the index check): one exception for every lookup, or {path: exception} for some."""
        captured = {"sql": []}
        have = list(ml.INDEXES) if indexes is None else indexes

        class Conn:
            read_only = False

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                captured["sql"].append(sql)
                if sql.startswith("SET "):
                    return types.SimpleNamespace(fetchall=lambda: [])
                if sql == ml.INDEX_SQL:
                    return types.SimpleNamespace(fetchall=lambda: [(n,) for n in have])
                captured.setdefault("lookups", []).append(list(params["paths"]))
                clock[0] += slow  # the lookups' clock, not a sleep
                exc = query_exc.get(params["paths"][0]) if isinstance(query_exc, dict) else query_exc
                if exc:
                    raise exc
                captured.setdefault("paths", []).extend(params["paths"])
                asked = set(params["paths"])
                return types.SimpleNamespace(fetchall=lambda: [r for r in rows or [] if r[0] in asked])

        def connect(dsn, **kw):
            if raise_exc:
                raise raise_exc
            return Conn()

        fake = types.SimpleNamespace(connect=connect, errors=types.SimpleNamespace(QueryCanceled=QC))
        buf = io.StringIO()
        clock = [0.0]
        with mock.patch.dict(sys.modules, {"psycopg": fake}), contextlib.redirect_stdout(buf), \
                mock.patch.object(ml, "_clock", lambda: clock[0]):
            self.assertEqual(ml.run(ml.NAME, ml.body), 0)
        text = buf.getvalue().strip()
        self.assertRegex(text, SHAPE)
        self.assertEqual((self.out / "palace-mine-lag.line").read_text().strip(), text)
        self.assertNotIn("secret-token", text)
        return text, captured

    def test_end_to_end_warn_names_the_stale_transcript(self):
        stale = _write(self.root / f"{HOME}-Projects-raven" / "135bb02c-aaaa.jsonl")
        fresh = _write(self.root / f"{HOME}-Projects-dreamteam" / "88cd5146-bbbb.jsonl")
        old = (dt.datetime.now() - dt.timedelta(days=16)).isoformat()
        new = dt.datetime.now(UTC) - dt.timedelta(hours=1)
        text, cap = self._run(rows=[(stale, old, None, 0), (fresh, None, new, 0)])
        self.assertIn("CHECK palace-mine-lag warn", text)
        self.assertIn("raven/135bb02c (16.0 d", text)
        self.assertEqual(set(cap["paths"]), {stale, fresh})

    def test_end_to_end_ok(self):
        p = _write(self.root / "-p" / "s.jsonl")
        text, cap = self._run(rows=[(p, dt.datetime.now().isoformat(), None, 0)])
        self.assertIn("CHECK palace-mine-lag ok · 1 session transcripts", text)
        self.assertNotIn("neither shape", text)
        self.assertIn(f"SET statement_timeout = '{ml.QUERY_TIMEOUT_S}s'", cap["sql"])

    def test_the_session_is_read_only_before_any_lookup(self):
        # psycopg's read_only applies to the transactions it starts; under autocommit (this check's connection) a
        # statement starts none, so only the session default makes the lookups read-only (found by review on #426)
        p = _write(self.root / "-p" / "s.jsonl")
        _text, cap = self._run(rows=[(p, dt.datetime.now().isoformat(), None, 0)])
        sql = cap["sql"]
        self.assertIn(ml.READ_ONLY_SQL, sql)
        self.assertEqual(ml.READ_ONLY_SQL, "SET default_transaction_read_only = on")
        first_read = min(i for i, s in enumerate(sql) if not s.startswith("SET "))
        self.assertLess(sql.index(ml.READ_ONLY_SQL), first_read)

    def test_end_to_end_mines_held_for_memory_turn_an_ok_into_a_warn(self):
        p = _write(self.root / "-p" / "s.jsonl")
        held = ["drain-mine: pausing, 3.3 GB available is under the 4 GB mining memory floor; entries requeued"] * 2
        with mock.patch.object(ml, "_memory_hold_journal", return_value=held):
            text, _ = self._run(rows=[(p, dt.datetime.now().isoformat(), None, 0)])
        self.assertIn("CHECK palace-mine-lag warn · 1 session transcripts", text)
        self.assertIn("mines held for memory 2 time(s)", text)

    def test_stamps_of_neither_shape_are_counted_on_the_line(self):
        p = _write(self.root / "-p" / "s.jsonl")
        text, _ = self._run(rows=[(p, dt.datetime.now().isoformat(), None, 3)])
        self.assertIn("CHECK palace-mine-lag ok · 1 session transcripts", text)
        self.assertIn("; 3 drawers with a filed_at of neither shape not counted", text)

    def test_indexes_not_built_fail_and_never_run_the_lookup(self):
        _write(self.root / "-p" / "s.jsonl")
        for have in ([], [ml.NAIVE_IDX]):
            text, cap = self._run(indexes=have, rows=[("x", None, None, 0)])
            self.assertIn("CHECK palace-mine-lag fail · the drawer lookup indexes are not built or not valid (", text)
            self.assertIn("not run. Build them off-peak with scripts/checks/mine_lag_build_indexes.py", text)
            self.assertNotIn(ml.SQL, cap["sql"])
            self.assertNotIn("paths", cap)

    def test_a_cancelled_lookup_names_the_timeout(self):
        _write(self.root / "-p" / "s.jsonl")
        QueryCanceled = QC
        text, _ = self._run(query_exc=QueryCanceled("canceling statement due to statement timeout"))
        self.assertIn(f"CHECK palace-mine-lag fail · the median drawer lookup reached its {ml.QUERY_TIMEOUT_S} s bound"
                      f" (5.00 s): 1 of 1 lookups cancelled at {ml.QUERY_TIMEOUT_S} s (not retried)", text)
        self.assertNotIn("canceling", text)

    def _three(self):
        old = (dt.datetime.now() - dt.timedelta(days=16)).isoformat()
        now = dt.datetime.now().isoformat()
        a = _write(self.root / f"{HOME}-Projects-raven" / "135bb02c-aaaa.jsonl")
        b = _write(self.root / f"{HOME}-Projects-dreamteam" / "88cd5146-bbbb.jsonl")
        c = _write(self.root / f"{HOME}-Projects-money" / "a14d8196-cccc.jsonl")
        return a, b, c, [(a, old, None, 0), (b, now, None, 0), (c, now, None, 0)]

    def test_one_of_three_cancelled_is_a_warn_with_the_count_and_never_retried(self):
        """Sen 2026-12-24 06:33 (Flow 8846ed23): a cancel is counted, not retried; the line says N of M; the cancelled
        transcript is not judged (here it would have read 16 d lagging), the others are."""
        a, b, c, rows = self._three()
        QueryCanceled = QC
        text, cap = self._run(rows=rows, query_exc={a: QueryCanceled("canceling statement due to statement timeout")})
        # the head counts all 3 found (xreview r1 #2 on #446) and names the one not judged
        self.assertIn("CHECK palace-mine-lag warn · 3 session transcripts written in the last 24 h: 2 mined within 2 d,"
                      " 0 new and not mined yet, 1 not judged (lookup cancelled or not run)", text)
        self.assertIn(f"; 1 of 3 lookups cancelled at {ml.QUERY_TIMEOUT_S} s (not retried); median lookup 0.00 s", text)
        self.assertNotIn("raven/135bb02c", text)
        self.assertEqual(sorted(map(tuple, cap["lookups"])), sorted([(a,), (b,), (c,)]))  # one lookup each, no retry
        self.assertNotIn("canceling", text)

    def test_a_lagging_transcript_still_names_itself_beside_a_cancelled_one(self):
        a, b, c, rows = self._three()
        QueryCanceled = QC
        text, _ = self._run(rows=rows, query_exc={b: QueryCanceled(TIMEOUT_MSG)})
        self.assertIn("CHECK palace-mine-lag warn · 1 lagging over 2 d: raven/135bb02c (16.0 d", text)
        self.assertIn("3 session transcripts written in the last 24 h: 1 mined within 2 d, 0 new and not mined yet,"
                      " 1 not judged", text)
        self.assertIn("; 1 of 3 lookups cancelled", text)

    def test_two_of_three_cancelled_fails_on_the_median(self):
        a, b, c, rows = self._three()
        QueryCanceled = QC
        text, cap = self._run(rows=rows, query_exc={a: QueryCanceled(TIMEOUT_MSG), b: QueryCanceled(TIMEOUT_MSG)})
        self.assertIn(f"CHECK palace-mine-lag fail · the median drawer lookup reached its {ml.QUERY_TIMEOUT_S} s bound"
                      f" (5.00 s): 2 of 3 lookups cancelled at {ml.QUERY_TIMEOUT_S} s (not retried)", text)
        self.assertEqual(len(cap["lookups"]), 3)

    def test_slow_lookups_that_all_complete_still_fail_on_the_median(self):
        """xreview r1 #1 on #446: the bound holds with no cancel at all; a completed lookup's wall time can pass it."""
        a, b, c, rows = self._three()
        text, _ = self._run(rows=rows, slow=float(ml.QUERY_TIMEOUT_S))
        self.assertIn(f"CHECK palace-mine-lag fail · the median drawer lookup reached its {ml.QUERY_TIMEOUT_S} s bound"
                      f" (5.00 s): 0 of 3 lookups cancelled", text)

    def test_lookups_just_under_the_bound_pass_it(self):
        a, b, c, rows = self._three()
        text, _ = self._run(rows=rows, slow=ml.QUERY_TIMEOUT_S - 0.01)
        self.assertIn("CHECK palace-mine-lag warn · 1 lagging over 2 d", text)
        self.assertNotIn("lookups cancelled", text)  # no cancel, nothing unjudged: no count on the line

    def test_an_even_count_takes_the_mean_of_the_middle_two(self):
        """Four lookups, two cancelled (5 s) and two fast: the median is 2.5 s, under the bound: a warn."""
        a, b, c, rows = self._three()
        d = _write(self.root / f"{HOME}-Projects-x" / "dddddddd-dddd.jsonl")
        rows.append((d, dt.datetime.now().isoformat(), None, 0))
        QueryCanceled = QC
        text, _ = self._run(rows=rows, query_exc={a: QueryCanceled(TIMEOUT_MSG), b: QueryCanceled(TIMEOUT_MSG)})
        self.assertIn("CHECK palace-mine-lag warn · 4 session transcripts", text)
        self.assertIn("; 2 of 4 lookups cancelled at 5 s (not retried); median lookup 2.50 s", text)

    def test_lookups_the_budget_left_unrun_count_at_the_bound_in_the_median(self):
        """One lookup ran (slowly, past a tiny budget) and two never did: the median of (0.06, 5, 5) is the bound."""
        a, b, c, rows = self._three()
        with mock.patch.object(ml, "RUN_BUDGET_S", 0.05):
            text, cap = self._run(rows=rows, slow=0.06)
        self.assertEqual(len(cap["lookups"]), 1)
        self.assertIn(f"CHECK palace-mine-lag fail · the median drawer lookup reached its {ml.QUERY_TIMEOUT_S} s bound"
                      f" (5.00 s): 0 of 3 lookups cancelled at {ml.QUERY_TIMEOUT_S} s (not retried), 2 not run"
                      " (the 0.05 s budget)", text)

    def test_another_lookup_error_is_still_a_database_fail(self):
        a, b, c, rows = self._three()
        text, _ = self._run(rows=rows, query_exc={b: ConnectionError("gone")})
        self.assertIn("CHECK palace-mine-lag fail · the palace database could not be read (ConnectionError)", text)

    # --- pd#446 r1 #3 (Flow 386683a3): a cancel is the driver's class, and the line says what cancelled it ---

    def test_a_class_named_query_canceled_that_is_not_the_drivers_is_a_database_fail(self):
        _write(self.root / "-p" / "s.jsonl")
        Impostor = type("QueryCanceled", (Exception,), {})
        text, _ = self._run(query_exc=Impostor(TIMEOUT_MSG))
        self.assertIn("CHECK palace-mine-lag fail · the palace database could not be read (QueryCanceled)", text)
        self.assertNotIn("cancelled", text)

    def test_a_cancel_that_is_not_the_statement_timeout_is_not_said_to_be_at_5_s(self):
        a, b, c, rows = self._three()
        text, _ = self._run(rows=rows, query_exc={b: QC(USER_MSG)})
        self.assertIn("1 of 3 lookups cancelled (1 other than the statement timeout, not retried)", text)
        self.assertNotIn("cancelled at 5 s", text)

    def test_a_timeout_cancel_among_other_cancels_is_counted_apart(self):
        a, b, c, rows = self._three()
        d = _write(self.root / f"{HOME}-Projects-x" / "dddddddd-dddd.jsonl")
        e = _write(self.root / f"{HOME}-Projects-y" / "eeeeeeee-eeee.jsonl")
        rows += [(d, dt.datetime.now().isoformat(), None, 0), (e, dt.datetime.now().isoformat(), None, 0)]
        text, _ = self._run(rows=rows, query_exc={b: QC(TIMEOUT_MSG), c: QC(USER_MSG)})
        self.assertIn("2 of 5 lookups cancelled (1 at the 5 s statement timeout, 1 other than the statement timeout, not retried)", text)

    def test_a_connection_level_cancel_names_its_cause(self):
        _write(self.root / "-p" / "s.jsonl")
        text, _ = self._run(raise_exc=QC(TIMEOUT_MSG))
        self.assertIn("CHECK palace-mine-lag fail · a palace database statement ran past its statement timeout (QueryCanceled)", text)
        text, _ = self._run(raise_exc=QC(USER_MSG))
        self.assertIn("CHECK palace-mine-lag fail · the palace database lookup was cancelled (QueryCanceled)", text)

    # --- pd#446 r2 #4 (Flow d088772d): a minority of unrun lookups, and assess() with nothing judged ---

    def test_a_minority_of_unrun_lookups_with_a_fast_median_is_a_warn_that_counts_every_transcript(self):
        a, b, c, rows = self._three()
        for proj, sid in (("x", "dddddddd-dddd"), ("y", "eeeeeeee-eeee")):
            p = _write(self.root / f"{HOME}-Projects-{proj}" / f"{sid}.jsonl")
            rows.append((p, dt.datetime.now().isoformat(), None, 0))
        with mock.patch.object(ml, "RUN_BUDGET_S", 0.07):
            text, cap = self._run(rows=rows, slow=0.02)  # four lookups fit; the fifth starts past the budget
        self.assertEqual(len(cap["lookups"]), 4)
        self.assertRegex(text, r"^CHECK palace-mine-lag warn · ")
        self.assertIn("5 session transcripts written in the last 24 h:", text)
        self.assertIn(", 1 not judged (lookup cancelled or not run)", text)
        self.assertIn("; 0 of 5 lookups cancelled at 5 s (not retried), 1 not run (the 0.07 s budget);"
                      " median lookup 0.02 s", text)

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_an_unreadable_transcript_with_a_fresh_drawer_is_never_ok(self):
        ok = _write(self.root / "-p" / "ok.jsonl")
        locked = _write(self.root / "-p" / "locked.jsonl")
        os.chmod(locked, 0)
        now = dt.datetime.now().isoformat()
        try:
            text, cap = self._run(rows=[(ok, now, None, 0), (locked, now, None, 0)])
        finally:
            os.chmod(locked, 0o600)
        self.assertIn("CHECK palace-mine-lag warn", text)
        self.assertIn("incomplete: 1 project dirs or transcripts unreadable", text)
        self.assertEqual(cap["paths"], [ok])

    def test_database_failure_is_a_fail_line_never_ok(self):
        _write(self.root / "-p" / "s.jsonl")
        text, _ = self._run(raise_exc=ConnectionError("refused"))
        self.assertIn("CHECK palace-mine-lag fail · the palace database could not be read (ConnectionError)", text)
        self.assertNotIn("refused", text)

    def test_unlistable_root_is_a_fail_line_without_the_path(self):
        text, _ = self._run()  # root never created
        self.assertIn("fail · the transcript root could not be listed (FileNotFoundError)", text)

    def test_missing_dsn_is_a_fail_line(self):
        self.env_file.write_text("OTHER=1\n")
        self.root.mkdir()
        text, _ = self._run()
        self.assertIn("fail · no MEMPALACE_POSTGRES_DSN", text)

    def test_invalid_settings_are_a_fail_line(self):
        with mock.patch.dict(os.environ, {"PALACE_MINE_LAG_DAYS": "0"}):
            text, _ = self._run()
        self.assertIn("fail · invalid PALACE_MINE_LAG_* settings", text)


class LookupEach(unittest.TestCase):
    """The per-transcript lookups (Sen 2026-12-24 06:33, Flow 8846ed23): counted cancels, a run budget, no retry."""

    def setUp(self):
        fake = types.SimpleNamespace(errors=types.SimpleNamespace(QueryCanceled=QC))
        patch = mock.patch.dict(sys.modules, {"psycopg": fake})
        patch.start()
        self.addCleanup(patch.stop)

    class Conn:
        def __init__(self, cancel=(), error=None, rows=None):
            self.calls, self.sets, self.cancel, self.error, self.rows = [], [], set(cancel), error, rows or {}

        def execute(self, sql, params=None):
            if sql == ml.INDEX_SQL:
                return types.SimpleNamespace(fetchall=lambda: [(n,) for n in ml.INDEXES])
            if sql.startswith("SET "):
                self.sets.append(sql)
                return types.SimpleNamespace(fetchall=lambda: [])
            (path,) = params["paths"]
            self.calls.append(path)
            if path in self.cancel:
                raise QC("canceling statement due to statement timeout")
            if self.error and path == self.error[0]:
                raise self.error[1]
            return types.SimpleNamespace(fetchall=lambda: [self.rows.get(path, (path, None, None, 0))])

    def test_each_path_is_its_own_lookup_and_the_results_merge(self):
        rows = {"/a": ("/a", "2026-12-14T12:00:00", None, 1), "/b": ("/b", None, NOW, 2)}
        conn = self.Conn(rows=rows)
        clock = iter([0.0, 0.0, 0.0, 0.0, 0.5, 1.0, 1.0, 1.0, 1.25]).__next__
        with _tz("UTC"):
            got = ml.lookup_each(conn, ["/a", "/b"], clock=clock)
        self.assertEqual(conn.calls, ["/a", "/b"])
        self.assertEqual(set(got.newest), {"/a", "/b"})
        self.assertEqual(got.excluded, 3)
        self.assertEqual(got.seconds, [0.5, 0.25])
        self.assertEqual((got.cancelled, got.not_run), ([], []))

    def test_a_cancel_is_counted_at_the_bound_and_never_retried(self):
        conn = self.Conn(cancel={"/b"})
        got = ml.lookup_each(conn, ["/a", "/b", "/c"], clock=lambda: 0.0)
        self.assertEqual(conn.calls, ["/a", "/b", "/c"])
        self.assertEqual(got.cancelled, ["/b"])
        self.assertEqual(got.seconds[1], float(ml.QUERY_TIMEOUT_S))
        self.assertNotIn("/b", got.newest)

    def test_each_lookup_gets_the_time_left_when_that_is_under_the_bound(self):
        """pd#446 r1 #4 (Flow f352d13a): statement_timeout = min(5 s, budget left), so no lookup passes the budget."""
        t = [0.0]

        class Slow(self.Conn):
            def execute(inner, sql, params=None):
                if sql != ml.INDEX_SQL and not sql.startswith("SET "):
                    t[0] += 6.0
                return super().execute(sql, params)

        conn = Slow()
        with mock.patch.object(ml, "RUN_BUDGET_S", 8):
            got = ml.lookup_each(conn, ["/a", "/b", "/c"], clock=lambda: t[0])
        self.assertEqual(conn.calls, ["/a", "/b"])  # the third starts past the budget
        self.assertEqual(conn.sets, ["SET statement_timeout = '5000ms'", "SET statement_timeout = '2000ms'"])
        self.assertEqual(got.not_run, ["/c"])

    def test_a_cancel_that_is_not_the_statement_timeout_is_counted_apart(self):
        class User(self.Conn):
            def execute(inner, sql, params=None):
                if params and params.get("paths") == ["/b"]:
                    inner.calls.append("/b")
                    raise QC(USER_MSG)
                return super().execute(sql, params)

        got = ml.lookup_each(User(cancel={"/c"}), ["/a", "/b", "/c"], clock=lambda: 0.0)
        self.assertEqual(got.cancelled, ["/b", "/c"])
        self.assertEqual(got.timed_out, 1)

    def test_a_set_that_spends_the_budget_starts_no_lookup(self):
        """xreview r1 on #452: the time left is read again after the SET round trip; a lookup is not started on a
        budget the SET itself used up."""
        t = [0.0]

        class SlowSet(self.Conn):
            def execute(inner, sql, params=None):
                if sql.startswith("SET "):
                    t[0] += ml.RUN_BUDGET_S + 1
                return super().execute(sql, params)

        conn = SlowSet()
        got = ml.lookup_each(conn, ["/a", "/b"], clock=lambda: t[0])
        self.assertEqual(conn.calls, [])
        self.assertEqual(got.not_run, ["/a", "/b"])

    def test_a_cancel_the_run_budget_cut_short_says_so(self):
        """xreview r1 on #452: a lookup given 2 s of budget is cancelled at 2 s, and the line does not call it 5 s."""
        t = [0.0]

        class Cut(self.Conn):
            def execute(inner, sql, params=None):
                if params and "paths" in params:
                    t[0] += 6.0 if params["paths"] == ["/a"] else 0.0
                    if params["paths"] == ["/b"]:
                        inner.calls.append("/b")
                        raise QC(TIMEOUT_MSG)
                return super().execute(sql, params)

        with mock.patch.object(ml, "RUN_BUDGET_S", 8):
            got = ml.lookup_each(Cut(), ["/a", "/b"], clock=lambda: t[0])
        self.assertEqual((got.cancelled, got.timed_out, list(got.cut)), (["/b"], 1, [2.0]))
        self.assertEqual(ml._lookups_counted(got, 2),
                         "1 of 2 lookups cancelled (1 cut by the run budget to as little as 2 s, not retried)")
        self.assertNotIn("5 s", ml._lookups_counted(got, 2))

    def test_the_counts_name_full_cut_and_other_cancels_apart(self):
        """xreview r2 on #452: three kinds of cancel, each counted once and under its own name."""
        got = ml.Lookups({}, 0, [], ["/a", "/b", "/c", "/d"], [], 3, (2.0,))
        self.assertEqual(ml._lookups_counted(got, 6),
                         "4 of 6 lookups cancelled (2 at the 5 s statement timeout, 1 cut by the run budget to as little"
                         " as 2 s, 1 other than the statement timeout, not retried)")

    def test_the_servers_message_decides_not_the_exceptions_text(self):
        """When the diagnostic and the exception's own text disagree, the diagnostic (what the server said) wins."""
        exc = QC(TIMEOUT_MSG)
        exc.diag = types.SimpleNamespace(message_primary=USER_MSG)
        self.assertFalse(ml.cancel_is_timeout(exc))
        other = QC(USER_MSG)
        other.diag = types.SimpleNamespace(message_primary=TIMEOUT_MSG)
        self.assertTrue(ml.cancel_is_timeout(other))  # the diagnostic says timeout; the exception's own text does not

    def test_another_error_raises(self):
        conn = self.Conn(error=("/b", ConnectionError("gone")))
        with self.assertRaises(ConnectionError):
            ml.lookup_each(conn, ["/a", "/b", "/c"], clock=lambda: 0.0)

    def test_the_budget_leaves_the_rest_unrun(self):
        t = [0.0]

        def clock():
            return t[0]

        class Slow(self.Conn):
            def execute(inner, sql, params=None):
                if sql != ml.INDEX_SQL and not sql.startswith("SET "):
                    t[0] += ml.RUN_BUDGET_S / 2  # each lookup takes half the budget
                return super().execute(sql, params)

        conn = Slow()
        got = ml.lookup_each(conn, ["/a", "/b", "/c", "/d"], clock=clock)
        self.assertEqual(conn.calls, ["/a", "/b"])
        self.assertEqual(got.not_run, ["/c", "/d"])

    def test_the_catalog_check_comes_first(self):
        class NoIndex:
            calls = []

            def execute(self, sql, params=None):
                self.calls.append(sql)
                return types.SimpleNamespace(fetchall=lambda: [])

        with self.assertRaises(ml.IndexesMissing):
            ml.lookup_each(NoIndex(), ["/a"])
        self.assertEqual(NoIndex.calls, [ml.INDEX_SQL])

    def test_the_bound_and_budget(self):
        self.assertEqual(ml.QUERY_TIMEOUT_S, 5)
        self.assertLessEqual(ml.RUN_BUDGET_S, 120)  # well inside the unit's TimeoutStartSec=5min


class MemoryHolds(unittest.TestCase):
    """palace-daemon's drain requeues mines under its memory floor (2026-12-20); the line names them."""

    LINE = "drain-mine: pausing, 3.3 GB available is under the 4 GB mining memory floor; entries requeued"

    def test_counts_only_the_memory_floor_pause_lines(self):
        journal = [
            self.LINE,
            "drain-mine: pausing, 5.0 GB free on / is under the 8 GB mining floor; entries requeued",
            "drain-mine: pausing, bench-active.lock present (refcount active=1); entries requeued",
            "drain-mine: pausing, 1.2 GB available is under the 4 GB mining memory floor; entry requeued",
        ]
        self.assertEqual(ml.memory_holds(journal), 2)
        self.assertEqual(ml.memory_holds([]), 0)
        self.assertIsNone(ml.memory_holds(None))

    def test_holds_turn_ok_into_warn_and_keep_warn_and_fail(self):
        self.assertEqual(ml.with_memory_holds("ok", "x", 0, 24), ("ok", "x"))
        state, fact = ml.with_memory_holds("ok", "x", 3, 24)
        self.assertEqual(state, "warn")
        self.assertIn("mines held for memory 3 time(s) in the last 24 h (queued, not dropped)", fact)
        self.assertEqual(ml.with_memory_holds("fail", "x", 3, 24)[0], "fail")
        self.assertEqual(ml.with_memory_holds("warn", "x", 3, 24)[0], "warn")

    def test_an_unread_journal_is_said_and_changes_no_state(self):
        state, fact = ml.with_memory_holds("ok", "x", None, 24)
        self.assertEqual(state, "ok")
        self.assertIn("memory holds not read", fact)

    def test_the_marker_matches_the_daemon_pause_text(self):
        # the daemon's floor message, through its own pause log format
        sys.path.insert(0, str(CHECKS.parent.parent))
        import main

        with mock.patch.dict(os.environ, {"PALACE_MINE_MIN_AVAIL_GB": "4"}), \
                mock.patch.object(main, "_mem_available_bytes", return_value=3 * 1024**3):
            why = main._mine_memory_floor_problem()
        self.assertEqual(ml.memory_holds(["drain-mine: pausing, %s; entries requeued" % why]), 1)


if __name__ == "__main__":
    unittest.main()
