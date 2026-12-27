"""palace_secrets --refile: drawers re-filed under the full redact() (PIN pass included), Flow da26f153.

The mechanics are tested with a fake redactor (a fixed needle → "[redacted fake]"); one test runs the real
mempalace.redact.redact() on a PIN phrase when mempalace is importable.
"""

from __future__ import annotations

import collections
import importlib.util
import io
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"check_{name}", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


psec = _load("palace_secrets")

NEEDLE = "SECRETVALUE12"


def fake_redact(text):
    return text.replace(NEEDLE, "[redacted fake]")


def fake_metas(metas):
    """The write path's metadata redactor over the fake needle: string values at any depth, never a key."""

    def walk(v):
        if isinstance(v, str):
            return fake_redact(v)
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return [walk(x) for x in v] if isinstance(v, list) else v

    return [walk(m) for m in metas]


def setUpModule():
    # never this host's redactor (its config, a locked vault); the real one is tested in
    # test_refile_judges_metadata_like_writes.py
    patch = mock.patch.object(psec, "meta_redactor", lambda: fake_metas)
    patch.start()
    unittest.addModuleCleanup(patch.stop)


class RefileMeta(unittest.TestCase):
    def test_every_string_at_any_depth_and_every_key_is_redacted(self):
        meta = {
            "aaak_source": f"line with {NEEDLE}",
            "nested": {"list": ["ok", f"x{NEEDLE}y"], f"k{NEEDLE}": 1},
            "n": 3,
        }
        out, kinds = psec.refile_meta(meta, fake_redact)
        self.assertEqual(kinds, collections.Counter({"fake": 3}))
        self.assertEqual(out["aaak_source"], "line with [redacted fake]")
        self.assertEqual(out["nested"]["list"], ["ok", "x[redacted fake]y"])
        self.assertIn("k[redacted fake]", out["nested"])
        self.assertEqual(out["n"], 3)
        self.assertNotIn(NEEDLE, repr(out))

    def test_metadata_that_is_not_an_object_is_judged_as_one_value(self):
        self.assertEqual(psec.refile_meta(None, fake_redact), (None, collections.Counter()))
        out, kinds = psec.refile_meta([f"x {NEEDLE}"], fake_redact)
        self.assertEqual((out, kinds), (["x [redacted fake]"], collections.Counter({"fake": 1})))

    def test_a_redacted_key_that_collides_keeps_both(self):
        out, _n = psec.refile_meta({NEEDLE: 1, "[redacted fake]": 2}, fake_redact)
        self.assertEqual(sorted(out.values()), [1, 2])


class RefileSplit(unittest.TestCase):
    def test_a_needle_across_a_cut_is_hidden_in_both_chunks(self):
        docs = ["head text SECRET", "VALUE12 tail text"]
        self.assertEqual([fake_redact(d) for d in docs], docs)  # each chunk alone hides nothing
        out = psec.refile_split(docs, fake_redact)
        self.assertEqual(out, ["head text [redacted fake]", " tail text"])
        self.assertNotIn(NEEDLE, "".join(out))

    def test_a_needle_across_three_chunks(self):
        docs = ["a SECR", "ETVAL", "UE12 b"]
        out = psec.refile_split(docs, fake_redact)
        self.assertEqual(out, ["a [redacted fake]", "", " b"])

    def test_needles_inside_chunks_are_redacted_in_place(self):
        docs = [f"x {NEEDLE} y", f"z {NEEDLE}"]
        self.assertEqual(psec.refile_split(docs, fake_redact), ["x [redacted fake] y", "z [redacted fake]"])

    def test_nothing_hidden_returns_the_chunks_unchanged(self):
        self.assertEqual(psec.refile_split(["a", "b"], fake_redact), ["a", "b"])

    def test_a_redaction_that_cannot_be_placed_is_refused(self):
        self.assertIsNone(psec.refile_split(["abc", "def"], lambda t: "something else entirely"))

    def test_a_placeholder_already_stored_stays_as_it_is(self):
        docs = ["kept [redacted fake] and SECRET", "VALUE12"]
        self.assertEqual(psec.refile_split(docs, fake_redact), ["kept [redacted fake] and [redacted fake]", ""])


