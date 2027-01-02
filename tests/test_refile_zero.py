"""CHECK palace-refile-zero: a nightly dry run of the refile that must read zero (Flow 0346b107).

Fakes only: a connection answering the three queries the refile makes, and a fake redactor (a fixed needle).
There is no database here, and nothing below can reach one.
"""

from __future__ import annotations

import collections
import datetime as dt
import importlib.util
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

# palace_secrets imports this lazily, and it reads time.monotonic() at import: imported here, that never happens
# under a test's fake clock, whatever ran before this file.
import secret_drawers  # noqa: E402,F401


def _load(name):
    spec = importlib.util.spec_from_file_location(f"check_{name}", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


psec = _load("palace_secrets")
rz = _load("refile_zero")
rz.psec = psec  # one module object, so the patches below reach the check

NEEDLE = "SECRETVALUE12"
PIN = "FAKEPIN4821"  # a value only the code pass takes
NOW = dt.datetime(2026, 12, 26, 9, 0, tzinfo=dt.timezone.utc)
SHAPE = r"^CHECK palace-refile-zero (ok|warn|fail) · .+ · .+$"


def fake_redact(text):
    return text.replace(NEEDLE, "[redacted fake]").replace(PIN, "[redacted code]")


def setUpModule():
    # the refile judges metadata with the write path's redactor: never this host's (its config, a locked vault)
    patch = mock.patch.object(psec, "meta_redactor", lambda: list)  # metadata as it is: the text carries the needle
    patch.start()
    unittest.addModuleCleanup(patch.stop)
    # The window starts on another date here than in UTC (SINCE), so a test on a UTC host tells the two apart.
    zone = mock.patch.dict(os.environ, {"TZ": "America/Los_Angeles"})
    zone.start()
    time.tzset()
    unittest.addModuleCleanup(time.tzset)  # runs after the next one, last in first out: back in the host's zone
    unittest.addModuleCleanup(zone.stop)


def fake_redact_and_key(text):
    """``fake_redact`` that also takes out the positive control's fake key, so ``body()`` gets past the control."""
    return re.sub(r"AKIA[A-Z0-9]{16}", "[redacted fake key]", fake_redact(text))


def row(did, wing="w", doc="plain", filed="2026-12-26T08:00:00+00:00", **meta):
    return (did, wing, doc, {"filed_at": filed, **meta}, "a", "b", "c")


class Conn:
    """Answers the window query, the slice query (id > last, slice k of n, ordered, limited) and the split-chunk
    query, over one table's ``rows``. Records every statement; a write would be a test failure."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.sql = []
        self.slice_params = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        assert not sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")), sql
        res = mock.MagicMock()
        if "mod(get_byte" in sql:
            last, n, k, limit = params
            self.slice_params.append((n, k))
            res.fetchall.return_value = sorted(
                (r for r in self.rows if r[0] > last and psec.slice_of(r[0], n) == k), key=lambda r: r[0]
            )[:limit]
        elif "parent_drawer_id' = ANY" in sql:
            wanted = set(params[0])
            res.fetchall.return_value = [
                r for r in self.rows if (r[3].get("parent_drawer_id") or r[3].get("parent_entry_id")) in wanted
            ]
        else:
            res.fetchall.return_value = list(self.rows)
        return res


def patched():
    return [
        mock.patch.object(psec, "full_redactor", lambda: fake_redact),
        mock.patch.object(psec, "TABLES", ("mempalace_drawers",)),
        mock.patch.object(psec, "strong_passes", lambda: (None, None)),
    ]


class Measured(unittest.TestCase):
    def setUp(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)

    def run_check(self, rows, **kw):
        conn = Conn(rows)
        m = rz.measure(conn, NOW, **kw)
        return m, rz.render(m), conn

    def test_a_clean_window_and_slice_read_ok(self):
        m, text, _c = self.run_check([row(f"d{i}") for i in range(40)])
        self.assertRegex(text, SHAPE)
        self.assertTrue(text.startswith("CHECK palace-refile-zero ok"), text)
        self.assertEqual((m["a"]["found"], m["b"]["found"]), (0, 0))
        self.assertTrue(m["b"]["complete"])

    def test_a_drawer_in_the_window_that_a_current_rule_takes_is_a_fail(self):
        m, text, _c = self.run_check([row("d1", wing="money", doc=f"has {NEEDLE}"), row("d2")])
        self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)
        self.assertEqual(m["a"]["found"], 1)
        self.assertIn("money×1", text)
        self.assertIn("--refile", text)
        self.assertIn("--wing=money", text)

    def test_an_old_drawer_in_todays_slice_is_a_warn_and_names_the_command(self):
        today = rz.today_slice(NOW, 7)
        ids = [f"old{i}" for i in range(400) if psec.slice_of(f"old{i}", 7) == today][:3]
        old = [row(i, wing="diary", doc=f"x {NEEDLE}", filed="2026-12-01T08:00:00+00:00") for i in ids]
        m, text, _c = self.run_check(old + [row("fresh")])
        self.assertTrue(text.startswith("CHECK palace-refile-zero warn"), text)
        self.assertEqual((m["a"]["found"], m["b"]["found"]), (0, 3))
        self.assertIn("diary×3", text)
        self.assertIn("--refile --as-check --slice", text)

    def test_the_window_beats_the_slice_when_both_find(self):
        today = rz.today_slice(NOW, 7)
        did = next(f"o{i}" for i in range(400) if psec.slice_of(f"o{i}", 7) == today)
        _m, text, _c = self.run_check([row("d1", doc=NEEDLE), row(did, doc=NEEDLE, filed="2026-11-01T00:00:00+00:00")])
        self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)

    def test_a_split_with_no_split_total_is_refused_and_not_a_failure(self):
        rows = [row("p_c0", doc=f"a {NEEDLE}", parent_drawer_id="p", chunk_index=0)]
        m, text, _c = self.run_check(rows)
        self.assertTrue(text.startswith("CHECK palace-refile-zero ok"), text)
        self.assertRegex(text, r"no.split_total 1")
        self.assertEqual(m["a"]["found"], 0)

    def test_the_check_never_calls_redact_rows_and_its_source_sets_read_only(self):
        with mock.patch.object(psec, "redact_rows", side_effect=AssertionError("a write")):
            _m, _t, conn = self.run_check([row("d1", doc=NEEDLE)])
        self.assertTrue(conn.sql)
        self.assertIn("SET default_transaction_read_only = on", (CHECKS / "refile_zero.py").read_text())

    def test_no_value_reaches_the_line(self):
        planted = "AKIAFAKEPLANTED999"

        def redact(text):
            return text.replace(planted, "[redacted fake]")

        rows = [row("drawer_id_7731", wing="money", doc=f"k {planted}", **{"aaak_source": f"also {planted}"})]
        with mock.patch.object(psec, "full_redactor", lambda: redact):
            _m, text, _c = self.run_check(rows)
        self.assertNotIn(planted, text)
        self.assertNotIn("drawer_id_7731", text)
        self.assertNotIn("also", text)
        self.assertRegex(text, SHAPE)


    def test_a_probe_wing_row_in_the_slice_is_left_out(self):
        today = rz.today_slice(NOW, 7)
        did = next(f"p{i}" for i in range(400) if psec.slice_of(f"p{i}", 7) == today)
        m, text, _c = self.run_check([row(did, wing=psec.PROBE_WING, doc=NEEDLE, filed="2026-11-01T00:00:00+00:00"),
                                      row("in-window")])  # a window that reads something: not blind
        self.assertEqual((m["b"]["found"], m["a"]["found"]), (0, 0))
        self.assertTrue(text.startswith("CHECK palace-refile-zero ok"), text)

    def test_a_split_drawer_is_judged_whole_when_only_one_chunk_is_in_the_slice(self):
        today = rz.today_slice(NOW, 7)
        ids = [f"c{i}" for i in range(600)]
        mine = next(i for i in ids if psec.slice_of(i, 7) == today)
        other = next(i for i in ids if psec.slice_of(i, 7) != today)
        meta = {"parent_drawer_id": "par", "split_total": 2, "filed_at": "2026-11-01T00:00:00+00:00"}
        rows = [
            (other, "w", f"head {NEEDLE}", {**meta, "chunk_index": 0}, "a", "b", "c"),
            (mine, "w", "tail", {**meta, "chunk_index": 1}, "a", "b", "c"),
        ]
        m, _text, _c = self.run_check(rows)
        self.assertEqual(m["b"]["found"], 1)
        self.assertEqual(sum(m["b"]["refused"].values()), 0)


class Slices(unittest.TestCase):
    def test_a_drawers_slice_is_stable_and_seven_nights_cover_every_id(self):
        ids = [f"drawer_{i}_{'x' * (i % 7)}" for i in range(3000)]
        first = {i: psec.slice_of(i, 7) for i in ids}
        self.assertEqual(first, {i: psec.slice_of(i, 7) for i in ids})
        nights = [dt.datetime(2026, 12, 26, 9, tzinfo=dt.timezone.utc) + dt.timedelta(days=d) for d in range(7)]
        covered = set()
        for night in nights:
            k = rz.today_slice(night, 7)
            covered |= {i for i in ids if first[i] == k}
        self.assertEqual(covered, set(ids))
        self.assertEqual(sorted(rz.today_slice(n, 7) for n in nights), list(range(7)))

    def test_the_python_slice_is_the_first_byte_of_md5_mod_n(self):
        # md5("abc") = 900150983cd24fb0d6963f7d28e17f72: first byte 0x90 = 144; 144 % 7 = 4, and the SQL's
        # get_byte(decode(md5(id), 'hex'), 0) is the same byte
        self.assertEqual(psec.slice_of("abc", 7), 4)
        self.assertEqual(psec.slice_of("abc", 256), 144)

    def test_the_slice_query_filters_on_the_byte_and_passes_its_slice(self):
        conn = Conn([row("x1")])
        with mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "TABLES", ("mempalace_drawers",)
        ):
            psec.refile_slice(conn, 3, 7, collections.Counter(), {})
        q = next(s for s in conn.sql if "mod(get_byte" in s)
        self.assertIn("mod(get_byte(decode(md5(id), 'hex'), 0), %s) = %s", q)
        self.assertEqual(conn.slice_params[0], (7, 3))

    def test_the_sql_and_the_python_agree_on_a_slice(self):
        ids = [f"id{i}" for i in range(200)]
        conn = Conn([row(i) for i in ids])
        with mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "TABLES", ("mempalace_drawers",)
        ):
            progress = {}
            psec.refile_slice(conn, 3, 7, collections.Counter(), progress)
        self.assertEqual(progress["rows"], sum(1 for i in ids if psec.slice_of(i, 7) == 3))
        self.assertTrue(progress["complete"])


class Budget(unittest.TestCase):
    def setUp(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)

    def test_the_budget_stops_at_a_page_boundary_and_says_how_far(self):
        today = rz.today_slice(NOW, 7)
        ids = [f"b{i}" for i in range(3000) if psec.slice_of(f"b{i}", 7) == today][:50]
        conn = Conn([row(i, filed="2026-12-01T00:00:00+00:00") for i in ids])
        clock = iter([0.0, 0.0, 100.0, 100.0, 100.0])  # the deadline is 0 + 60 s: the second page is past it
        with mock.patch.object(rz.time, "monotonic", lambda: 0.0), mock.patch.object(
            psec.time, "monotonic", lambda: next(clock, 100.0)
        ):
            m = rz.measure(conn, NOW, budget=60, page=20)
        self.assertTrue(m["b"]["stopped"])
        self.assertFalse(m["b"]["complete"])
        self.assertEqual(m["b"]["read"], 20)
        text = rz.render(m)
        self.assertTrue(text.startswith("CHECK palace-refile-zero warn"), text)
        self.assertIn("stopped at the budget", text)
        self.assertIn("read 20", text)

    def test_settings_are_clamped_and_overridable(self):
        with mock.patch.dict("os.environ", {"PALACE_REFILE_BUDGET_S": "5", "PALACE_REFILE_SLICES": "9999",
                                             "PALACE_REFILE_WINDOW_H": "x"}):
            self.assertEqual(rz.budget_s(), 60)
            self.assertEqual(rz.slices(), 64)
            self.assertEqual(rz.window_hours(), 26)
        with mock.patch.dict("os.environ", {"PALACE_REFILE_BUDGET_S": "900"}):
            self.assertEqual(rz.budget_s(), 900)



# ---- #463 Oracle r1 (comment 8101086528), round 2 ----
import os
import tempfile


def noop_redact(text):
    return text


class PositiveControl(unittest.TestCase):
    """M1: a zero from a redactor nobody has proven can see is not evidence."""

    def test_a_redactor_that_changes_a_fake_secret_passes_the_control(self):
        import mempalace.redact as real

        self.assertTrue(rz.positive_control(real.redact))

    def test_a_no_op_redactor_fails_the_control(self):
        self.assertFalse(rz.positive_control(noop_redact))

    def test_a_redactor_that_rewrites_only_the_label_fails_the_control(self):
        # The text changes but the key is still in it: that redactor is blind to the secret.
        self.assertFalse(rz.positive_control(lambda text: text.replace("aws_access_key_id", "[redacted label]")))

    def test_a_redactor_that_only_changes_case_fails_the_control(self):
        # The key is still readable in lower case: changing its case does not take it out.
        self.assertFalse(rz.positive_control(str.lower))

    def test_the_fake_secret_is_built_at_run_time_and_differs_each_run(self):
        a, b = rz.fake_secret(), rz.fake_secret()
        self.assertNotEqual(a, b)
        self.assertNotIn(a, (CHECKS / "refile_zero.py").read_text())

    def test_an_empty_window_warns_blind(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)
        m = rz.measure(Conn([]), NOW)
        text = rz.render(m)
        self.assertTrue(text.startswith("CHECK palace-refile-zero warn"), text)
        self.assertIn("blind (window read 0 rows)", text)


class Body(unittest.TestCase):
    """M2: body() itself, with a recording emit and a fake psycopg where a real connection is not the point."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env_file = Path(self.tmp.name) / "env"
        self.lines = []
        env = mock.patch.dict(os.environ, {"PALACE_CHECKS_DSN_FILE": str(self.env_file),
                                           "PALACE_CHECKS_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        # Never this host's redactor: with a locked vault it raises, and body() stops before the connection.
        redactor = mock.patch.object(psec, "full_redactor", lambda: fake_redact_and_key)
        redactor.start()
        self.addCleanup(redactor.stop)
        em = mock.patch.object(rz, "emit", lambda _n, t: self.lines.append(t))
        em.start()
        self.addCleanup(em.stop)

    def dsn(self, text):
        self.env_file.write_text(f"MEMPALACE_POSTGRES_DSN={text}\n")

    def test_an_unreachable_database_fails_without_the_host_or_the_password(self):
        self.dsn("postgresql://fakeuser:FAKEPASSWORD77@127.0.0.1:1/fakedb")
        rz.body()
        (text,) = self.lines
        self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)
        self.assertIn("OperationalError", text)
        for leak in ("FAKEPASSWORD77", "127.0.0.1", "fakeuser", "fakedb"):
            self.assertNotIn(leak, text)

    def test_no_dsn_is_a_fail(self):
        self.env_file.write_text("OTHER=1\n")
        rz.body()
        self.assertTrue(self.lines[0].startswith("CHECK palace-refile-zero fail"), self.lines)
        self.assertIn("no DSN", self.lines[0])

    def test_an_exception_prints_its_class_name_only(self):
        self.dsn("postgresql://x")
        fake = mock.MagicMock()
        fake.connect.side_effect = RuntimeError("drawer text SECRETDRAWER here")
        with mock.patch.dict(sys.modules, {"psycopg": fake}):
            rz.body()
        self.assertIn("RuntimeError", self.lines[0])
        self.assertNotIn("SECRETDRAWER", self.lines[0])

    def test_the_read_only_setting_is_sent_before_measurement_mocked(self):
        self.dsn("postgresql://x")
        executed = []
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.side_effect = lambda sql, *a: executed.append(sql) or mock.MagicMock()
        fake = mock.MagicMock()
        fake.connect.return_value = conn
        # saved() False: a line saved by an earlier test must not send body() on to keep the (mocked) resume point
        with mock.patch.dict(sys.modules, {"psycopg": fake}), mock.patch.object(rz, "measure") as measure, \
                mock.patch.object(rz, "saved", lambda _n: False):
            measure.side_effect = lambda c, now, **_kw: executed.append("MEASURE") or {
                "slice": 0, "slices": 7, "window_h": 26,
                "a": {"read": 5, "found": 0, "refused": collections.Counter(), "wings": collections.Counter(),
                      "kinds": collections.Counter(), "undated": 0},
                "b": {"read": 5, "found": 0, "refused": collections.Counter(), "stopped": False, "complete": True,
                      "wings": collections.Counter(), "kinds": collections.Counter(), "undated": 0},
            }
            rz.body()
        self.assertLess(executed.index("SET default_transaction_read_only = on"), executed.index("MEASURE"))
        self.assertTrue(fake.connect.call_args.kwargs.get("autocommit"))

    def test_a_blind_redactor_fails_the_whole_check(self):
        self.dsn("postgresql://x")
        fake = mock.MagicMock()
        fake.connect.side_effect = RuntimeError("the control must fail before any connection")
        with mock.patch.object(psec, "full_redactor", lambda: noop_redact), \
                mock.patch.dict(sys.modules, {"psycopg": fake}):
            rz.body()
        fake.connect.assert_not_called()
        self.assertTrue(self.lines[0].startswith("CHECK palace-refile-zero fail"), self.lines)
        self.assertIn("blind", self.lines[0])


class UndatedAndNextStep(unittest.TestCase):
    def setUp(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)

    def test_l1_an_undated_hit_is_counted_apart(self):
        today = rz.today_slice(NOW, 7)
        ids = [f"u{i}" for i in range(400) if psec.slice_of(f"u{i}", 7) == today][:2]
        undated = (ids[0], "money", NEEDLE, {}, "a", "b", "c")  # no filed_at at all
        garbled = row(ids[1], wing="money", doc=NEEDLE, filed="not a date")
        m = rz.measure(Conn([undated, garbled]), NOW)
        self.assertEqual(m["b"]["undated"] + m["a"]["undated"], 2)
        text = rz.render(m)
        self.assertIn("2 of them have no filed_at (--since cannot select them, --slice does)", text)
        self.assertNotIn("by id", text)  # --refile has no such flag (Oracle r2 N5; CodeRabbit 5062651533)

    def test_l4_a_skewed_daemon_says_restart_first(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in d.iterdir()] or d.rmdir())
        (d / "palace-secret-drawers.skew").write_text("{}")
        m = rz.measure(Conn([row("d1", doc=NEEDLE, filed="2026-12-26T08:00:00+00:00")]), NOW)
        with mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(d)}):
            text = rz.render(m)
        self.assertIn("restart palace-daemon", text)
        self.assertLess(text.index("restart palace-daemon"), text.index("--refile"))

    def test_l4_no_skew_state_keeps_the_refile_step(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(d.rmdir)
        m = rz.measure(Conn([row("d1", doc=NEEDLE)]), NOW)
        with mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(d)}):
            self.assertNotIn("restart palace-daemon", rz.render(m))

    def test_l5_an_altered_or_unsafe_wing_drops_the_wing_flag(self):
        m = rz.measure(Conn([row("d1", wing="wing with spaces;rm", doc=NEEDLE, filed="2026-12-26T08:00:00+00:00")]), NOW)
        text = rz.render(m)
        self.assertNotIn("--wing", text)
        self.assertIn("--refile", text)

    def test_l5_a_plain_wing_keeps_its_flag(self):
        m = rz.measure(Conn([row("d1", wing="money", doc=NEEDLE, filed="2026-12-26T08:00:00+00:00")]), NOW)
        self.assertIn("--wing=money", rz.render(m))


