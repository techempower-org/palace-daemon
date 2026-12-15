#!/usr/bin/env python3
"""CHECK palace-hook-journal: hook saves journaled for replay and not drained (Flow c031d026).

When a Stop or PreCompact save cannot reach the daemon, clients/hook.py journals it under
~/.mempalace/hook_state/pending/<day>.jsonl for replay. The replay ran only at session start, and that hook has been
off since it deadlocked cold starts, so journals grew unseen: 2873 entries for 35 transcripts on the palace host by
2026-12-14, 20 of them gone (their saves lost). Save children now drain the journal; this check says when one is not
draining. Per host in PALACE_HOOK_JOURNAL_HOSTS (space separated; ``local`` is this host, anything else is read over
ssh with BatchMode): journal files, entries, bytes, and the oldest file's age.

fail: the setting is missing or names no host, or this check cannot run.
warn: a host holds a journal file older than JOURNAL_MAX_AGE_H (24 h): a save waiting that long is not draining;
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
# Prints one line: files entries bytes oldest_mtime (0 when there are no files). No path, no content.
REMOTE = r'''d="$HOME/.mempalace/hook_state/pending"
f=0; e=0; b=0; o=0
if [ -d "$d" ]; then
  for p in "$d"/*.jsonl; do
    [ -f "$p" ] || continue
    f=$((f+1)); e=$((e+$(grep -c . "$p" 2>/dev/null || echo 0))); b=$((b+$(stat -c %s "$p")))
    m=$(stat -c %Y "$p"); if [ "$o" = 0 ] || [ "$m" -lt "$o" ]; then o=$m; fi
  done
fi
echo "$f $e $b $o"
'''
_REPLY = re.compile(r"^(\d+) (\d+) (\d+) (\d+)$")


def read_local(home: Path | None = None) -> tuple[int, int, int, int]:
    d = (home or Path.home()) / ".mempalace" / "hook_state" / "pending"
    files = entries = size = oldest = 0
    if d.is_dir():
        for p in sorted(d.glob("*.jsonl")):
            try:
                st = p.stat()
                if not p.is_file():
                    continue
                with open(p, "rb") as fh:
                    n = sum(1 for ln in fh if ln.strip())
            except OSError:
                continue
            files += 1
            entries += n
            size += st.st_size
            m = int(st.st_mtime)
            oldest = m if oldest == 0 else min(oldest, m)
    return files, entries, size, oldest


def read_remote(host: str) -> tuple[int, int, int, int] | None:
    if not _HOST.match(host):
        return None
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", host, "bash", "-s"],
            input=REMOTE, capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    m = _REPLY.match((p.stdout or "").strip())
    if p.returncode != 0 or not m:
        return None
    return tuple(int(x) for x in m.groups())  # type: ignore[return-value]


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