def _row(did, wing, doc, meta):
    return (did, wing, doc, meta, "m1", "m2", "m3")


class JudgeRefile(unittest.TestCase):
    def test_an_unchanged_row_is_not_found(self):
        self.assertEqual(psec.judge_refile("mempalace_drawers", [_row("d1", "w", "plain", {"a": "b"})], fake_redact), [])

    def test_a_changed_row_is_shaped_for_redact_rows(self):
        found = psec.judge_refile(
            "mempalace_drawers", [_row("d1", "w", f"has {NEEDLE}", {"aaak_source": NEEDLE})], fake_redact
        )
        self.assertEqual(len(found), 1)
        table, did, wing, nd, nm, kinds, md5 = found[0]
        self.assertEqual((table, did, wing), ("mempalace_drawers", "d1", "w"))
        self.assertEqual(nd, "has [redacted fake]")
        self.assertEqual(nm, {"aaak_source": "[redacted fake]"})
        self.assertEqual(kinds, collections.Counter({"fake": 2}))
        self.assertEqual(md5, ("m1", "m2", "m3"))

    def test_split_chunks_are_judged_whole_in_chunk_order(self):
        rows = [
            _row("p_c1", "w", "VALUE12 tail", {"parent_drawer_id": "p", "chunk_index": 1, "split_total": 2}),
            _row("p_c0", "w", "head SECRET", {"parent_drawer_id": "p", "chunk_index": 0, "split_total": 2}),
        ]
        found = psec.judge_refile("mempalace_drawers", rows, fake_redact)
        self.assertEqual({f[1]: f[3] for f in found}, {"p_c0": "head [redacted fake]", "p_c1": " tail"})

    def test_an_incomplete_split_is_refused_and_counted(self):
        refused = collections.Counter()
        rows = [_row("p_c1", "w", "VALUE12", {"parent_drawer_id": "p", "chunk_index": 1, "split_total": 3})]
        self.assertEqual(psec.judge_refile("mempalace_drawers", rows, fake_redact, refused), [])
        self.assertEqual(refused, collections.Counter({"incomplete": 1}))