class SecretShapedWing(unittest.TestCase):
    """Oracle r2 N1: a wing that safe_label masked was still printed raw after --wing."""

    def test_a_secret_shaped_wing_is_masked_and_never_offered_as_a_flag(self):
        import random
        import re
        import string

        key = "AKIA" + "".join(random.choice(string.ascii_uppercase + string.digits) for _ in range(16))
        aws = re.compile(r"AKIA[A-Z0-9]{16}")
        patches = [
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "TABLES", ("mempalace_drawers",)),
            mock.patch.object(psec, "strong_passes", lambda: ("aws-only", "placeholder")),
            mock.patch.object(psec, "strong_redact", lambda text, _p, _ph: (text, 1 if aws.search(text) else 0)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        m = rz.measure(Conn([row("d1", wing=key, doc=NEEDLE, filed="2026-12-26T08:00:00+00:00")]), NOW)
        text = rz.render(m)
        self.assertNotIn(key, text)
        self.assertIn("holds?a?secret?shape", text)  # the masked label, as the line renders it
        self.assertNotIn("--wing", text)
        self.assertIn("--refile", text)


class ControlErrors(unittest.TestCase):
    """Oracle r2 N2: a redactor that cannot load is not "stopped matching"."""

    def test_a_locked_vault_reaches_the_line_by_its_class(self):
        class SecretPatternsUnavailable(Exception):
            pass

        def locked(_text):
            raise SecretPatternsUnavailable("vault-locked-or-empty")

        lines = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"PALACE_CHECKS_DSN_FILE": str(Path(tmp) / "env")}
        ), mock.patch.object(rz, "emit", lambda _n, t: lines.append(t)), mock.patch.object(
            psec, "full_redactor", lambda: locked
        ):
            (Path(tmp) / "env").write_text("MEMPALACE_POSTGRES_DSN=postgresql://x\n")
            rz.body()
        self.assertTrue(lines[0].startswith("CHECK palace-refile-zero fail"), lines)
        self.assertIn("SecretPatternsUnavailable", lines[0])
        self.assertNotIn("stopped matching", lines[0])


