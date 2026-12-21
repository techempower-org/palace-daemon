"""CHECK palace-roadmap-sync (scripts/checks/roadmap_sync.py), judged on fictional drawers and commits."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
CHECKS = _ROOT / "scripts" / "checks"
SYS = _ROOT / "scripts" / "systemd"
sys.path.insert(0, str(CHECKS))
_spec = importlib.util.spec_from_file_location("check_roadmap_sync", CHECKS / "roadmap_sync.py")
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

SHAPE = r"^CHECK palace-roadmap-sync (ok|warn|fail) · .+ · .+$"
UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
SHA = "0123456789abcdef0123456789abcdef01234567"
S = {"repo": "example-org/example-repo", "branch": "main", "wing": "palace_daemon", "room": "planning", "lag_days": 7.0}


def commit(sha=SHA, date="2026-12-20T17:00:00Z") -> bytes:
    return json.dumps({"sha": sha, "commit": {"committer": {"date": date}, "message": "m"}}).encode()


class Settings(unittest.TestCase):
    def test_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            s = rs.settings()
        self.assertEqual((s["wing"], s["room"], s["branch"], s["lag_days"]), ("palace_daemon", "planning", "main", 7.0))

    def test_refused(self):
        for env in ({"PALACE_ROADMAP_REPO": "no-slash"}, {"PALACE_ROADMAP_REPO": "a/b/c"},
                    {"PALACE_ROADMAP_REPO": "a/b?x=1"}, {"PALACE_ROADMAP_BRANCH": "a..b"},
                    {"PALACE_ROADMAP_BRANCH": "a b"}, {"PALACE_ROADMAP_WING": "x y"}, {"PALACE_ROADMAP_ROOM": ""},
                    {"PALACE_ROADMAP_LAG_DAYS": "0"}, {"PALACE_ROADMAP_LAG_DAYS": "nan"},
                    {"PALACE_ROADMAP_LAG_DAYS": "inf"}, {"PALACE_ROADMAP_LAG_DAYS": "-1"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    rs.settings()


class Head(unittest.TestCase):
    def test_a_commit(self):
        sha, t = rs.parse_head(commit())
        self.assertEqual((sha, t), (SHA, dt.datetime(2026, 12, 20, 17, 0, tzinfo=UTC)))

    def test_no_usable_answer(self):
        for body, why in ((b"<html>", "not JSON"), (b"[]", "not a commit object"),
                          (commit(sha="abc"), "no commit sha"), (commit(sha=SHA.upper()), "no commit sha"),
                          (commit(date="2026-12-20T17:00:00"), "no committer date"),  # naive: not GitHub's shape
                          (commit(date="yesterday"), "no committer date"),
                          (json.dumps({"sha": SHA, "commit": "x"}).encode(), "no committer date")):
            with self.subTest(why=why):
                with self.assertRaises(rs.NoAnswer) as cm:
                    rs.parse_head(body)
                self.assertEqual(cm.exception.args[0], why)

    def _resp(self, body: bytes, status=200):
        r = mock.MagicMock()
        r.status = status
        r.read.side_effect = lambda n=-1: body[:n] if n >= 0 else body
        r.__enter__.return_value = r
        return r

    def test_fetch_reads_one_commit_without_a_token(self):
        with mock.patch.object(rs._OPENER, "open", return_value=self._resp(commit())) as uo:
            self.assertEqual(rs.fetch_head("example-org/example-repo", "main")[0], SHA)
        req = uo.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.github.com/repos/example-org/example-repo/commits/main")
        self.assertNotIn("Authorization", {k.title() for k in req.headers})
        self.assertEqual(uo.call_args.kwargs["timeout"], rs.HTTP_TIMEOUT_S)

    def test_fetch_quotes_a_branch_with_a_slash(self):
        with mock.patch.object(rs._OPENER, "open", return_value=self._resp(commit())) as uo:
            rs.fetch_head("example-org/example-repo", "release/1")
        self.assertTrue(uo.call_args.args[0].full_url.endswith("/commits/release%2F1"))

    def test_fetch_failures_name_a_class_only(self):
        big = b" " * (rs.MAX_BODY + 1)
        cases = (
            (dict(return_value=self._resp(big)), "answer over 1 MiB"),
            (dict(return_value=self._resp(commit(), status=204)), "HTTP 204"),
            (dict(side_effect=urllib.error.HTTPError("u", 403, "secret-ish text", {}, io.BytesIO(b"body"))), "HTTP 403"),
            (dict(side_effect=urllib.error.URLError("name resolution: host")), "URLError"),
            (dict(side_effect=TimeoutError()), "TimeoutError"),
        )
        for kw, why in cases:
            with self.subTest(why=why), mock.patch.object(rs._OPENER, "open", **kw):
                with self.assertRaises(rs.NoAnswer) as cm:
                    rs.fetch_head("example-org/example-repo", "main")
                self.assertEqual(cm.exception.args[0], why)


class FakeConn:
    def __init__(self, row=None, exc=None, rows=None):
        # row: the old aggregate shape (total, naive, aware, other), turned into stamp rows; rows: stamp rows as given
        if rows is None and row is not None:
            total, naive, aware, other = row
            rows = [(naive,)] if naive else []
            if aware:
                rows.append((aware.isoformat() if isinstance(aware, dt.datetime) else aware,))
            rows += [("odd",)] * (other or 0)
            rows += [(naive,)] * max(0, (total or 0) - len(rows))
        self.rows, self.exc, self.sql, self.read_only = rows or [], exc, [], False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        if self.exc and sql.startswith("SELECT"):
            raise self.exc
        return types.SimpleNamespace(fetchall=lambda: list(self.rows))


class Planning(unittest.TestCase):
    def test_the_values_are_parameters_on_the_indexed_columns(self):
        conn = FakeConn((3, "2026-12-01T10:00:00", None, 0))
        rs.newest_planning(conn, "palace_daemon", "planning")
        sql, params = conn.sql[0]
        self.assertIn("WHERE wing = %(wing)s AND room = %(room)s", sql)
        self.assertEqual(params, {"wing": "palace_daemon", "room": "planning"})
        self.assertNotIn("palace_daemon", sql)

    def test_newest_of_both_shapes(self):
        aware = dt.datetime(2026, 12, 10, tzinfo=UTC)
        for naive, want in (("2026-12-01T10:00:00", aware), ("2026-12-15T10:00:00", None)):
            with self.subTest(naive=naive):
                total, newest, other = rs.newest_planning(FakeConn((5, naive, aware, 1)), "w", "r")
                self.assertEqual((total, other), (5, 1))
                self.assertEqual(newest, want or rs.instant(naive))

    def test_nothing_readable(self):
        self.assertEqual(rs.newest_planning(FakeConn((2, None, None, 2)), "w", "r"), (2, None, 2))
        self.assertEqual(rs.newest_planning(FakeConn((0, None, None, 0)), "w", "r"), (0, None, 0))


class Assess(unittest.TestCase):
    head = dt.datetime(2026, 12, 20, 17, 0, tzinfo=UTC)

    def a(self, newest, other=0, total=10, lag=7.0):
        return rs.assess({**S, "lag_days": lag}, total, newest, other, SHA, self.head, NOW)

    def test_behind_by_more_than_the_limit_warns(self):
        state, fact = self.a(self.head - dt.timedelta(days=7, seconds=1))
        self.assertEqual(state, "warn")
        self.assertIn("7.0 d behind main (limit 7 d)", fact)
        self.assertIn("example-org/example-repo main head 01234567 of 2026-12-20", fact)

    def test_at_the_limit_or_newer_is_ok(self):
        for newest in (self.head - dt.timedelta(days=7), self.head, NOW):
            with self.subTest(newest=newest):
                self.assertEqual(self.a(newest)[0], "ok")

    def test_the_production_shape_on_12_20(self):
        state, fact = self.a(dt.datetime(2026, 5, 29, 7, 23, tzinfo=UTC), total=147)
        self.assertEqual(state, "warn")
        self.assertIn("newest drawer in wing palace_daemon room planning 2026-05-29, 147 drawers", fact)
        self.assertIn("205.4 d behind main", fact)

    def test_blind_and_skew_warn(self):
        state, fact = self.a(None, other=2, total=2)
        self.assertEqual(state, "warn")
        self.assertIn("blind", fact)
        self.assertIn("2 with an unreadable filed_at not counted", fact)
        state, fact = self.a(NOW + dt.timedelta(minutes=rs.FUTURE_SKEW_MIN + 1))
        self.assertEqual(state, "warn")
        self.assertIn("clock skew", fact)
        self.assertEqual(self.a(NOW + dt.timedelta(minutes=rs.FUTURE_SKEW_MIN - 1))[0], "ok")

    def test_odd_stamps_are_said(self):
        self.assertIn("3 with an unreadable filed_at", self.a(self.head, other=3)[1])


class Body(unittest.TestCase):
    def run_body(self, conn=None, head=None, head_exc=None, dsn="postgresql://fake", env=None):
        with tempfile.TemporaryDirectory() as tmp:
            envfile = Path(tmp) / "env"
            envfile.write_text(f"MEMPALACE_POSTGRES_DSN={dsn}\n" if dsn else "OTHER=1\n")
            fake = types.ModuleType("psycopg")
            fake.connect = lambda *a, **k: conn
            patches = [mock.patch.object(rs, "ENV_FILE", envfile),
                       mock.patch.dict(sys.modules, {"psycopg": fake}),
                       mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": tmp, **(env or {})}, clear=True),
                       mock.patch.object(rs, "fetch_head", side_effect=head_exc,
                                         return_value=head or (SHA, dt.datetime(2026, 12, 20, 17, 0, tzinfo=UTC)))]
            for p in patches:
                p.start()
            try:
                with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                    self.assertEqual(rs.run(rs.NAME, rs.body), 0)
                saved = (Path(tmp) / "palace-roadmap-sync.line").read_text().strip()
            finally:
                for p in reversed(patches):
                    p.stop()
        self.assertEqual(out.getvalue().strip(), saved)
        self.assertRegex(saved, SHAPE)
        return saved

    def test_warn_line_and_a_read_only_session(self):
        conn = FakeConn((147, "2026-05-29T07:23:20.762109", None, 0))
        saved = self.run_body(conn)
        self.assertTrue(saved.startswith("CHECK palace-roadmap-sync warn · newest drawer in wing palace_daemon room planning"))
        self.assertEqual([s for s, _p in conn.sql[:2]],
                         ["SET default_transaction_read_only = on", f"SET statement_timeout = '{rs.QUERY_TIMEOUT_S}s'"])

    def test_ok_line(self):
        saved = self.run_body(FakeConn((5, "2026-12-19T10:00:00", None, 0)))
        self.assertRegex(saved, r"^CHECK palace-roadmap-sync ok · .*within 7 d of main · owner palace lane$")

    def test_fail_lines(self):
        class QueryCanceled(Exception):
            pass

        cases = (
            (dict(dsn=""), "no MEMPALACE_POSTGRES_DSN"),
            (dict(conn=FakeConn(exc=RuntimeError("password=hunter2 in text"))), "could not be read (RuntimeError)"),
            (dict(conn=FakeConn(exc=QueryCanceled())), f"ran past {rs.QUERY_TIMEOUT_S} s (QueryCanceled)"),
            (dict(conn=FakeConn((1, "2026-12-19T10:00:00", None, 0)), head_exc=rs.NoAnswer("HTTP 403")),
             "GitHub gave no usable head for techempower-org/palace-daemon main (HTTP 403)"),
            (dict(env={"PALACE_ROADMAP_LAG_DAYS": "nan"}), "invalid PALACE_ROADMAP_* settings"),
        )
        for kw, want in cases:
            with self.subTest(want=want):
                saved = self.run_body(**kw)
                self.assertTrue(saved.startswith("CHECK palace-roadmap-sync fail · "), saved)
                self.assertIn(want, saved)
                self.assertNotIn("hunter2", saved)

    def test_a_raising_body_is_a_fail_line(self):
        saved = self.run_body(FakeConn((1, "2026-12-19T10:00:00", None, 0)), head_exc=KeyError("x"))
        self.assertIn("the check itself raised KeyError", saved)


def props(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z]+)=(.*)$", row)
        if m:
            out.setdefault(m.group(1), []).append(m.group(2))
    return out


class Units(unittest.TestCase):
    def test_every_property_is_present_exactly(self):
        sys.path.insert(0, str(_ROOT / "tests"))
        from test_check_system_units import COMMON, PY

        want = {**COMMON, "Requires": None, "ReadOnlyPaths": None, "ExecStart": [PY + "roadmap_sync.py"],
                "Nice": ["15"], "TimeoutStartSec": ["2min"], "ReadWritePaths": ["@HOME@/.local/state/checks"]}
        p = props(SYS / "palace-check-roadmap-sync.service.in")
        for key, value in want.items():
            with self.subTest(key=key):
                self.assertEqual(p.get(key), value)

    def test_the_timer(self):
        p = props(SYS / "palace-check-roadmap-sync.timer")
        self.assertEqual((p["OnCalendar"], p["RandomizedDelaySec"], p["Persistent"], p["WantedBy"]),
                         (["*-*-* 07:25"], ["5min"], ["true"], ["timers.target"]))

    def test_no_user_unit_copy(self):
        self.assertFalse((SYS / "palace-check-roadmap-sync.service").exists())

    def test_documented(self):
        doc = (_ROOT / "docs" / "CHECKS.md").read_text(encoding="utf-8")
        self.assertIn("| palace-roadmap-sync |", doc)
        self.assertIn("CHECK palace-roadmap-sync", (_ROOT / "CLAUDE.md").read_text(encoding="utf-8"))



class Round1(unittest.TestCase):
    """xreview #426 round 1 blockers 1-3 and notes 4-5."""

    def test_the_session_is_read_only_before_the_lookup(self):
        # psycopg's read_only applies to the transactions it starts; under autocommit a SELECT starts none
        conn = FakeConn((1, "2026-12-19T10:00:00", None, 0))
        Body().run_body(conn)
        sqls = [s for s, _p in conn.sql]
        ro = [i for i, s in enumerate(sqls) if s == "SET default_transaction_read_only = on"]
        look = [i for i, s in enumerate(sqls) if s.startswith("SELECT")]
        self.assertTrue(ro and look and ro[0] < look[0], sqls)

    def test_a_calendar_invalid_stamp_is_counted_not_fatal(self):
        rows = [("2026-02-30T10:00:00",), ("2026-02-30T10:00:00+00:00",), ("2026-12-19T10:00:00",),
                ("2026-12-01T09:00:00Z",), (None,), ("yesterday",)]
        conn = FakeConn(rows=rows)
        total, newest, other = rs.newest_planning(conn, "w", "r")
        self.assertEqual((total, other), (6, 4))
        self.assertEqual(newest, rs.instant("2026-12-19T10:00:00"))
        self.assertNotIn("::timestamptz", conn.sql[0][0], "no cast in SQL: one bad stamp must not fail the lookup")

    def test_the_whole_fetch_has_a_deadline(self):
        import threading

        gate = threading.Event()

        def slow(*a, **k):
            gate.wait(5)
            return SHA, dt.datetime(2026, 12, 20, tzinfo=UTC)

        import time

        with mock.patch.object(rs, "HTTP_DEADLINE_S", 0.2), mock.patch.object(rs, "_fetch_head", side_effect=slow):
            t0 = time.monotonic()
            with self.assertRaises(rs.NoAnswer) as cm:
                rs.fetch_head("example-org/example-repo", "main")
            waited = time.monotonic() - t0
        gate.set()
        self.assertLess(waited, 0.35, "the deadline is the advertised one, not a multiple of it")
        self.assertEqual(cm.exception.args[0], "no answer in 0.2 s")

    def test_a_redirect_is_not_followed(self):
        handler = rs._NoRedirect()
        req = rs.urllib.request.Request("https://api.github.com/repos/a/b/commits/main")
        self.assertIsNone(handler.redirect_request(req, None, 301, "Moved", {}, "https://example.invalid/x"))

    def test_settings_refuse_a_trailing_newline(self):
        for env in ({"PALACE_ROADMAP_BRANCH": "main\n"}, {"PALACE_ROADMAP_REPO": "a/b\n"}, {"PALACE_ROADMAP_WING": "w\n"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    rs.settings()
        with self.assertRaises(rs.NoAnswer):
            rs.parse_head(commit(sha=SHA + "\n"))

    def test_a_future_head_warns(self):
        state, fact = rs.assess(S, 3, NOW, 0, SHA, NOW + dt.timedelta(minutes=rs.FUTURE_SKEW_MIN + 1), NOW)
        self.assertEqual(state, "warn")
        self.assertIn("head is in the future", fact)


class Round2(unittest.TestCase):
    """CodeRabbit on #426 at 9f4f73da."""

    def test_the_opener_carries_the_no_redirect_handler(self):
        self.assertTrue(any(isinstance(h, rs._NoRedirect) for h in rs._OPENER.handlers))
        self.assertFalse(any(type(h) is rs.urllib.request.HTTPRedirectHandler for h in rs._OPENER.handlers))

    def test_a_stamp_with_no_local_time_is_unreadable_not_fatal(self):
        for v in ("0001-01-01T00:00:00", "9999-12-31T23:59:59"):
            with self.subTest(v=v):
                self.assertIsNone(rs.stamp(v))
        conn = FakeConn(rows=[("0001-01-01T00:00:00",), ("2026-12-19T10:00:00",)])
        self.assertEqual(rs.newest_planning(conn, "w", "r")[2], 1)

    def test_the_line_names_the_branch_it_measured(self):
        s = {**S, "branch": "release/1"}
        head = dt.datetime(2026, 12, 20, 17, 0, tzinfo=UTC)
        for newest in (head - dt.timedelta(days=30), head):
            with self.subTest(newest=newest):
                fact = rs.assess(s, 3, newest, 0, SHA, head, NOW)[1]
                self.assertNotIn("main", fact.replace("release/1", ""))
                self.assertIn("release/1", fact.split(":")[-1])


if __name__ == "__main__":
    unittest.main()