class RefileCli(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.state, True)
        found = [("mempalace_drawers", "d1", "money", "x", {}, collections.Counter({"code": 2}), ("a", "b", "c"))]
        self.calls = []
        patches = [
            mock.patch.dict(os.environ, {"PALACE_SECRETS_STATE_DIR": str(self.state)}),
            mock.patch.dict(sys.modules, {"psycopg": mock.MagicMock()}),
            mock.patch.object(psec, "read_var", lambda *a: "x"),
            mock.patch.object(psec, "full_redactor", lambda: fake_redact),
            mock.patch.object(psec, "refile_scope", lambda conn, args, refused, progress: (found, 5)),
            mock.patch.object(psec, "redact_rows", lambda conn, rows, bdir: self.calls.append(rows) or (len(rows), 0)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _run(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = psec.main(["--refile", "--since", "2026-12-25T20:44", *argv])
        return rc, buf.getvalue()

    def test_a_dry_run_counts_and_writes_nothing(self):
        rc, out = self._run("--wing", "money")
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [])
        self.assertIn("dry run", out)
        self.assertRegex(out, r"scanned 5 rows; 1 would change")
        self.assertIn("money: 1", out)

    def test_commit_writes_through_redact_rows(self):
        rc, out = self._run("--commit")
        self.assertEqual(rc, 0)
        self.assertEqual([r[1] for r in self.calls[0]], ["d1"])
        self.assertIn("redacted 1 failed 0", out)

    def test_an_abbreviated_option_is_refused_before_anything_is_read_or_written(self):
        # Flow e1243f38 (Oracle pd#481 r1 8129301194): argparse's allow_abbrev took --c / --com as --commit, so a
        # mistyped dry run was a real redact write. Every prefix of a long option is refused (exit 2), the
        # write-enabling one first, and nothing reaches refile_scope or redact_rows.
        scoped = []
        with mock.patch.object(psec, "refile_scope", lambda *a: scoped.append(1) or ([], 0)):
            for opt in ("--c", "--co", "--com", "--comm", "--commi", "--wi", "--ro", "--unt", "--full", "--skip"):
                extra = [opt] if opt.startswith("--c") else [opt, "money"]
                with self.subTest(opt=opt), redirect_stdout(io.StringIO()), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                    with self.assertRaises(SystemExit) as cm:
                        self._run(*extra)
                    self.assertEqual(cm.exception.code, 2)
                    self.assertIn(opt, err.getvalue())
        self.assertEqual((self.calls, scoped), ([], []))
        with self.assertRaises(SystemExit) as cm, redirect_stdout(io.StringIO()), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            psec.main(["--refile", "--sin", "2026-12-25T20:44"])
        self.assertEqual(cm.exception.code, 2)

    def test_the_output_carries_no_drawer_text(self):
        _rc, out = self._run("--commit")
        self.assertNotIn(NEEDLE, out)
        self.assertNotRegex(out, re.compile(r"\bx\b"))


class _Conn:
    """A fake connection: the window query returns ``rows``, the parent query ``chunks``."""

    def __init__(self, rows, chunks=()):
        self.rows, self.chunks, self.sql = rows, list(chunks), []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        res = mock.MagicMock()
        res.fetchall.return_value = self.chunks if "parent_drawer_id' = ANY" in sql else self.rows
        return res


class RefileScope(unittest.TestCase):
    def _args(self, **kw):
        a = mock.MagicMock(since="2026-12-25T20:44:00-08:00", until=None, wing=None, room=None)
        for k, v in kw.items():
            setattr(a, k, v)
        return a

    def test_probe_rows_and_rows_outside_the_window_are_left_out(self):
        # stamps carry their offset: a naive one is the host's local time, and CI runs in UTC
        rows = [
            ("d1", "money", f"in {NEEDLE}", {"filed_at": "2026-12-26T01:00:00-08:00"}, "a", "b", "c"),
            ("d2", psec.PROBE_WING, f"probe {NEEDLE}", {"filed_at": "2026-12-26T01:00:00-08:00"}, "a", "b", "c"),
            ("d3", "money", f"early {NEEDLE}", {"filed_at": "2026-12-25T20:00:00-08:00"}, "a", "b", "c"),
        ]
        with mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "TABLES", ("mempalace_drawers",)
        ):
            found, read = psec.refile_scope(_Conn(rows), self._args(), collections.Counter(), {})
        self.assertEqual([f[1] for f in found], ["d1"])
        self.assertEqual(read, 1)

    def test_every_chunk_of_a_split_drawer_in_the_window_is_read_whatever_its_date(self):
        meta = {"parent_drawer_id": "p", "split_total": 2}
        rows = [("p_c1", "w", "VALUE12 tail", {**meta, "chunk_index": 1, "filed_at": "2026-12-26T01:00:00-08:00"}, "a", "b", "c")]
        chunks = rows + [("p_c0", "w", "head SECRET", {**meta, "chunk_index": 0, "filed_at": "2026-12-20T01:00:00-08:00"}, "a", "b", "c")]
        conn = _Conn(rows, chunks)
        with mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "TABLES", ("mempalace_drawers",)
        ):
            found, read = psec.refile_scope(conn, self._args(), collections.Counter(), {})
        self.assertEqual({f[1]: f[3] for f in found}, {"p_c0": "head [redacted fake]", "p_c1": " tail"})
        self.assertEqual(read, 2)

    def test_wing_and_room_filters_reach_the_query(self):
        conn = _Conn([])
        with mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "TABLES", ("mempalace_drawers",)
        ):
            psec.refile_scope(conn, self._args(wing=["money"], room=["diary"]), collections.Counter(), {})
        self.assertIn("wing = ANY(%s)", conn.sql[0])
        self.assertIn("room = ANY(%s)", conn.sql[0])


