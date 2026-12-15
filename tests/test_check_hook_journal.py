"""CHECK palace-hook-journal (Flow c031d026): fake journals built at run time, no real host read.

Plain unittest (CI runs `python -m unittest discover`, with no pytest installed)."""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "checks"))
import hook_journal as hj  # noqa: E402

NOW = 2_000_000_000.0
AS_ROOT = os.geteuid() == 0


def _pending(home: Path) -> Path:
    d = home / ".mempalace" / "hook_state" / "pending"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _journal(home: Path, files: dict) -> None:
    d = _pending(home)
    for name, (n_lines, age_h) in files.items():
        p = d / name
        p.write_text("".join(f'{{"transcript_path": "/secret/path/{i}.jsonl"}}\n' for i in range(n_lines)))
        t = NOW - age_h * 3600
        os.utime(p, (t, t))


def _run_remote(home: Path, py: str = sys.executable) -> subprocess.CompletedProcess:
    return subprocess.run([py, "-I", "-"], input=hj.REMOTE, capture_output=True, text=True,
                          env={**os.environ, "HOME": str(home)}, check=False)


class _Home(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="hook-journal-check-"))

    def tearDown(self):
        for p in [self.home, *self.home.rglob("*")]:  # undo any chmod 0 so the tree can go
            with contextlib.suppress(OSError):
                if p.is_dir() and not p.is_symlink():
                    p.chmod(0o700)
        shutil.rmtree(self.home, ignore_errors=True)

    def counts(self, py: str = sys.executable):
        r = _run_remote(self.home, py)
        m = hj._REPLY.match(r.stdout.strip())
        self.assertTrue(m and r.returncode == 0, (r.returncode, r.stdout, r.stderr[-300:]))
        return tuple(int(x) for x in m.groups())


class Readers(_Home):
    def test_empty_or_missing_journal_reads_zero(self):
        self.assertEqual(hj.read_local(self.home), (0, 0, 0, 0))
        _pending(self.home)
        self.assertEqual(hj.read_local(self.home), (0, 0, 0, 0))

    def test_local_counts_files_entries_and_oldest(self):
        _journal(self.home, {"2026-12-01.jsonl": (3, 48), "2026-12-14.jsonl": (2, 1), "notes.txt": (9, 99)})
        files, entries, size, oldest = hj.read_local(self.home)
        self.assertEqual((files, entries), (2, 5))
        self.assertGreater(size, 0)
        self.assertEqual(oldest, int(NOW - 48 * 3600))

    def test_the_remote_script_prints_one_line_of_counts(self):
        _journal(self.home, {"2026-12-01.jsonl": (3, 48), "2026-12-14.jsonl": (2, 1)})
        files, entries, size, oldest = self.counts()
        self.assertEqual((files, entries, oldest), (2, 5, int(NOW - 48 * 3600)))
        r = _run_remote(self.home / "none")
        self.assertEqual(r.stdout.strip(), "0 0 0 0")

    def test_an_empty_journal_file_reads_as_zero_entries(self):
        # xreview #395 r1.6: the old shell counter broke on an empty file and called the host unreadable
        (_pending(self.home) / "2026-12-14.jsonl").write_text("")
        self.assertEqual(self.counts()[:2], (1, 0))

    def test_age_is_the_oldest_entrys_own_ts_not_the_files_mtime(self):
        # xreview #395 r1.5: a drain gives a still-failed entry back to a file whose mtime is then fresh
        p = _pending(self.home) / "2026-12-14.jsonl"
        p.write_text('{"transcript_path": "/x", "ts": "2026-10-02T09:24:04"}\n{"transcript_path": "/y"}\n')
        os.utime(p, (NOW, NOW))  # just rewritten
        want = int(datetime.fromisoformat("2026-10-02T09:24:04").astimezone().timestamp())
        self.assertEqual(self.counts()[3], want)
        self.assertEqual(hj.assess({"local": self.counts()}, NOW)[0], "warn")

    def test_a_crashed_drains_aside_file_is_counted(self):
        (_pending(self.home) / "2026-12-13.jsonl.draining").write_text(
            '{"transcript_path": "/x", "ts": "2026-12-13T01:00:00"}\n')
        self.assertEqual(self.counts()[:2], (1, 1))

    def test_a_symlinked_journal_file_is_never_followed(self):
        d = _pending(self.home)
        target = self.home / "elsewhere.jsonl"
        target.write_text('{"transcript_path": "/x"}\n{"transcript_path": "/y"}\n')
        (d / "2026-12-14.jsonl").symlink_to(target)
        self.assertEqual(hj.read_local(self.home), (0, 0, 0, 0))

    @unittest.skipIf(AS_ROOT, "root reads a 0000 file")
    def test_an_unreadable_journal_file_is_an_unreadable_host_not_an_empty_one(self):
        # xreview #395 r2.5: skipping it would print 0 0 0 0 and read as healthy
        p = _pending(self.home) / "2026-12-14.jsonl"
        p.write_text('{"transcript_path": "/x", "ts": "2026-10-02T09:24:04"}\n')
        p.chmod(0)
        try:
            self.assertIsNone(hj.read_local(self.home))
            self.assertEqual(hj.assess({"local": hj.read_local(self.home)}, NOW),
                             ("warn", "could not read the journal on local · no host read"))
        finally:
            p.chmod(0o600)

    @unittest.skipIf(AS_ROOT, "root lists a 0000 directory")
    def test_a_journal_directory_that_cannot_be_listed_is_an_unreadable_host(self):
        # xreview #395 r3.3: glob finds nothing in a directory it cannot list, which read as an empty journal
        d = _pending(self.home)
        (d / "2026-12-14.jsonl").write_text('{"transcript_path": "/x"}\n')
        d.chmod(0)
        try:
            self.assertIsNone(hj.read_local(self.home))
        finally:
            d.chmod(0o700)

    @unittest.skipIf(AS_ROOT, "root passes a 0000 ancestor")
    def test_an_inaccessible_ancestor_is_an_unreadable_host_not_an_empty_one(self):
        # xreview #395 r4.2: Path.exists() swallows the PermissionError on newer Pythons and read this as no journal.
        # The reader also runs as `python3 -I -` on each lane host, whose python3 may be newer than this one: run it
        # under every python3 here (this interpreter and the system's) and require the failure exit under each.
        hs = self.home / ".mempalace" / "hook_state"
        (_pending(self.home) / "2026-12-14.jsonl").write_text('{"transcript_path": "/x"}\n')
        hs.chmod(0)
        try:
            self.assertIsNone(hj.read_local(self.home))
            for py in sorted({sys.executable, shutil.which("python3") or sys.executable}):
                r = _run_remote(self.home, py)
                self.assertEqual((r.returncode, r.stdout.strip()), (3, ""), py)
        finally:
            hs.chmod(0o700)

    def test_a_bad_host_name_is_never_passed_to_ssh(self):
        called = []
        with patch.object(hj.subprocess, "run", side_effect=lambda *a, **k: called.append(a)):
            self.assertIsNone(hj.read_remote("-oProxyCommand=x"))
            self.assertIsNone(hj.read_remote("a b"))
        self.assertEqual(called, [])


