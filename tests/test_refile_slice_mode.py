"""palace_secrets.py --refile --slice K/N, --skip-kind code and --full-wing W (Flow 0346b107).

--since reads its whole scope into memory; --slice walks refile_slice's keyset pages and writes page by page. The kind
selection leaves alone a drawer the PIN pass alone would change (``code``), except in the wings named.

Fakes only: a fake connection that answers the refile's queries and applies the writes, a fake redactor with two kinds.
"""

from __future__ import annotations

import collections
import datetime as dt
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

_spec = importlib.util.spec_from_file_location("check_palace_secrets", CHECKS / "palace_secrets.py")
psec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(psec)

PIN, TOKEN = "FAKEPIN4821", "FAKETOKENVALUE"
TABLE = "mempalace_drawers"


def fake_redact(text):
    return text.replace(PIN, "[redacted code]").replace(TOKEN, "[redacted token sha256:0a1b2c3d]")


def row(did, doc="plain", wing="w", **meta):
    return (did, wing, doc, {"filed_at": "2026-12-26T01:00:00-08:00", **meta}, "a", "b", "c")


def split(parent, *docs, wing="w"):
    return [
        row(f"{parent}_c{i}", d, wing, parent_drawer_id=parent, split_total=len(docs), chunk_index=i)
        for i, d in enumerate(docs)
    ]


class Conn:
    """One table's rows. ``most`` is the largest result set handed out."""

    def __init__(self, rows):
        self.rows = {r[0]: r for r in rows}
        self.sql, self.pages, self.most, self.fail_on_page = [], [], 0, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        rows = []
        if "mod(get_byte" in sql:
            last, n, k, limit = params
            self.pages.append((k, n, last))
            if self.fail_on_page == len(self.pages):
                raise RuntimeError(f"text {TOKEN} in a message")
            ids = sorted(i for i in self.rows if i > last and psec.slice_of(i, n) == k)[:limit]
            rows = [self.rows[i] for i in ids]
        elif "parent_drawer_id' = ANY" in sql:
            rows = [r for r in self.rows.values() if r[3].get("parent_drawer_id") in params[0]]
        elif sql.startswith("SELECT"):
            rows = list(self.rows.values())
        self.most = max(self.most, len(rows))
        res = mock.MagicMock()
        res.fetchall.return_value = rows
        return res


