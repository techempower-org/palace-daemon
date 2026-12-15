#!/usr/bin/env python3
"""CHECK palace-hook-journal: hook saves journaled for replay and not drained (Flow c031d026).

When a Stop or PreCompact save cannot reach the daemon, clients/hook.py journals it under
~/.mempalace/hook_state/pending/<day>.jsonl for replay. The replay ran only at session start, and that hook has been
off since it deadlocked cold starts, so journals grew unseen: 2873 entries for 35 transcripts on the palace host by
2026-12-14, 20 of them gone (their saves lost). Save children now drain the journal; this check says when one is not
draining. Per host in PALACE_HOOK_JOURNAL_HOSTS (space separated; ``local`` is this host, anything else is read over
ssh with BatchMode): journal files, entries, bytes, and the oldest entry's age (its own ts).

fail: the setting is missing or names no host, or this check cannot run.
warn: a host holds a journal entry older than JOURNAL_MAX_AGE_H (24 h): a save waiting that long is not draining;
      or a host could not be read.
ok:   every host read, nothing older than the limit (a fresh file is an outage in progress, not a fault).
Counts and ages only; never a transcript path or a line of a journal.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checklib  # noqa: E402

NAME = "palace-hook-journal"
JOURNAL_MAX_AGE_H = float(os.environ.get("PALACE_HOOK_JOURNAL_MAX_AGE_H", "24"))
NEXT = ("owner palace lane: on that host, read ~/.mempalace/hook_state/hook.log for 'Journal drain' lines; "
        "a save child drains at most every 15 min once the daemon answers")
_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
# Prints one line: files entries bytes oldest_epoch (0 when no entry). The oldest is the oldest ENTRY's own ts, not
# a file's mtime: a drain gives still-failed entries back to their file and an append refreshes it, so mtimes stay
# young while a save waits (xreview #395 r1.5). An entry with no readable ts counts at its file's mtime. Runs as
# `python3 -I -` on the host, here and in the tests; no path and no entry text is printed.
REMOTE = r'''
import json, os, stat, sys
from datetime import datetime
from pathlib import Path
d = Path.home() / ".mempalace" / "hook_state" / "pending"
files = entries = size = 0
oldest = 0
# Error-raising calls only (xreview #395 r4.2): Path.exists()/is_file() swallow OSError on newer Pythons, which would
# read inaccessible storage as an empty journal. Only a journal dir that is truly absent is "no journal".
try:
    os.stat(d)
    present = True
except FileNotFoundError:
    present = False
except OSError:
    sys.exit(3)
if present:
    try:
        names = os.listdir(d)  # raises on a directory it cannot list; glob would quietly find nothing
    except OSError:
        sys.exit(3)
    for p in sorted(d / n for n in names if n.endswith(".jsonl") or n.endswith(".jsonl.draining")):
        try:
            if not stat.S_ISREG(os.lstat(p).st_mode):
                continue  # not a regular file (a symlink, a dir): never followed, never counted
            with open(p, "rb") as fh:
                st = os.fstat(fh.fileno())
                raw = fh.read()
        except FileNotFoundError:
            continue  # a drain renamed it between the listing and the open
        except OSError:
            sys.exit(3)  # a journal file that cannot be read is an unreadable host, never an empty journal
        files += 1
        size += st.st_size
        for ln in raw.splitlines():
            if not ln.strip():
                continue
            entries += 1
            t = int(st.st_mtime)
            try:
                ts = json.loads(ln).get("ts")
                if isinstance(ts, str) and ts:
                    dt = datetime.fromisoformat(ts)
                    t = int((dt if dt.tzinfo else dt.astimezone()).timestamp())
            except (ValueError, AttributeError, TypeError):
                pass
            oldest = t if oldest == 0 else min(oldest, t)
print(files, entries, size, oldest)
'''
_REPLY = re.compile(r"^(\d+) (\d+) (\d+) (\d+)$")


def _parse(out: str) -> tuple[int, int, int, int] | None:
    m = _REPLY.match((out or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


def read_local(home: Path | None = None) -> tuple[int, int, int, int] | None:
    env = {**os.environ, "HOME": str(home or Path.home())}
    try:
        p = subprocess.run([sys.executable, "-I", "-"], input=REMOTE, capture_output=True, text=True,
                           env=env, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse(p.stdout) if p.returncode == 0 else None


def read_remote(host: str) -> tuple[int, int, int, int] | None:
    if not _HOST.match(host):
        return None
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", host, "python3", "-I", "-"],
            input=REMOTE, capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse(p.stdout) if p.returncode == 0 else None


def assess(results: dict, now: float) -> tuple[str, str]:
    """results: host -> (files, entries, bytes, oldest) or None (unreadable). Returns (state, fact)."""
    stale, unread, parts = [], [], []
    for host, r in results.items():
        name = checklib.label(host)
        if r is None:
            unread.append(name)
            continue
        files, entries, size, oldest = r
        if files == 0:
            parts.append(f"{name} 0")
            continue
        age_h = max(0.0, (now - oldest) / 3600) if oldest else 0.0
        parts.append(f"{name} {entries} in {files} file(s), oldest {age_h:.0f} h")
        if age_h > JOURNAL_MAX_AGE_H:
            stale.append(f"{name} ({entries} entries, oldest {age_h / 24:.1f} d)")
    fact_tail = "; ".join(parts) if parts else "no host read"
    if stale:
        return "warn", f"journaled saves not drained for over {JOURNAL_MAX_AGE_H:.0f} h: {', '.join(stale)} · {fact_tail}"
    if unread:
        return "warn", f"could not read the journal on {', '.join(unread)} · {fact_tail}"
    return "ok", f"hook replay journals: {fact_tail}"


def body() -> None:
    hosts = os.environ.get("PALACE_HOOK_JOURNAL_HOSTS", "").split()
    if not hosts:
        checklib.emit(NAME, checklib.line(NAME, "fail", "PALACE_HOOK_JOURNAL_HOSTS names no host",
                                          "owner palace lane: set it in ~/.config/palace-checks/env"))
        return
    results = {h: (read_local() if h == "local" else read_remote(h)) for h in hosts}
    state, fact = assess(results, time.time())
    checklib.emit(NAME, checklib.line(NAME, state, fact, NEXT if state != "ok" else checklib.OWNER))


if __name__ == "__main__":
    sys.exit(checklib.run(NAME, body))