class Assess(unittest.TestCase):
    def test_ok_when_nothing_is_older_than_the_limit(self):
        state, fact = hj.assess({"local": (1, 4, 100, int(NOW - 2 * 3600)), "lane-a": (0, 0, 0, 0)}, NOW)
        self.assertEqual(state, "ok")
        self.assertIn("local 4 in 1 file(s), oldest 2 h", fact)
        self.assertIn("lane-a 0", fact)

    def test_warn_when_a_journal_is_stuck_past_the_limit(self):
        state, fact = hj.assess({"local": (24, 2873, 9_000_000, int(NOW - 73 * 24 * 3600))}, NOW)
        self.assertEqual(state, "warn")
        for s in ("not drained", "2873 entries", "73.0 d"):
            self.assertIn(s, fact)

    def test_the_limit_is_strict_at_24_h(self):
        self.assertEqual(hj.assess({"local": (1, 1, 10, int(NOW - 23.9 * 3600))}, NOW)[0], "ok")
        self.assertEqual(hj.assess({"local": (1, 1, 10, int(NOW - 24.1 * 3600))}, NOW)[0], "warn")

    def test_warn_when_a_host_cannot_be_read(self):
        state, fact = hj.assess({"local": (0, 0, 0, 0), "lane-b": None}, NOW)
        self.assertEqual(state, "warn")
        self.assertIn("could not read the journal on lane-b", fact)

    def test_a_stuck_journal_outranks_an_unread_host(self):
        state, fact = hj.assess({"lane-b": None, "local": (1, 9, 10, int(NOW - 50 * 3600))}, NOW)
        self.assertEqual(state, "warn")
        self.assertTrue(fact.startswith("journaled saves not drained"))


class Body(_Home):
    def run_body(self, env: dict) -> str:
        out = io.StringIO()
        with patch.dict(os.environ, env, clear=False), patch.object(hj.Path, "home", staticmethod(lambda: self.home)), \
                patch.object(hj.time, "time", return_value=NOW), contextlib.redirect_stdout(out):
            hj.body()
        return out.getvalue()

    def test_no_path_or_line_reaches_the_check_line(self):
        _journal(self.home, {"2026-10-02.jsonl": (2, 1700)})
        out = self.run_body({"PALACE_HOOK_JOURNAL_HOSTS": "local", "PALACE_CHECKS_DIR": str(self.home / "lines")})
        self.assertTrue(out.startswith("CHECK palace-hook-journal warn"), out)
        self.assertNotIn("/secret/path", out)
        self.assertEqual((self.home / "lines" / "palace-hook-journal.line").read_text().strip(), out.strip())

    def test_missing_setting_fails(self):
        env = {"PALACE_CHECKS_DIR": str(self.home)}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PALACE_HOOK_JOURNAL_HOSTS", None)
            out = self.run_body(env)
        self.assertTrue(out.startswith("CHECK palace-hook-journal fail"), out)


class Unit(unittest.TestCase):
    def test_its_user_unit_has_no_void_namespace_lines(self):
        unit = (ROOT / "scripts" / "systemd" / "palace-check-hook-journal.service").read_text()
        for key in ("ProtectSystem=", "ReadWritePaths=", "PrivateTmp=", "ProtectHome="):
            self.assertFalse(any(ln.startswith(key) for ln in unit.splitlines()), key)


if __name__ == "__main__":
    unittest.main()