class RealRedactor(unittest.TestCase):
    def test_the_full_redactor_takes_a_pin_the_strong_passes_leave(self):
        try:
            from mempalace import redact as R
        except ImportError:
            self.skipTest("mempalace not importable")
        text = "Your PIN is 4821 for the meter."
        passes, placeholder = psec.strong_passes()
        strong, _k = psec.strong_redact(text, passes, placeholder)
        if "4821" not in strong:
            self.skipTest("strong passes already take this PIN")
        out = psec.full_redactor()(text)
        self.assertNotIn("4821", out)
        self.assertTrue(hasattr(R, "redact"))


if __name__ == "__main__":
    unittest.main()


class _TableConn:
    """A fake connection holding rows per table: the window query returns the table's rows, the sibling query
    the table's rows whose parent key is asked for. ``params`` records every query's parameters."""

    def __init__(self, tables):
        self.tables, self.sql, self.params = tables, [], []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.params.append(params)
        table = next(t for t in self.tables if f"FROM {t} " in sql or sql.endswith(f"FROM {t}"))
        rows = self.tables[table]
        res = mock.MagicMock()
        if "parent_drawer_id' = ANY" in sql:
            asked = set(params[0]) | set(params[1] if len(params) > 1 else ())
            rows = [r for r in rows if (r[3].get("parent_drawer_id") or r[3].get("parent_entry_id")) in asked]
        res.fetchall.return_value = rows
        return res


def _m(**kw):
    return {"filed_at": "2026-12-26T01:00:00-08:00", **kw}