class MainEntry(unittest.TestCase):
    """Oracle r2 N4: main() with and without --stopped."""

    def test_stopped_runs_no_dry_run_and_is_silent_when_the_receipt_matches(self):
        lines = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"PALACE_CHECKS_DIR": tmp, "INVOCATION_ID": "inv-9"}
        ), mock.patch.object(sys, "argv", ["refile_zero.py", "--stopped"]), mock.patch.object(
            rz, "emit", lambda _n, t: lines.append(t)
        ), mock.patch.object(rz, "run", side_effect=AssertionError("a second dry run")):
            rz.write_receipt("inv-9")
            self.assertEqual(rz.main(), 0)
        self.assertEqual(lines, [])

    def test_stopped_writes_the_fail_line_when_no_line_was_written(self):
        lines = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"PALACE_CHECKS_DIR": tmp, "INVOCATION_ID": "inv-10", "SERVICE_RESULT": "timeout"}
        ), mock.patch.object(sys, "argv", ["refile_zero.py", "--stopped"]), mock.patch.object(
            rz, "emit", lambda _n, t: lines.append(t)
        ), mock.patch.object(rz, "run", side_effect=AssertionError("a second dry run")):
            self.assertEqual(rz.main(), 0)
        self.assertTrue(lines[0].startswith("CHECK palace-refile-zero fail"), lines)

    def test_a_plain_run_writes_the_receipt_after_its_line(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"PALACE_CHECKS_DIR": tmp, "INVOCATION_ID": "inv-11"}
        ), mock.patch.object(sys, "argv", ["refile_zero.py"]), mock.patch.object(
            rz, "body", lambda: rz.emit(rz.NAME, rz.line(rz.NAME, "ok", "a fact", "a next"))
        ):
            self.assertEqual(rz.main(), 0)
            self.assertTrue((Path(tmp) / "palace-refile-zero.line").exists())
            self.assertEqual((Path(tmp) / "palace-refile-zero.receipt").read_text(), "inv-11")

    def test_saved_is_false_for_a_name_never_emitted(self):
        import checklib

        self.assertFalse(checklib.saved("a-check-that-never-emitted"))

    def test_no_receipt_when_the_line_could_not_be_saved(self):
        """CodeRabbit 5062651541: emit() swallows a failed save; a receipt then would make --stopped skip the
        recovery and leave yesterday's line current."""
        real_replace = os.replace

        def replace_failing_for_the_line(src, dst, *a, **k):
            if str(dst).endswith("palace-refile-zero.line"):
                raise OSError(24, "EMFILE")
            return real_replace(src, dst, *a, **k)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"PALACE_CHECKS_DIR": tmp, "INVOCATION_ID": "inv-12"}
        ), mock.patch.object(sys, "argv", ["refile_zero.py"]), mock.patch.object(
            rz, "body", lambda: rz.emit(rz.NAME, rz.line(rz.NAME, "ok", "a fact", "a next"))
        ), mock.patch("os.replace", replace_failing_for_the_line):
            self.assertEqual(rz.main(), 0)
            self.assertFalse((Path(tmp) / "palace-refile-zero.line").exists())
            self.assertFalse((Path(tmp) / "palace-refile-zero.receipt").exists())


