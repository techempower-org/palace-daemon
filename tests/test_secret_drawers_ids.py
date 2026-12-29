"""CHECK palace-secret-drawers also writes which drawers it means: ids only (Flow da60fb92).

The line names wings, kinds and counts but no drawer, so every fail needed a hand probe to find its drawers, and a
run that left split-drawer boundaries "ambiguous" had the step "redact those drawers whole" with no ids. Each run
now replaces ``palace-secret-drawers.ids`` beside the line in the checks state dir: one tab-separated line per
drawer and reason (raw, older, straddle, ambiguous, unscanned) with the table, the drawer id (a split drawer's
parent id), the wing and the kinds. Never drawer text, a fragment, an offset into text or a hash. The file is
0600 from its creation, never chmod-ed after, and replaced whole (written aside, then renamed).

Everything runs on a stub redactor and a stub psycopg: no database.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import importlib.util
import io
import os
import re
import shutil
import stat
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

# Planted in drawer text: none of it may reach the ids file.
CANARY = "CANARYSECRETZ"
LOADED = dt.datetime(2026, 11, 14, 16, 0, tzinfo=dt.timezone.utc)
NEW = "2026-11-14T17:00:00Z"  # after LOADED
OLD = "2026-11-14T15:00:00Z"  # before LOADED

# An ambiguous run (test_palace_checks: placements that repeats make uncertain): source ``xaaaay``.
_AMBIGUOUS = {"xaaaay": "x[redacted aws]a[redacted aws]y", "xaa": "x[redacted aws]a", "aay": "a[redacted aws]y"}


def stub(doc):
    """Redacts the canary only when it is whole, so a canary cut by a chunk split is a straddle."""
    return _AMBIGUOUS.get(doc, doc.replace(CANARY, "[redacted litellm]"))


def ids_of(entries, reason):
    return [e for e in entries if e[0] == reason]


class IdsFromTheScans(unittest.TestCase):
    """The scans hand back each drawer they count, by the ref its row carries."""

    def test_a_raw_hit_names_its_table_and_drawer(self):
        rows = [
            ("w1", NEW, f"text with {CANARY} in it", None, ("mempalace_drawers", "drawer_w1_a")),
            ("w1", NEW, "clean text", None, ("mempalace_drawers", "drawer_w1_clean")),
            ("w2", OLD, f"older {CANARY}", None, ("mempalace_private_drawers", "drawer_w2_b")),
        ]
        ids: list = []
        raw, older, _u, n = sd.scan_window(rows, stub, LOADED, ids=ids)
        assert n == 3 and raw == {("w1", "litellm"): 1} and older == {("w2", "litellm"): 1}
        assert ids_of(ids, "raw") == [("raw", "mempalace_drawers", "drawer_w1_a", "w1", "litellm")]
        assert ids_of(ids, "older") == [("older", "mempalace_private_drawers", "drawer_w2_b", "w2", "litellm")]
        assert not [e for e in ids if "drawer_w1_clean" in e], "a clean drawer is not listed"

    def test_a_drawer_whose_metadata_was_not_scanned_in_full_is_listed(self):
        deep: dict = {}
        node = deep
        for _ in range(sd._META_DEPTH + 2):
            node["x"] = {}
            node = node["x"]
        ids: list = []
        sd.scan_window([("w3", NEW, "clean", deep, ("mempalace_drawers", "drawer_w3_deep"))], stub, LOADED, ids=ids)
        assert ids == [("unscanned", "mempalace_drawers", "drawer_w3_deep", "w3", "other_metadata")]

    def test_rows_without_a_ref_still_scan(self):
        raw = sd.scan_window([("w1", NEW, f"a {CANARY}")], stub, LOADED, ids=[])[0]
        assert raw == {("w1", "litellm"): 1}

    def test_each_field_is_one_plain_field(self):
        """A missing table or id is ``-``; no field can break a line or a column."""
        text = sd.ids_text([("raw", None, None, "w", "a\tb\nc"), ("older", "t", "x y", "w", "k")], "test")
        body = [ln for ln in text.splitlines() if not ln.startswith("#")]
        assert body == ["raw\t-\t-\tw\ta?b?c", "older\tt\t?\tw\tk"], body

    def test_a_straddle_and_an_ambiguous_run_name_their_parent_ids(self):
        rows = [
            ("p1", 0, "w1", NEW, "clean text then CANARYSE", "mempalace_drawers"),
            ("p1", 1, "w1", NEW, "CRETZ and more", "mempalace_private_drawers"),
            ("p2", 0, "w2", NEW, "xaa", "mempalace_drawers"),
            ("p2", 1, "w2", NEW, "aay", "mempalace_drawers"),
            ("p3", 0, "w3", NEW, "clean one", "mempalace_drawers"),
            ("p3", 1, "w3", NEW, "clean two", "mempalace_drawers"),
        ]
        raw, older, ids = collections.Counter(), collections.Counter(), []
        split = sd.scan_split_drawers(rows, stub, LOADED, raw, older, ids=ids)
        assert raw == {("w1", "straddle.litellm"): 1} and split[2] == {"ambiguous": 1}
        assert ids_of(ids, "straddle") == [
            ("straddle", "mempalace_drawers+mempalace_private_drawers", "p1", "w1", "litellm")
        ]
        assert ids_of(ids, "ambiguous") == [("ambiguous", "mempalace_drawers", "p2", "w2", "-")]
        assert not [e for e in ids if "p3" in e]

    def test_an_id_or_wing_that_is_not_a_plain_name_is_not_written_as_it_is(self):
        """An id that is not a plain name is not written at all; a wing is written as the line writes it."""
        rows = [("w\tx", NEW, f"a {CANARY}", None, ("mempalace_drawers", f"id\n{CANARY} text"))]
        ids: list = []
        sd.scan_window(rows, stub, LOADED, ids=ids)
        text = sd.ids_text(ids, "test")
        body = [ln for ln in text.splitlines() if not ln.startswith("#")]
        assert CANARY not in text and body == ["raw\tmempalace_drawers\t?\tw?x\tlitellm"], text


class IdsFile(unittest.TestCase):
    """The whole check, through a stub psycopg: the ids file beside the line."""

    def setUp(self):
        try:
            from mempalace import redact as redact_mod
        except ImportError:
            self.skipTest("mempalace not importable")
        self.redact_mod = redact_mod
        self.tmp = Path(tempfile.mkdtemp(prefix="secret-drawers-ids."))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sql: list[str] = []

    def run_check(self, window_rows=(), split_rows=(), fail=False, dsn_text="MEMPALACE_POSTGRES_DSN=postgresql://u@h/db\n",
                  no_pg=False):
        """main() over ``window_rows`` (wing, filed_at, document, id) of mempalace_drawers and ``split_rows``
        (parent, index, wing, filed_at, document, table). Returns the saved line."""
        sqls = self.sql

        class Cur:
            def __init__(self, name=None):
                self.name, self.rows, self.itersize = name, [], 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def fetchall(self):
                return self.rows

            def execute(self, sql, params=None):
                sqls.append(sql)
                if fail:
                    raise RuntimeError("stub query failed")
                if "parent_drawer_id" in sql:
                    self.rows = [r[:5] + (False, r[5]) for r in split_rows]
                elif "mempalace_private_drawers" in sql or not self.name:
                    self.rows = []
                elif "document" in sql:
                    self.rows = [(w, f, d, None, False, i) for w, f, d, i in window_rows]
                else:
                    self.rows = [(w, f) for w, f, _d, _i in window_rows]
                return self

            def __iter__(self):
                return iter(self.rows)

        class Conn:
            read_only = False

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                return Cur().execute(sql, params)

            def cursor(self, name=None):
                return Cur(name)

        fake_pg = type(sys)("psycopg")
        fake_pg.connect = lambda *a, **k: Conn()
        dsn = self.tmp / "env"
        dsn.write_text(dsn_text)
        chmods: list = []
        real_chmod, real_fchmod = os.chmod, os.fchmod

        def chmod(path, *a, **k):
            chmods.append(str(path))
            return real_chmod(path, *a, **k)

        def fchmod(fd, *a, **k):
            chmods.append(os.readlink(f"/proc/self/fd/{fd}"))
            return real_fchmod(fd, *a, **k)

        old_umask = os.umask(0)  # a mode set at creation must not lean on the caller's umask
        try:
            with (
                mock.patch.dict(sys.modules, {"psycopg": None if no_pg else fake_pg}),  # None: ImportError
                mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(self.tmp / "state"),
                                             "PALACE_CHECKS_DSN_FILE": str(dsn)}),
                mock.patch.object(sd, "daemon_start", lambda: None),
                mock.patch.object(sd, "daemon_redact_sha", lambda: None),  # never the host's daemon
                mock.patch.object(sd, "PROCESS_STARTED", time.monotonic()),
                mock.patch.object(sd, "WORKERS", 1),
                mock.patch.object(self.redact_mod, "redact", stub),
                mock.patch.object(os, "chmod", chmod),
                mock.patch.object(os, "fchmod", fchmod),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                assert sd.main() == 0
        finally:
            os.umask(old_umask)
        self.chmods = [p for p in chmods if p.endswith(".ids") or ".ids." in p]
        return (self.tmp / "state" / "palace-secret-drawers.line").read_text(encoding="utf-8")

    @property
    def ids_path(self) -> Path:
        return self.tmp / "state" / "palace-secret-drawers.ids"

    def ids_lines(self) -> list[list[str]]:
        return [ln.split("\t") for ln in self.ids_path.read_text().splitlines() if not ln.startswith("#")]

    def hits(self):
        now = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        window = [("w1", now, f"text with {CANARY} in it", "drawer_w1_a"), ("w1", now, "clean", "drawer_w1_c")]
        split = [
            ("p1", 0, "w2", now, "clean text then CANARYSE", "mempalace_drawers"),
            ("p1", 1, "w2", now, "CRETZ and more", "mempalace_drawers"),
            ("p2", 0, "w3", now, "xaa", "mempalace_private_drawers"),
            ("p2", 1, "w3", now, "aay", "mempalace_private_drawers"),
        ]
        return window, split

    def test_ids_for_a_raw_hit_a_straddle_and_an_ambiguous_run_and_no_text(self):
        window, split = self.hits()
        line = self.run_check(window, split)
        assert line.startswith("CHECK palace-secret-drawers fail"), line
        got = self.ids_lines()
        assert ["raw", "mempalace_drawers", "drawer_w1_a", "w1", "litellm"] in got, got
        assert ["straddle", "mempalace_drawers", "p1", "w2", "litellm"] in got, got
        assert ["ambiguous", "mempalace_private_drawers", "p2", "w3", "-"] in got, got
        assert len(got) == 3, got
        text = self.ids_path.read_text()
        for fragment in (CANARY, "CANARY", "CRETZ", "SECRET", "xaa", "aay", "clean", "redacted"):
            assert fragment not in text, fragment
        assert not re.search(r"[0-9a-f]{8}", text), "no hash"

    def test_the_queries_fetch_the_ids(self):
        window, split = self.hits()
        self.run_check(window, split)
        window_sql = [s for s in self.sql if "document" in s and "octet_length" in s]
        assert window_sql and all(re.search(r",\s*id\s+from ", s) for s in window_sql), window_sql
        split_sql = [s for s in self.sql if "parent_drawer_id" in s]
        assert split_sql and all(f"'{t}'" in split_sql[0] for t in sd.TABLES), split_sql

    def test_the_file_is_0600_from_creation_and_never_chmodded(self):
        window, split = self.hits()
        self.run_check(window, split)
        assert stat.S_IMODE(self.ids_path.stat().st_mode) == 0o600
        assert self.chmods == [], self.chmods
        assert not list(self.ids_path.parent.glob("*.ids.*")), "no temp file is left beside it"

    def test_each_run_replaces_the_file(self):
        window, split = self.hits()
        self.run_check(window, split)
        assert self.ids_lines()
        before = self.ids_path.stat().st_ino
        self.run_check([], [])
        assert self.ids_lines() == [], "a clean run leaves no ids from the run before"
        assert self.ids_path.stat().st_ino != before, "written aside and renamed, not rewritten in place"

    def test_a_failed_run_leaves_no_stale_ids(self):
        window, split = self.hits()
        self.run_check(window, split)
        line = self.run_check(fail=True)
        assert "query failed" in line
        assert self.ids_lines() == []
        assert "query failed" in self.ids_path.read_text()
        self.run_check(window, split)
        line = self.run_check(dsn_text="")
        assert "no MEMPALACE_POSTGRES_DSN" in line and self.ids_lines() == [], "a run with no DSN replaces it too"
        self.run_check(window, split)
        line = self.run_check(no_pg=True)
        assert "cannot import psycopg" in line and self.ids_lines() == [], "a run that cannot import replaces it too"

    def test_an_ids_file_that_cannot_be_written_is_said_on_the_line(self):
        self.ids_path.mkdir(parents=True)  # a directory where the file goes: the rename fails
        window, split = self.hits()
        line = self.run_check(window, split)
        assert "[ids not saved: " in line, line
        assert not list(self.ids_path.parent.glob("*.ids.*")), "a save that failed leaves no temp file"

    def test_a_link_at_the_temp_name_is_never_written_through(self):
        """The temp name is removed before it is opened; one put back in between (here: the removal does nothing)
        makes the save fail, and the file the link names is untouched."""
        target = self.tmp / "target"
        target.write_text("kept\n")
        state = self.tmp / "state"
        state.mkdir()
        (state / f"palace-secret-drawers.ids.{os.getpid()}.tmp").symlink_to(target)
        window, split = self.hits()
        with mock.patch.object(Path, "unlink", lambda self, missing_ok=False: None):
            line = self.run_check(window, split)
        assert "[ids not saved: " in line, line
        assert target.read_text() == "kept\n"

    def test_a_temp_file_a_crash_left_does_not_stop_the_save(self):
        state = self.tmp / "state"
        state.mkdir()
        (state / f"palace-secret-drawers.ids.{os.getpid()}.tmp").write_text("left by a crash\n")
        window, split = self.hits()
        line = self.run_check(window, split)
        assert "[ids not saved" not in line, line
        assert self.ids_lines() and not list(state.glob("*.ids.*")), "saved, and the old temp is gone"

    def test_the_split_query_carries_the_table_to_the_rows(self):
        window, split = self.hits()
        self.run_check(window, split)
        q = [s for s in self.sql if "parent_drawer_id" in s][0]
        assert q.startswith("select p, i, wing, f, case when big then null else document end, big, t from ("), q
        assert "> %s big, t from (" in q, q
        for t in sd.TABLES:
            assert f"select metadata, wing, document, '{t}' t from {t} " in q, q


if __name__ == "__main__":
    unittest.main()
