"""palace_secrets.redact_rows writes a page whole or not at all, across tables (CodeRabbit on pd#477).

A split's chunks can sit in two tables. Committed table by table, a failure left one side written; a rerun with
--skip-kind code then saw only a code-only leftover and skipped it. Fakes only: a connection with tables, versions and a
transaction that rolls back, a fake embedder, a fake redactor with two kinds.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

_spec = importlib.util.spec_from_file_location("check_palace_secrets", CHECKS / "palace_secrets.py")
psec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(psec)

PIN, TOKEN = "FAKEPIN4821", "FAKETOKENVALUE"
SHARED, PRIVATE = "mempalace_drawers", "mempalace_private_drawers"
SCOPES = (("--slice", "1/1"), ("--since", "2026-12-25T20:44"))


def fake_redact(text):
    return text.replace(PIN, "[redacted code]").replace(TOKEN, "[redacted token sha256:0a1b2c3d]")


def chunk(parent, i, total, doc, wing="w"):
    return (f"{parent}_c{i}", wing, doc, {"parent_drawer_id": parent, "split_total": total, "chunk_index": i})


class Conn:
    """Tables of {id: [wing, document, metadata, version]}. A write bumps the version; a transaction that raises puts
    everything back. ``on_update(table, id)`` runs before each UPDATE."""

    def __init__(self, **tables):
        self.data = {SHARED: {}, PRIVATE: {}}
        for table, rows in tables.items():
            for did, wing, doc, meta in rows:
                stamped = {"filed_at": "2026-12-26T01:00:00-08:00", **meta}
                self.data[table][did] = [wing, doc, stamped, 1]
        self.events, self.on_update, self.fail_on_read = [], lambda table, did: None, None
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def transaction(self):
        before = copy.deepcopy(self.data)
        self.events.append("begin")
        try:
            yield
        except BaseException:
            self.data = before
            self.events.append("rollback")
            raise
        self.events.append("commit")

    def doc(self, table, did):
        return self.data[table][did][1]

    def _row(self, table, did):
        wing, doc, meta, version = self.data[table][did]
        return (did, wing, doc, copy.deepcopy(meta), f"d{version}", f"m{version}", "e")

    def execute(self, sql, params=None):
        res = mock.MagicMock(rowcount=1)
        table = next((t for t in (PRIVATE, SHARED) if f" {t} " in f"{sql} "), None)
        if sql.startswith("UPDATE"):
            doc, meta, _vec, did = params
            self.on_update(table, did)
            self.events.append(f"update {table}")
            row = self.data[table][did]
            row[1:] = [doc, json.loads(meta), row[3] + 1]
        elif "FOR UPDATE" in sql:
            self.events.append(f"lock {table}")
            res.fetchall.return_value = [
                (did, r[2], json.dumps(r[3]), "[0]", *r[4:])
                for did in sorted(params[0])
                if did in self.data[table]
                for r in [self._row(table, did)]
            ]
        elif "mod(get_byte" in sql:
            self.reads += 1
            if self.reads == self.fail_on_read:
                raise RuntimeError(f"text {TOKEN} in a message")
            last, _n, _k, limit = params
            ids = sorted(i for i in self.data[table] if i > last)[:limit]
            res.fetchall.return_value = [self._row(table, i) for i in ids]
        elif "= ANY" in sql:
            res.fetchall.return_value = [
                self._row(table, i) for i, r in self.data[table].items() if r[2].get("parent_drawer_id") in params[0]
            ]
        elif sql.startswith("SELECT"):
            res.fetchall.return_value = [self._row(table, i) for i in self.data[table]]
        return res


class Case(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.state, True)
        self.embed = lambda docs: [[0.0] for _ in docs]
        self.pg = mock.MagicMock()
        backend = types.ModuleType("mempalace.backends.postgres")
        backend._embed = lambda docs: self.embed(docs)
        fakes = {
            "psycopg": self.pg,
            "mempalace": types.ModuleType("mempalace"),
            "mempalace.backends": types.ModuleType("mempalace.backends"),
            "mempalace.backends.postgres": backend,
        }
        for p in (
            mock.patch.dict(os.environ, {"PALACE_SECRETS_STATE_DIR": str(self.state)}),
            mock.patch.dict(sys.modules, fakes),
            mock.patch.object(psec, "read_var", lambda *a: "x"),
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "meta_redactor", lambda: list),
            mock.patch.object(psec, "strong_passes", lambda: (None, None)),
            mock.patch.object(psec, "TABLES", (SHARED, PRIVATE)),
        ):
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, conn, *argv, raises=None):
        self.pg.connect.return_value = conn
        out, err, rc = io.StringIO(), io.StringIO(), None
        with redirect_stdout(out), redirect_stderr(err):
            if raises:
                with self.assertRaises(raises):
                    psec.main(["--refile", *argv])
            else:
                rc = psec.main(["--refile", *argv])
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertNotIn(PIN, out.getvalue() + err.getvalue())
        return rc, out.getvalue()

    def backups(self):
        return sorted((self.state / "backup").glob("*.jsonl"))

    @staticmethod
    def cross():
        """A split with a token chunk in shared and a code-only chunk in private."""
        return Conn(**{SHARED: [chunk("p", 0, 2, f"a {TOKEN}")], PRIVATE: [chunk("p", 1, 2, f"b {PIN}")]})


COMMIT = ("--slice", "1/1", "--skip-kind", "code", "--commit")


class OneTransaction(Case):
    def test_a_version_mismatch_in_the_second_table_leaves_the_first_unwritten(self):
        for scope in SCOPES:
            with self.subTest(scope=scope):
                conn = self.cross()

                def change_private_meanwhile(docs):
                    conn.data[PRIVATE]["p_c1"][3] = 9
                    return [[0.0] for _ in docs]

                self.embed = change_private_meanwhile
                rc, out = self.run_cli(conn, *scope, "--skip-kind", "code", "--commit")
                self.assertEqual(rc, 1)
                self.assertIn("redacted 0 failed 2", out)
                self.assertEqual(conn.doc(SHARED, "p_c0"), f"a {TOKEN}")
                self.assertEqual(conn.doc(PRIVATE, "p_c1"), f"b {PIN}")
                # the rerun still has the whole split to write, so nothing is left behind the skip
                self.embed = lambda docs: [[0.0] for _ in docs]
                rc, out = self.run_cli(conn, *scope, "--skip-kind", "code", "--commit")
                self.assertEqual(rc, 0)
                self.assertIn("redacted 2 failed 0", out)
                self.assertEqual(conn.doc(PRIVATE, "p_c1"), "b [redacted code]")

    def test_a_row_deleted_since_the_scan_fails_the_page_before_any_update(self):
        conn = self.cross()

        def delete_private_meanwhile(docs):
            del conn.data[PRIVATE]["p_c1"]
            return [[0.0] for _ in docs]

        self.embed = delete_private_meanwhile
        rc, out = self.run_cli(conn, *COMMIT)
        self.assertEqual(rc, 1)
        self.assertIn("redacted 0 failed 2", out)
        self.assertEqual([e.split()[0] for e in conn.events], ["begin", "lock", "lock", "rollback"])
        self.assertEqual(self.backups(), [])

    def test_an_update_that_fails_in_the_second_table_rolls_back_the_first(self):
        conn = self.cross()

        def boom(table, did):
            if table == PRIVATE:
                raise RuntimeError(TOKEN)

        conn.on_update = boom
        rc, out = self.run_cli(conn, *COMMIT)
        self.assertEqual(rc, 1)
        self.assertIn("redacted 0 failed 2", out)
        self.assertEqual(conn.doc(SHARED, "p_c0"), f"a {TOKEN}")

    def test_an_embedder_that_raises_fails_the_page_and_the_next_page_goes_on(self):
        conn = self.cross()
        conn.data[SHARED]["z"] = ["w", f"x {TOKEN}", {}, 1]

        def embed(docs):
            if any(d.startswith("b ") for d in docs):
                raise RuntimeError(TOKEN)
            return [[0.0] for _ in docs]

        self.embed = embed
        with mock.patch.object(psec, "PAGE", 1):
            rc, out = self.run_cli(conn, *COMMIT)
        self.assertEqual(rc, 1)
        self.assertIn("redacted 1 failed 2", out)
        self.assertNotIn("STOPPED", out)
        self.assertEqual(conn.doc(SHARED, "p_c0"), f"a {TOKEN}")
        self.assertEqual(conn.doc(SHARED, "z"), "x [redacted token sha256:0a1b2c3d]")

    def test_an_embedder_that_returns_too_few_fails_the_page_before_any_transaction(self):
        conn = self.cross()
        self.embed = lambda docs: [[0.0] for d in docs if not d.startswith("b ")]
        rc, out = self.run_cli(conn, *COMMIT)
        self.assertEqual(rc, 1)
        self.assertIn("redacted 0 failed 2", out)
        self.assertEqual(conn.doc(SHARED, "p_c0"), f"a {TOKEN}")
        self.assertEqual(conn.events, [])

    def test_every_table_is_checked_and_backed_up_before_the_first_update(self):
        conn = self.cross()
        seen = []
        conn.on_update = lambda table, did: seen.append(
            sorted(json.loads(x)["id"] for f in self.backups() for x in f.read_text().splitlines())
        )
        rc, out = self.run_cli(conn, *COMMIT)
        self.assertEqual(rc, 0)
        self.assertIn("redacted 2 failed 0", out)
        self.assertNotIn("in the page being written", out)
        self.assertEqual(seen, [["p_c0", "p_c1"]] * 2)
        self.assertEqual([e.split()[0] for e in conn.events], ["begin", "lock", "lock", "update", "update", "commit"])
        texts = "".join(f.read_text() for f in self.backups())
        self.assertIn(TOKEN, texts)  # the backup holds the row as it was
        self.assertIn(PIN, texts)


class Stopped(Case):
    def test_an_interrupt_inside_a_page_reports_none_of_it_as_redacted(self):
        conn = self.cross()

        def interrupt(table, did):
            if table == PRIVATE:
                raise KeyboardInterrupt

        conn.on_update = interrupt
        _rc, out = self.run_cli(conn, *COMMIT, raises=KeyboardInterrupt)
        self.assertIn("STOPPED early", out)
        self.assertIn("redacted 0 failed 0", out)
        self.assertIn("in the page being written: 2", out)
        self.assertEqual(conn.doc(SHARED, "p_c0"), f"a {TOKEN}")
        self.assertEqual(conn.doc(PRIVATE, "p_c1"), f"b {PIN}")

    def test_a_stop_in_page_two_reports_page_ones_counts_exactly(self):
        rows = [(f"d{i}", "w", f"x {TOKEN}", {}) for i in range(5)]
        read = Conn(**{SHARED: rows})
        read.fail_on_read = 2
        write = Conn(**{SHARED: rows})

        def interrupt(table, did):
            if did == "d4":
                raise KeyboardInterrupt

        write.on_update = interrupt
        for conn, raises in ((read, None), (write, KeyboardInterrupt)):
            with self.subTest(raises=raises), mock.patch.object(psec, "PAGE", 3):
                _rc, out = self.run_cli(conn, *COMMIT, raises=raises)
                self.assertIn("STOPPED early", out)
                self.assertIn("redacted 3 failed 0", out)
                self.assertEqual("in the page being written: 2" in out, raises is not None)
                self.assertEqual("in the page being written" in out, raises is not None)
                done = [i for i, r in conn.data[SHARED].items() if TOKEN not in r[1]]
                self.assertEqual(done, ["d0", "d1", "d2"])


class PartRedactedSplit(Case):
    """What the old per-table writer could leave: one table's chunks done, the other table's raw."""

    DONE = "a [redacted token sha256:0a1b2c3d]"

    def test_the_skip_does_not_hide_a_split_one_table_of_which_is_done(self):
        for scope in SCOPES:
            for done in (self.DONE, "a [redacted code]"):  # it ran without --skip-kind: a code-only split too
                with self.subTest(scope=scope, done=done):
                    conn = Conn(**{SHARED: [chunk("p", 0, 2, done)], PRIVATE: [chunk("p", 1, 2, f"b {PIN}")]})
                    rc, out = self.run_cli(conn, *scope, "--skip-kind", "code", "--commit")
                    self.assertEqual(rc, 0)
                    self.assertIn("part-redacted×1", out)
                    self.assertIn("skipped (only code): 0", out)
                    self.assertEqual(conn.doc(PRIVATE, "p_c1"), "b [redacted code]")

    def test_other_code_only_splits_are_still_skipped(self):
        cases = {
            "one table was always one transaction": {
                SHARED: [chunk("p", 0, 2, self.DONE), chunk("p", 1, 2, f"b {PIN}")]
            },
            "nothing in the other table was redacted": {
                SHARED: [chunk("p", 0, 2, "plain")], PRIVATE: [chunk("p", 1, 2, f"b {PIN}")]
            },
            "both tables still gain": {
                SHARED: [chunk("p", 0, 2, f"{self.DONE} then {PIN}")], PRIVATE: [chunk("p", 1, 2, f"b {PIN}")]
            },
        }
        for why, tables in cases.items():
            with self.subTest(why):
                conn = Conn(**tables)
                before = copy.deepcopy(conn.data)
                _rc, out = self.run_cli(conn, *COMMIT)
                self.assertNotIn("part-redacted", out)
                self.assertRegex(out, r"skipped \(only code\): [12]\n")
                self.assertEqual(conn.data, before)

    def test_a_failed_split_seen_again_on_a_later_page_is_not_written_in_part(self):
        conn = Conn(**{SHARED: [chunk("p", 0, 2, f"a {TOKEN}"), chunk("p", 1, 2, "plain")]})

        def both_chunks_change_meanwhile(docs):
            conn.data[SHARED]["p_c0"][3] = 9
            conn.data[SHARED]["p_c1"][1:] = [f"b {TOKEN}", conn.data[SHARED]["p_c1"][2], 9]
            self.embed = lambda docs: [[0.0] for _ in docs]
            return [[0.0] for _ in docs]

        self.embed = both_chunks_change_meanwhile
        with mock.patch.object(psec, "PAGE", 1):
            rc, out = self.run_cli(conn, *COMMIT)
        self.assertEqual(rc, 1)
        self.assertIn("redacted 0 failed 1", out)
        self.assertEqual(conn.doc(SHARED, "p_c1"), f"b {TOKEN}")


class CodeOnlyCount(Case):
    def test_code_only_is_counted_without_the_skip_flag(self):
        for scope in SCOPES:
            with self.subTest(scope=scope):
                conn = Conn(**{SHARED: [("m1", "money", f"x {PIN}", {}), ("m2", "money", f"x {TOKEN}", {})]})
                _rc, out = self.run_cli(conn, *scope, "--full-wing", "money")
                self.assertIn("full-wing rows: 2 would change (of which code-only 1)", out)
                self.assertNotIn("skipped", out)

    def test_without_the_skip_flag_a_code_only_row_is_kept(self):
        for scope in SCOPES:
            with self.subTest(scope=scope):
                conn = Conn(**{SHARED: [("d1", "w", f"x {PIN}", {})]})
                rc, out = self.run_cli(conn, *scope, "--full-wing", "money", "--commit")
                self.assertEqual(rc, 0)
                self.assertIn("redacted 1 failed 0", out)
                self.assertEqual(conn.doc(SHARED, "d1"), "x [redacted code]")


if __name__ == "__main__":
    unittest.main()