class StoppedLine(unittest.TestCase):
    """L2: after a kill, yesterday's line must not stay current."""

    def test_stopped_writes_a_fail_line_when_this_invocation_wrote_none(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": tmp}):
            text = rz.stopped_line("inv-1", "timeout", "killed", "TERM")
        self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)
        self.assertIn("no line from this run", text)

    def test_a_receipt_of_another_run_is_not_this_runs_line(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": tmp}):
            rz.write_receipt("yesterday")
            self.assertIsNotNone(rz.stopped_line("today", "success", "exited", "0"))

    def test_outside_systemd_only_a_success_counts_as_a_line(self):
        self.assertIsNone(rz.stopped_line("", "success", "exited", "0"))
        self.assertIsNotNone(rz.stopped_line("", "timeout", "killed", "TERM"))

    def test_stopped_is_silent_when_the_receipt_matches(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": tmp}):
            rz.write_receipt("inv-2")
            self.assertIsNone(rz.stopped_line("inv-2", "success", "exited", "0"))


class CodeRabbitRepairCommand(unittest.TestCase):
    """CodeRabbit 5062651526, 5062651533, 5062651538 on 245f2d92: the suggested command is complete, uncut, and
    names only what --refile can do."""

    def setUp(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in d.iterdir()] or d.rmdir())
        self.dir = d
        env = mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(d)})
        env.start()
        self.addCleanup(env.stop)

    def _next(self, wings):
        rows = [row(f"d{i}", wing=w, doc=NEEDLE) for i, w in enumerate(wings)]
        text = rz.render(rz.measure(Conn(rows), NOW))
        nxt = text.rsplit(" · ", 1)[1]
        self.assertNotIn("…", nxt, "the next field was cut")
        self.assertLessEqual(len(nxt), 200)
        return nxt

    def test_every_affected_plain_wing_is_named_or_none_is(self):
        nxt = self._next(["w1", "w1", "w2", "w2", "w3", "w3", "w4"])
        for w in ("w1", "w2", "w3", "w4"):
            self.assertIn(f"--wing={w}", nxt)

    def test_a_masked_wing_beside_a_plain_one_drops_every_wing_flag(self):
        nxt = self._next(["money", "wing with spaces;rm"])
        self.assertNotIn("--wing", nxt)
        self.assertIn(f"--refile --as-check --since {SINCE}`", nxt)

    def test_a_single_plain_wing_keeps_its_flag(self):
        self.assertIn("--wing=money`", self._next(["money"]))

    def test_a_wing_that_starts_with_a_hyphen_is_bound_to_its_flag(self):
        # As a separate argument, argparse reads -x as an option and rejects the command.
        self.assertIn("--wing=-x`", self._next(["-x"]))

    def test_three_long_wings_never_cut_the_command(self):
        nxt = self._next(["a" * 48, "b" * 48, "c" * 48])
        self.assertIn("`--commit`", nxt)
        self.assertEqual(nxt.count("`"), 4)  # both commands whole

    def test_the_restart_prefix_leaves_room_for_a_short_wings_flag(self):
        (self.dir / "palace-secret-drawers.skew").write_text("{}")
        nxt = self._next(["money"])
        self.assertIn("restart palace-daemon", nxt)
        self.assertIn("--wing=money`", nxt)

    def test_the_restart_prefix_never_cuts_the_commit_step(self):
        (self.dir / "palace-secret-drawers.skew").write_text("{}")
        nxt = self._next(["m" * 48])
        self.assertIn("restart palace-daemon", nxt)
        self.assertIn("`--commit`", nxt)


