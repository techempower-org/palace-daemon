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


class FullRedactValue(unittest.TestCase):
    def test_every_string_at_any_depth_and_every_key_is_redacted(self):
        meta = {
            "aaak_source": f"line with {NEEDLE}",
            "nested": {"list": ["ok", f"x{NEEDLE}y"], f"k{NEEDLE}": 1},
            "n": 3,
        }
        out, n = psec.full_redact_value(meta, fake_redact)
        self.assertEqual(n, 3)
        self.assertEqual(out["aaak_source"], "line with [redacted fake]")
        self.assertEqual(out["nested"]["list"], ["ok", "x[redacted fake]y"])
        self.assertIn("k[redacted fake]", out["nested"])
        self.assertEqual(out["n"], 3)
        self.assertNotIn(NEEDLE, repr(out))

    def test_the_two_exempt_shapes_stay_and_any_other_value_in_them_is_redacted(self):
        h = "a" * 64

        def r(text):  # a redactor that would change a hash and a path if asked
            return "[redacted fake]" if text in (h, "/home/x/notes.md", f"not a path {NEEDLE}") else text

        out, n = psec.full_redact_value({"content_hash": h, "source_file": "/home/x/notes.md"}, r)
        self.assertEqual((out, n), ({"content_hash": h, "source_file": "/home/x/notes.md"}, 0))
        out, n = psec.full_redact_value({"source_file": f"not a path {NEEDLE}"}, r)
        self.assertEqual((out["source_file"], n), ("[redacted fake]", 1))

    def test_a_redacted_key_that_collides_keeps_both(self):
        out, _n = psec.full_redact_value({NEEDLE: 1, "[redacted fake]": 2}, fake_redact)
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
        out, n = psec.full_redact_value(text, psec.full_redactor())
        self.assertNotIn("4821", out)
        self.assertEqual(n, 1)
        self.assertTrue(hasattr(R, "redact"))


if __name__ == "__main__":
    unittest.main()