class RefileCodeRabbit457(unittest.TestCase):
    """CodeRabbit on pd#457 (4590d41e): split format, splits across tables, link keys, the SQL cutoff, wing
    labels, ambiguous placement and an exception's text."""

    def _scope(self, tables, **kw):
        args = mock.MagicMock(since="2026-12-25T20:44:00-08:00", until=None, wing=None, room=None)
        for k, v in kw.items():
            setattr(args, k, v)
        refused = collections.Counter()
        conn = _TableConn(tables)
        with mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "TABLES", tuple(tables)
        ):
            found, read = psec.refile_scope(conn, args, refused, {})
        return found, read, refused, conn

    def test_a_split_without_split_total_is_refused_by_its_own_count(self):
        refused = collections.Counter()
        rows = [
            _row("p_c0", "w", "head SECRET", {"parent_drawer_id": "p", "chunk_index": 0}),
            _row("p_c1", "w", "VALUE12 tail", {"parent_drawer_id": "p", "chunk_index": 1}),
        ]
        self.assertEqual(psec.judge_refile("mempalace_drawers", rows, fake_redact, refused), [])
        self.assertEqual(refused, collections.Counter({"no split_total": 1}))

    def test_parent_entry_id_chunks_are_judged_as_one_split(self):
        rows = [
            _row("e_c0", "w", "head SECRET", {"parent_entry_id": "e", "chunk_index": 0, "split_total": 2}),
            _row("e_c1", "w", "VALUE12 tail", {"parent_entry_id": "e", "chunk_index": 1, "split_total": 2}),
        ]
        found = psec.judge_refile("mempalace_drawers", rows, fake_redact)
        self.assertEqual({f[1]: f[3] for f in found}, {"e_c0": "head [redacted fake]", "e_c1": " tail"})

    def test_a_split_across_two_tables_is_judged_whole_and_each_row_keeps_its_table(self):
        meta = {"parent_drawer_id": "p", "split_total": 2}
        found, read, refused, _conn = self._scope(
            {
                "mempalace_drawers": [_row("p_c0", "w", "head SECRET", _m(**meta, chunk_index=0))],
                "mempalace_private_drawers": [_row("p_c1", "w", "VALUE12 tail", _m(**meta, chunk_index=1))],
            }
        )
        self.assertEqual(refused, collections.Counter())
        self.assertEqual(
            {(f[0], f[1]): f[3] for f in found},
            {("mempalace_drawers", "p_c0"): "head [redacted fake]", ("mempalace_private_drawers", "p_c1"): " tail"},
        )
        self.assertEqual(read, 2)

    def test_a_sibling_in_the_other_table_is_fetched_whatever_its_date(self):
        meta = {"parent_drawer_id": "p", "split_total": 2}
        old = {**meta, "chunk_index": 1, "filed_at": "2026-12-01T01:00:00-08:00"}
        found, _read, refused, _conn = self._scope(
            {
                "mempalace_drawers": [_row("p_c0", "w", "head SECRET", _m(**meta, chunk_index=0))],
                "mempalace_private_drawers": [_row("p_c1", "w", "VALUE12 tail", old)],
            }
        )
        self.assertEqual(refused, collections.Counter())
        self.assertEqual({f[1] for f in found}, {"p_c0", "p_c1"})

    def test_a_row_whose_source_file_would_change_is_refused_never_written(self):
        refused = collections.Counter()
        rows = [_row("d1", "w", f"has {NEEDLE}", {"source_file": f"/a dir/{NEEDLE}.md"})]
        self.assertEqual(psec.judge_refile("mempalace_drawers", rows, fake_redact, refused), [])
        self.assertEqual(refused, collections.Counter({"link": 1}))

    def test_a_split_with_a_chunk_whose_source_file_would_change_is_refused_whole(self):
        refused = collections.Counter()
        meta = {"parent_drawer_id": "p", "split_total": 2, "source_file": f"/x y/{NEEDLE}"}
        rows = [
            _row("p_c0", "w", "head SECRET", {**meta, "chunk_index": 0}),
            _row("p_c1", "w", "VALUE12 tail", {**meta, "chunk_index": 1}),
        ]
        self.assertEqual(psec.judge_refile("mempalace_drawers", rows, fake_redact, refused), [])
        self.assertEqual(refused, collections.Counter({"link": 1}))

    def test_the_sql_cutoff_admits_every_naive_local_stamp_the_exact_compare_admits(self):
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        try:
            since = "2026-12-26T00:00:00+14:00"  # 2026-12-25T02:00 in Los Angeles
            _found, _read, _refused, conn = self._scope({"mempalace_drawers": []}, since=since)
            local = psec._when(since).astimezone().strftime("%Y-%m-%dT%H:%M")
            self.assertLessEqual(conn.params[0][0], local)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_an_ambiguous_placement_is_refused_never_widened(self):
        # periodic text: "aaaab" redacted to "a[P]a[P]" places each placeholder at one of two spots
        # (secret_drawers._place: certain (1, 2) / possible (1, 3), certain (4, 5) / possible (3, 5)), so a widened
        # deletion could take an "a" no redaction matched
        def r(text):
            return "a[redacted fake]a[redacted fake]" if text == "aaaab" else text

        self.assertIsNone(psec.refile_split(["aaa", "ab"], r))

    def test_a_credential_shaped_wing_is_masked_in_the_output(self):
        wing = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        found = [("mempalace_drawers", "d1", wing, "x", {}, collections.Counter({"code": 1}), ("a", "b", "c"))]
        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"psycopg": mock.MagicMock()}), mock.patch.object(
            psec, "read_var", lambda *a: "x"
        ), mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "refile_scope", lambda conn, args, refused, progress: (found, 1)
        ), redirect_stdout(buf):
            psec.main(["--refile", "--since", "2026-12-25T20:44"])
        self.assertNotIn(wing, buf.getvalue())
        self.assertIn("<wing name holds a secret shape>", buf.getvalue())

    def test_an_exception_prints_its_class_name_only(self):
        def boom(conn, args, refused, progress):
            raise RuntimeError(f"text {NEEDLE} in a message")

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(sys.modules, {"psycopg": mock.MagicMock()}), mock.patch.object(
            psec, "read_var", lambda *a: "x"
        ), mock.patch.object(psec, "full_redactor", lambda: fake_redact), mock.patch.object(
            psec, "refile_scope", boom
        ), redirect_stdout(out), mock.patch.object(sys, "stderr", err):
            rc = psec.main(["--refile", "--since", "2026-12-25T20:44"])
        self.assertEqual(rc, 2)
        self.assertIn("RuntimeError", out.getvalue())
        self.assertNotIn(NEEDLE, out.getvalue() + err.getvalue())