SINCE = "2026-12-24"  # the window's first day, local time: it starts at 23:00 there, 07:00 on 12-25 in UTC


class SuggestedCommand(unittest.TestCase):
    """The command on the line is bounded and reaches every drawer the line counted (Flow 0346b107): it was
    ``--refile --since 2000-01-01``, which reads the whole palace into memory. Each is RUN here, over the same rows."""

    def setUp(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": tmp.name, "PALACE_SECRETS_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.k = rz.today_slice(NOW, 7)
        self.mine = [f"i{i}" for i in range(400) if psec.slice_of(f"i{i}", 7) == self.k]
        self.other = [f"i{i}" for i in range(400) if psec.slice_of(f"i{i}", 7) != self.k]

    def check(self, rows):
        """(the next field, the drawers its commands write, the ids a refile of everything would change)."""
        import contextlib
        import io
        import shlex

        text = rz.render(rz.measure(Conn(rows), NOW))
        nxt = text.rsplit(" · ", 1)[1]
        self.assertLessEqual(len(nxt), 200)
        self.assertNotIn("…", nxt)
        self.assertNotIn("2000-01-01", nxt)
        commands = [c for c in nxt.split("`")[1::2] if c != "--commit"]
        self.assertTrue(commands, nxt)
        written = set()

        class Pg(Conn):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        for command in commands:
            prog, *argv = shlex.split(command)
            self.assertEqual(prog, "palace_secrets.py")
            pg = mock.MagicMock()
            pg.connect.return_value = Pg(rows)
            with (
                mock.patch.dict(sys.modules, {"psycopg": pg}),
                mock.patch.object(psec, "read_var", lambda *a: "x"),
                mock.patch.object(psec, "redact_rows", lambda c, hits, d: written.update(h[1] for h in hits) or (len(hits), 0)),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(psec.main([*argv, "--commit"]), 0)
        return nxt, written

    def old(self, did, **kw):
        return row(did, doc=NEEDLE, filed="2026-11-01T00:00:00+00:00", **kw)

    def test_a_warn_names_todays_own_slice(self):
        ids = self.mine[:3]
        nxt, written = self.check([self.old(i, wing="diary") for i in ids] + [row("fresh")])
        self.assertIn(f"`palace_secrets.py --refile --as-check --slice {self.k + 1}/7`", nxt)
        self.assertNotIn("--since", nxt)
        self.assertNotIn("--wing", nxt)  # --slice reads every wing, and refuses the flag
        self.assertEqual(written, set(ids))

    def test_a_window_hit_is_reached_by_the_windows_own_day(self):
        did = self.other[0]
        early = "2026-12-25T07:30:00+00:00"  # half an hour inside the 26 h window
        nxt, written = self.check([row(did, wing="money", doc=NEEDLE, filed=early)])
        self.assertIn(f"`palace_secrets.py --refile --as-check --since {SINCE} --wing=money`", nxt)
        self.assertNotIn("--slice", nxt)
        self.assertEqual(written, {did})

    def test_hits_in_both_get_both_commands_whole_even_with_the_restart(self):
        rows = [row(self.other[0], wing="money", doc=NEEDLE), self.old(self.mine[0], wing="diary")]
        for skew in (False, True):
            with self.subTest(skew=skew):
                if skew:
                    (self.dir / "palace-secret-drawers.skew").write_text("{}")
                nxt, written = self.check(rows)
                self.assertEqual("restart palace-daemon" in nxt, skew)
                self.assertTrue(nxt.endswith("`--commit`"), nxt)
                self.assertEqual(written, {self.other[0], self.mine[0]})

    def test_the_longest_field_is_never_cut(self):
        (self.dir / "palace-secret-drawers.skew").write_text("{}")
        ids = [f"i{i}" for i in range(4000)]
        with mock.patch.dict(os.environ, {"PALACE_REFILE_SLICES": "64"}), mock.patch.object(rz, "today_slice", lambda *_: 63):
            mine = next(i for i in ids if psec.slice_of(i, 64) == 63)
            nxt, written = self.check([row("x", doc=NEEDLE), self.old(mine)])
        self.assertIn("--slice 64/64`", nxt)
        self.assertEqual(written, {"x", mine})

    def test_a_fresh_drawer_in_todays_slice_needs_the_window_command_only(self):
        did = self.mine[0]  # counted by the window and by the slice
        nxt, written = self.check([row(did, wing="money", doc=NEEDLE)])
        self.assertIn("--wing=money`", nxt)
        self.assertNotIn("--slice", nxt)
        self.assertEqual(written, {did})

    def test_undated_hits_are_reached(self):
        did = self.mine[0]
        nxt, written = self.check([(did, "money", NEEDLE, {}, "a", "b", "c")])
        self.assertIn("--slice", nxt)
        self.assertNotIn("manual", nxt)
        self.assertEqual(written, {did})

    def test_the_commands_leave_the_code_only_drawers_the_check_leaves(self):
        rows = [
            row(self.other[0], wing="diary", doc=NEEDLE),
            row(self.other[1], wing="diary", doc=PIN),
            row(self.other[2], wing="money", doc=PIN),
            self.old(self.mine[0], wing="diary"),
            row(self.mine[1], wing="diary", doc=PIN, filed="2026-11-01T00:00:00+00:00"),
            row(self.mine[2], wing="ha", doc=PIN, filed="2026-11-01T00:00:00+00:00"),
        ]
        _nxt, written = self.check(rows)
        self.assertEqual(written, {self.other[0], self.other[2], self.mine[0], self.mine[2]})


class CodeKind(unittest.TestCase):
    """Sen's ruling of 2026-12-27: a drawer that gains only ``code`` is information, except in the full wings."""

    def setUp(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)
        self.k = rz.today_slice(NOW, 7)
        self.mine = [f"i{i}" for i in range(400) if psec.slice_of(f"i{i}", 7) == self.k]
        self.other = [f"i{i}" for i in range(400) if psec.slice_of(f"i{i}", 7) != self.k]

    def run_check(self, rows):
        m = rz.measure(Conn(rows), NOW)
        return m, rz.render(m)

    @staticmethod
    def old(did, doc, wing="diary"):
        return row(did, wing=wing, doc=doc, filed="2026-11-01T00:00:00+00:00")

    def test_code_only_drawers_are_information_and_never_a_warn(self):
        rows = [row(i, wing="diary", doc=f"pin {PIN}") for i in self.other[:2]]
        rows += [self.old(i, PIN) for i in self.mine[:3]]
        m, text = self.run_check(rows)
        self.assertTrue(text.startswith("CHECK palace-refile-zero ok"), text)
        self.assertEqual((m["a"]["found"], m["b"]["found"]), (0, 0))
        self.assertIn("code-only, left as filed (not a failure): 2 in the window, 3 in the slice", text)
        self.assertTrue(text.endswith(" · owner palace lane"), text)  # nothing to run

    def test_the_information_is_counts_only(self):
        _m, text = self.run_check([row(self.other[0], wing="diary", doc=f"pin {PIN}")])
        for word in (PIN, "diary", self.other[0], "pin "):
            self.assertNotIn(word, text)

    def test_no_code_only_drawer_prints_no_information(self):
        self.assertNotIn("code-only", self.run_check([row("d1")])[1])

    def test_a_code_only_drawer_in_a_full_wing_still_counts(self):
        for wing in ("money", "squire", "ha"):
            with self.subTest(wing=wing, where="window"):
                m, text = self.run_check([row(self.other[0], wing=wing, doc=PIN)])
                self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)
                self.assertEqual(m["a"]["found"], 1)
                self.assertIn(f"wings {wing}×1; kinds code×1", text)
                self.assertNotIn("code-only", text)
            with self.subTest(wing=wing, where="slice"):
                m, text = self.run_check([self.old(self.mine[0], PIN, wing), row("fresh")])
                self.assertTrue(text.startswith("CHECK palace-refile-zero warn"), text)
                self.assertEqual((m["a"]["found"], m["b"]["found"]), (0, 1))

    def test_a_wing_named_like_a_full_one_is_not_one(self):
        for wing in ("money2", "Money", "ha_notes", ""):
            with self.subTest(wing=wing):
                _m, text = self.run_check([row(self.other[0], wing=wing, doc=PIN)])
                self.assertTrue(text.startswith("CHECK palace-refile-zero ok"), text)

    def test_a_drawer_that_gains_another_kind_too_counts_with_its_code(self):
        m, text = self.run_check([row(self.other[0], wing="diary", doc=f"{PIN} {NEEDLE}")])
        self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)
        self.assertEqual(m["a"]["kinds"], {"code": 1, "fake": 1})

    def split(self, *docs):
        return [
            row(f"p_c{i}", wing="diary", doc=d, parent_drawer_id="p", split_total=len(docs), chunk_index=i)
            for i, d in enumerate(docs)
        ]

    def test_a_split_is_judged_whole_as_the_refile_does(self):
        """One value across the cut: the head gains ``code``, its tail only ``straddle``."""
        head, tail = PIN[:6], PIN[6:]
        m, text = self.run_check(self.split(f"x {head}", f"{tail} y"))
        self.assertTrue(text.startswith("CHECK palace-refile-zero ok"), text)
        self.assertEqual((m["a"]["found"], m["a"]["skipped"]), (0, 2))
        m, text = self.run_check(self.split(f"x {head}", f"{tail} {NEEDLE}"))
        self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)
        self.assertEqual((m["a"]["found"], m["a"]["skipped"]), (2, 0))  # the head goes with its tail's other kind

    def test_a_split_half_written_across_tables_counts_though_its_rest_is_only_code(self):
        """The refile never skips such a split (psec.PART_REDACTED), so the check must not call it left as filed."""
        head, rest = self.split("a [redacted fake]", f"b {PIN}")

        class TwoTables(Conn):
            def execute(self, sql, params=None):
                self.rows = [rest] if "FROM mempalace_private_drawers" in sql else [head]
                return super().execute(sql, params)

        with mock.patch.object(psec, "TABLES", ("mempalace_drawers", "mempalace_private_drawers")):
            m = rz.measure(TwoTables([]), NOW)
        self.assertEqual((m["a"]["found"], m["a"]["skipped"]), (1, 0))
        text = rz.render(m)
        self.assertTrue(text.startswith("CHECK palace-refile-zero fail"), text)
        self.assertIn("part-redacted×1", text)
        m, text = self.run_check([head, rest])  # control: in one table it is the ordinary code-only split
        self.assertEqual((m["a"]["found"], m["a"]["skipped"]), (0, 1))

    def test_an_undated_code_only_drawer_is_not_an_undated_hit(self):
        m, text = self.run_check([(self.mine[0], "diary", PIN, {}, "a", "b", "c"), row("fresh")])
        self.assertEqual(m["b"]["undated"], 0)
        self.assertNotIn("no filed_at", text)

    def test_a_code_only_drawer_in_the_slice_adds_no_slice_command(self):
        _m, text = self.run_check([row(self.other[0], wing="money", doc=NEEDLE), self.old(self.mine[0], PIN)])
        self.assertIn("--since", text)
        self.assertNotIn("--slice", text)

    def test_the_check_and_the_refile_read_one_list(self):
        with mock.patch.object(psec, "FULL_WINGS", ("bank",)):
            m, _t = self.run_check([row(self.other[0], wing="bank", doc=PIN), row(self.other[1], wing="money", doc=PIN)])
        self.assertEqual((m["a"]["found"], m["a"]["skipped"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