class Cli(unittest.TestCase):
    def setUp(self):
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state, True)
        self.batches, self.bad_ids = [], set()
        self.pg = mock.MagicMock()
        for p in (
            mock.patch.dict(os.environ, {"PALACE_SECRETS_STATE_DIR": str(state)}),
            mock.patch.dict(sys.modules, {"psycopg": self.pg}),
            mock.patch.object(psec, "read_var", lambda *a: "x"),
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "meta_redactor", lambda: list),
            mock.patch.object(psec, "strong_passes", lambda: (None, None)),
            mock.patch.object(psec, "TABLES", (TABLE,)),
            mock.patch.object(psec, "redact_rows", self.write),
        ):
            p.start()
            self.addCleanup(p.stop)

    def write(self, conn, found, bdir):
        self.batches.append([h[1] for h in found])
        bad = 0
        for _t, did, wing, nd, nm, _k, _md5 in found:
            if did in self.bad_ids:
                bad += 1
            else:
                conn.rows[did] = (did, wing, nd, nm, "a", "b", "c")
        return len(found) - bad, bad

    def run_cli(self, conn, *argv):
        self.pg.connect.return_value = conn
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = psec.main(["--refile", *argv])
            except SystemExit as exc:
                rc = exc.code
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertNotIn(PIN, out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue()

    @property
    def written(self):
        return sorted(i for b in self.batches for i in b)


class Slice(Cli):
    def test_a_dry_run_prints_the_counts_and_writes_nothing(self):
        conn = Conn([row("d1", f"x {TOKEN}", "money"), row("d2", f"x {TOKEN} {PIN}", "diary"), row("d3")])
        rc, out, _e = self.run_cli(conn, "--slice", "1/1")
        self.assertEqual(rc, 0)
        self.assertEqual(self.batches, [])
        self.assertIn("refile dry run: scanned 3 rows; 2 would change", out)
        self.assertIn("  money: 1\n", out)
        self.assertIn("  diary: 1\n", out)
        self.assertRegex(out, r"kinds: token×2, code×1")

    def test_the_n_slices_cover_every_row_once(self):
        rows = [row(f"d{i}", f"x {TOKEN}") for i in range(60)]
        conn = Conn(rows)
        for k in (1, 2, 3):
            self.assertEqual(self.run_cli(conn, "--slice", f"{k}/3", "--commit")[0], 0)
        self.assertEqual(self.written, sorted(r[0] for r in rows))

    def test_a_slice_is_numbered_as_the_check_prints_it(self):
        conn = Conn([row("d1")])
        self.run_cli(conn, "--slice", "3/7")
        self.assertEqual(conn.pages[0][:2], (2, 7))  # "slice 3/7" on the CHECK line is k = 2

    def test_it_reads_and_writes_a_page_at_a_time(self):
        conn = Conn([row(f"d{i:03}", f"x {TOKEN}") for i in range(25)])
        with mock.patch.object(psec, "PAGE", 10):
            rc, out, _e = self.run_cli(conn, "--slice", "1/1", "--commit")
        self.assertEqual(rc, 0)
        self.assertEqual([len(b) for b in self.batches], [10, 10, 5])
        self.assertEqual(conn.most, 10)
        self.assertIn("scanned 25 rows; 25 would change", out)
        self.assertIn("redacted 25 failed 0", out)

    def test_a_split_read_on_two_pages_is_counted_and_written_once(self):
        rows = split("p", f"a {TOKEN}", "b") + [row("p_c0x")]
        conn = Conn(rows)
        with mock.patch.object(psec, "PAGE", 1):
            _rc, out, _e = self.run_cli(conn, "--slice", "1/1")
        self.assertIn("; 1 would change", out)
        self.bad_ids = {"p_c0"}
        with mock.patch.object(psec, "PAGE", 1):
            rc, out, _e = self.run_cli(conn, "--slice", "1/1", "--commit")
        self.assertEqual(rc, 1)
        self.assertEqual(self.written, ["p_c0"])
        self.assertIn("redacted 0 failed 1", out)

    def test_refused_rows_are_printed(self):
        conn = Conn([row("p_c0", f"a {TOKEN}", parent_drawer_id="p", chunk_index=0)])
        _rc, out, _e = self.run_cli(conn, "--slice", "1/1")
        self.assertIn("refused: no split_total 1", out)

    def test_a_stop_says_what_was_done_and_never_the_error_text(self):
        conn = Conn([row(f"d{i:03}", f"x {TOKEN}") for i in range(25)])
        conn.fail_on_page = 3
        with mock.patch.object(psec, "PAGE", 10):
            rc, out, _e = self.run_cli(conn, "--slice", "1/1", "--commit")
        self.assertEqual(rc, 2)
        self.assertIn("refile commit: STOPPED early: scanned 20 rows; 20 would change", out)
        self.assertIn("redacted 20 failed 0", out)
        self.assertIn("refile: failed (RuntimeError)", out)

    def test_the_scope_is_since_or_slice_and_a_bad_one_is_an_error_before_any_read(self):
        since = ("--since", "2026-12-25T20:44")
        for argv in (
            (),
            (*since, "--slice", "1/7"),
            ("--slice", "0/7"),
            ("--slice", "8/7"),
            ("--slice", "1/0"),
            ("--slice", "1/257"),
            ("--slice", "x"),
            ("--slice", "1/7", "--until", "2026-12-26"),
            ("--slice", "1/7", "--wing", "money"),
            ("--slice", "1/7", "--room", "diary"),
        ):
            with self.subTest(argv=argv):
                self.pg.connect.reset_mock()
                conn = Conn([row("d1", TOKEN)])
                rc, _out, err = self.run_cli(conn, *argv)
                self.assertEqual(rc, 2)
                self.assertRegex(err, r"--slice|--since")
                self.assertNotIn("unrecognized", err)
                self.pg.connect.assert_not_called()


class Kinds(Cli):
    SCOPES = (("--slice", "1/1"), ("--since", "2026-12-25T20:44"))

    def test_a_code_only_row_is_skipped_and_a_row_with_another_kind_is_written_in_full(self):
        for scope in self.SCOPES:
            with self.subTest(scope=scope):
                self.batches.clear()
                conn = Conn([row("d1", f"x {PIN}"), row("d2", f"x {PIN} {TOKEN}"), row("d3", f"x {TOKEN}")])
                rc, out, _e = self.run_cli(conn, *scope, "--skip-kind", "code", "--commit")
                self.assertEqual(rc, 0)
                self.assertEqual(self.written, ["d2", "d3"])
                self.assertEqual(conn.rows["d2"][2], fake_redact(f"x {PIN} {TOKEN}"))
                self.assertIn(PIN, conn.rows["d1"][2])
                self.assertIn("scanned 3 rows; 2 would change", out)
                self.assertRegex(out, r"kinds: token×2, code×1")
                self.assertIn("skipped (only code): 1", out)

    def test_without_the_flag_a_code_only_row_is_found(self):
        _rc, out, _e = self.run_cli(Conn([row("d1", f"x {PIN}")]), "--slice", "1/1")
        self.assertIn("; 1 would change", out)
        self.assertNotIn("skipped", out)

    def test_a_full_wing_ignores_the_skip_and_is_counted_apart(self):
        rows = [
            row("m1", f"x {PIN}", "money"),
            row("m2", f"x {PIN}", "money"),
            row("m3", f"x {PIN} {TOKEN}", "money"),
            row("m4", "plain", "money"),
            row("b1", f"x {PIN}", "bank"),
            row("w1", f"x {PIN}"),
            row("w2", f"x {TOKEN}"),
            row("w3", f"x {PIN}", "money2"),
        ]
        for scope in self.SCOPES:
            with self.subTest(scope=scope):
                self.batches.clear()
                rc, out, _e = self.run_cli(
                    Conn(rows), *scope, "--skip-kind", "code", "--full-wing", "money", "--full-wing", "bank", "--commit"
                )
                self.assertEqual(rc, 0)
                self.assertEqual(self.written, ["b1", "m1", "m2", "m3", "w2"])
                self.assertIn("; 5 would change", out)
                self.assertIn("full-wing rows: 4 would change (of which code-only 3)", out)
                self.assertIn("skipped (only code): 2", out)

    def test_the_full_wing_line_is_printed_at_zero(self):
        _rc, out, _e = self.run_cli(Conn([row("d1")]), "--slice", "1/1", "--skip-kind", "code", "--full-wing", "money")
        self.assertIn("full-wing rows: 0 would change (of which code-only 0)", out)

    def test_a_split_is_skipped_or_written_whole(self):
        head, tail = PIN[:6], PIN[6:]
        rows = [
            *split("a", f"x {head}", f"{tail} y"),  # one PIN across a cut: only code, though its tail gains no kind
            *split("b", f"x {head}", f"{tail} {TOKEN}"),  # the tail is written for the token, so the head must be too
            *split("c", f"x {PIN}", "plain"),
        ]
        conn = Conn(rows)
        _rc, out, _e = self.run_cli(conn, "--slice", "1/1", "--skip-kind", "code", "--commit")
        self.assertEqual(self.written, ["b_c0", "b_c1"])
        self.assertEqual(conn.rows["b_c0"][2], "x [redacted code]")
        self.assertEqual(conn.rows["a_c0"][2] + conn.rows["a_c1"][2], f"x {PIN} y")
        self.assertIn("skipped (only code): 3", out)

    def test_code_in_metadata_counts_as_code(self):
        metas = lambda ms: [{k: fake_redact(v) if isinstance(v, str) else v for k, v in m.items()} for m in ms]  # noqa: E731
        with mock.patch.object(psec, "meta_redactor", lambda: metas):
            conn = Conn([row("d1", f"x {PIN}", note=PIN), row("d2", f"x {PIN}", note=TOKEN)])
            self.run_cli(conn, "--slice", "1/1", "--skip-kind", "code", "--commit")
        self.assertEqual(self.written, ["d2"])

    def test_as_check_is_the_nightly_checks_own_choice(self):
        rows = [row("w1", PIN), row("w2", TOKEN), *(row(f"f{i}", PIN, w) for i, w in enumerate(("money", "squire", "ha")))]
        spelled = [f"--full-wing={w}" for w in ("money", "squire", "ha")]
        for scope in self.SCOPES:
            outs = []
            for flags in (["--as-check"], ["--skip-kind", "code", *spelled]):
                with self.subTest(scope=scope, flags=flags):
                    self.batches.clear()
                    rc, out, _e = self.run_cli(Conn(rows), *scope, *flags, "--commit")
                    self.assertEqual((rc, self.written), (0, ["f0", "f1", "f2", "w2"]))
                    outs.append(out)
            self.assertEqual(outs[0], outs[-1])

    def test_as_check_takes_no_flag_that_would_change_it(self):
        for extra in (["--skip-kind", "code"], ["--full-wing", "money"]):
            with self.subTest(extra=extra):
                rc, _o, err = self.run_cli(Conn([]), "--slice", "1/1", "--as-check", *extra)
                self.assertEqual(rc, 2)
                self.assertIn("--as-check takes no", err)

    def test_only_code_can_be_skipped(self):
        rc, _o, err = self.run_cli(Conn([]), "--slice", "1/1", "--skip-kind", "cod")
        self.assertEqual(rc, 2)
        self.assertIn("invalid choice", err)


class Backups(unittest.TestCase):
    def test_two_pages_written_in_one_second_each_get_a_backup(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        now = dt.datetime(2026, 12, 27, 3, 0, tzinfo=dt.timezone.utc)
        with mock.patch.object(psec.dt, "datetime", mock.MagicMock(now=lambda tz=None: now)):
            for text in ("one", "two", "three"):
                with psec._backup_file(d, TABLE) as f:
                    f.write(text)
        files = sorted(d.iterdir())
        self.assertEqual(sorted(f.read_text() for f in files), ["one", "three", "two"])
        self.assertEqual({f.stat().st_mode & 0o777 for f in files}, {0o600})
        self.assertTrue(all(f.suffix == ".jsonl" for f in files))


class SliceDictIsUnchanged(unittest.TestCase):
    def test_refile_slice_still_returns_every_hit_for_the_check(self):
        conn = Conn([row(f"d{i:03}", f"x {TOKEN}") for i in range(25)])
        with mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "meta_redactor", lambda: list
        ), mock.patch.object(psec, "TABLES", (TABLE,)):
            progress = {}
            found = psec.refile_slice(conn, 0, 1, collections.Counter(), progress, page=10)
        self.assertEqual(len(found), 25)
        self.assertEqual((progress["rows"], progress["complete"], progress["stopped"]), (25, True, False))


if __name__ == "__main__":
    unittest.main()
