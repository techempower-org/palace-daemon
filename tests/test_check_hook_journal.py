"""CHECK palace-hook-journal (Flow c031d026): fake journals built at run time, no real host read."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "checks"))
import hook_journal as hj  # noqa: E402

NOW = 2_000_000_000.0


def _journal(home: Path, files: dict) -> None:
    d = home / ".mempalace" / "hook_state" / "pending"
    d.mkdir(parents=True)
    for name, (n_lines, age_h) in files.items():
        p = d / name
        p.write_text("".join(f'{{"transcript_path": "/secret/path/{i}.jsonl"}}\n' for i in range(n_lines)))
        t = NOW - age_h * 3600
        os.utime(p, (t, t))


def test_empty_or_missing_journal_reads_zero(tmp_path):
    assert hj.read_local(tmp_path) == (0, 0, 0, 0)
    (tmp_path / ".mempalace" / "hook_state" / "pending").mkdir(parents=True)
    assert hj.read_local(tmp_path) == (0, 0, 0, 0)


def test_local_counts_files_entries_and_oldest(tmp_path):
    _journal(tmp_path, {"2026-12-01.jsonl": (3, 48), "2026-12-14.jsonl": (2, 1), "notes.txt": (9, 99)})
    files, entries, size, oldest = hj.read_local(tmp_path)
    assert (files, entries) == (2, 5) and size > 0 and oldest == int(NOW - 48 * 3600)


def test_ok_when_nothing_is_older_than_the_limit():
    state, fact = hj.assess({"local": (1, 4, 100, int(NOW - 2 * 3600)), "lane-a": (0, 0, 0, 0)}, NOW)
    assert state == "ok" and "local 4 in 1 file(s), oldest 2 h" in fact and "lane-a 0" in fact


def test_warn_when_a_journal_is_stuck_past_the_limit():
    state, fact = hj.assess({"local": (24, 2873, 9_000_000, int(NOW - 73 * 24 * 3600))}, NOW)
    assert state == "warn" and "not drained" in fact and "2873 entries" in fact and "73.0 d" in fact


def test_the_limit_is_strict_at_24_h():
    assert hj.assess({"local": (1, 1, 10, int(NOW - 23.9 * 3600))}, NOW)[0] == "ok"
    assert hj.assess({"local": (1, 1, 10, int(NOW - 24.1 * 3600))}, NOW)[0] == "warn"


def test_warn_when_a_host_cannot_be_read():
    state, fact = hj.assess({"local": (0, 0, 0, 0), "lane-b": None}, NOW)
    assert state == "warn" and "could not read the journal on lane-b" in fact


def test_a_stuck_journal_outranks_an_unread_host():
    state, fact = hj.assess({"lane-b": None, "local": (1, 9, 10, int(NOW - 50 * 3600))}, NOW)
    assert state == "warn" and fact.startswith("journaled saves not drained")


def test_the_remote_script_prints_one_line_of_counts(tmp_path):
    _journal(tmp_path, {"2026-12-01.jsonl": (3, 48), "2026-12-14.jsonl": (2, 1)})
    out = subprocess.run(["bash", "-s"], input=hj.REMOTE, capture_output=True, text=True,
                         env={**os.environ, "HOME": str(tmp_path)}, check=True).stdout.strip()
    m = hj._REPLY.match(out)
    assert m, out
    assert tuple(int(x) for x in m.groups())[:2] == (2, 5)
    assert int(m.group(4)) == int(NOW - 48 * 3600)
    empty = subprocess.run(["bash", "-s"], input=hj.REMOTE, capture_output=True, text=True,
                           env={**os.environ, "HOME": str(tmp_path / "none")}, check=True).stdout.strip()
    assert empty == "0 0 0 0"


def test_a_bad_host_name_is_never_passed_to_ssh(monkeypatch):
    called = []
    monkeypatch.setattr(hj.subprocess, "run", lambda *a, **k: called.append(a))
    assert hj.read_remote("-oProxyCommand=x") is None and hj.read_remote("a b") is None
    assert called == []


def test_no_path_or_line_reaches_the_check_line(tmp_path, monkeypatch, capsys):
    _journal(tmp_path, {"2026-10-02.jsonl": (2, 1700)})
    monkeypatch.setattr(hj.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(hj.time, "time", lambda: NOW)
    monkeypatch.setenv("PALACE_HOOK_JOURNAL_HOSTS", "local")
    monkeypatch.setenv("PALACE_CHECKS_DIR", str(tmp_path / "lines"))
    hj.body()
    out = capsys.readouterr().out
    assert out.startswith("CHECK palace-hook-journal warn") and "/secret/path" not in out
    assert (tmp_path / "lines" / "palace-hook-journal.line").read_text().strip() == out.strip()


def test_missing_setting_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PALACE_HOOK_JOURNAL_HOSTS", raising=False)
    monkeypatch.setenv("PALACE_CHECKS_DIR", str(tmp_path))
    hj.body()
    assert capsys.readouterr().out.startswith("CHECK palace-hook-journal fail")


@pytest.mark.parametrize("key", ["ProtectSystem=", "ReadWritePaths=", "PrivateTmp=", "ProtectHome="])
def test_its_user_unit_has_no_void_namespace_lines(key):
    unit = (ROOT / "scripts" / "systemd" / "palace-check-hook-journal.service").read_text()
    assert not any(ln.startswith(key) for ln in unit.splitlines())
