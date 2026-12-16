#!/usr/bin/env python3
"""CHECK palace-daemon-restarts: palace-daemon's failed transitions in the last 24 h, each by kind, and why.

On Sun 2026-11-22 the daemon sat pinned at MemoryHigh with swap at MemorySwapMax from 03:54 to 05:46 before
a watchdog timeout ended it, and nothing said so until the next morning's hand count. The watchdog now
asks for a restart itself when memory stays pinned AND the daemon makes no progress (#356), and appends
why to ``~/.cache/palace-daemon/watchdog-triggers.jsonl``, one record per trigger. This check counts the
unit's FAILED transitions (systemd: "Failed with result '<r>'") in the window and names each:

- ``watchdog: pinned-memory``: the daemon's own WATCHDOG=trigger (systemd: "Watchdog request"), with the
  matching trigger record's swap and pinned seconds;
- ``watchdog: hang``: a keepalive that stopped (systemd: "Watchdog timeout");
- any other result (oom-kill, signal, exit-code, …) by name.

It also reports systemd's own NRestarts for the unit (automatic restarts since it was last started by
hand). A stop someone asked for (systemctl stop/restart) is not a failed transition and is not counted.

- **ok**: none in 24 h.
- **warn**: one or two.
- **fail**: three or more, or the journal could not be shown to be readable: the window must hold a line
  the system manager (PID 1) wrote, since a zero from a journal nobody could read is not a zero.
"""

from __future__ import annotations

import collections
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from checklib import emit, line, run  # noqa: E402

NAME = "palace-daemon-restarts"
UNIT = "palace-daemon"
WINDOW_H = int(os.environ.get("PALACE_RESTARTS_WINDOW_H", "24"))  # wider only for a positive control
JOURNAL_CMD = ["journalctl", "-u", UNIT, "--since", f"-{WINDOW_H}h", "--no-pager", "-o", "short-unix"]
# Proof of access: any line PID 1 wrote in the window (it logs every timer start, so a busy host always has one).
MARKER_CMD = ["journalctl", "_PID=1", "--since", f"-{WINDOW_H}h", "-n", "1", "--no-pager", "-o", "short-unix"]
NRESTARTS_CMD = ["systemctl", "show", UNIT, "-p", "NRestarts", "--value"]
TRIGGER_PATH = Path.home() / ".cache" / "palace-daemon" / "watchdog-triggers.jsonl"
TRIGGERS = {"pinned-memory"}
MATCH_S = 120  # a trigger record names a watchdog request made within this many seconds after it
MAX_COUNT = 2**53
REQUEST = re.compile(r"palace-daemon\.service: Watchdog request")
TIMEOUT = re.compile(r"palace-daemon\.service: Watchdog timeout")
FAILED = re.compile(r"palace-daemon\.service: Failed with result '([a-z-]+)'")


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_COUNT


def valid_record(r) -> bool:
    """A trigger record the check can use: a known trigger, a finite epoch, and non-negative whole numbers."""
    if not isinstance(r, dict) or not isinstance(r.get("trigger"), str) or r["trigger"] not in TRIGGERS:
        return False
    at = r.get("at")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 < at < 1e11:  # NaN and inf fail the range
        return False
    return all(_count(r.get(k)) for k in ("pinned_s", "swap", "swap_max", "stalled_ticks", "good_ticks"))


def read_triggers(path: Path = TRIGGER_PATH) -> tuple[list, int]:
    """(valid records, oldest first; how many lines were not a valid record). A missing file is ([], 0)."""
    try:
        text = path.read_text(errors="replace")
    except FileNotFoundError:
        return [], 0
    except OSError:
        return [], 1
    good, bad = [], 0
    for ln in text.splitlines():
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
        except (ValueError, RecursionError):
            bad += 1
            continue
        if valid_record(r):
            good.append(r)
        else:
            bad += 1
    good.sort(key=lambda r: r["at"])
    return good, bad


def _record_for(at: float, triggers: list) -> dict | None:
    """The latest trigger record written at most MATCH_S before a request at ``at``."""
    best = None
    for r in triggers:
        if 0 <= at - r["at"] <= MATCH_S:
            best = r
    return best


def classify(lines, triggers: list) -> list:
    """[(epoch, kind, detail)] per failed transition, from ``short-unix`` journal lines."""
    stops = []
    pending = None  # the watchdog line waiting for its "Failed with result 'watchdog'"
    for ln in lines:
        try:
            at = float(ln.split(" ", 1)[0])
        except ValueError:
            continue
        if REQUEST.search(ln):
            name, detail = "watchdog: requested", ""
            rec = _record_for(at, triggers)
            if rec is not None:
                name = f"watchdog: {rec['trigger']}"
                detail = f"swap {rec['swap'] >> 20} of {rec['swap_max'] >> 20} MiB, pinned {rec['pinned_s']} s"
            pending = (at, name, detail)
        elif TIMEOUT.search(ln):
            pending = (at, "watchdog: hang", "keepalive stopped")
        else:
            m = FAILED.search(ln)
            if not m:
                continue
            if m.group(1) == "watchdog" and pending is not None:
                stops.append(pending)
            else:
                stops.append((at, m.group(1), ""))
            pending = None
    return stops


def build(stops: list, journal_ok: bool, why: str = "", nrestarts: int | None = None, bad_records: int = 0) -> str:
    if not journal_ok:
        return line(NAME, "fail", f"the palace-daemon journal could not be shown readable ({why}); failures unknown",
                    "owner palace lane: fix the check (journal access)")
    tail = f"; systemd NRestarts {nrestarts if nrestarts is not None else '?'}"
    if bad_records:
        tail += f"; {bad_records} unreadable trigger record(s)"
    if not stops:
        return line(NAME, "ok", f"no failed transition in {WINDOW_H} h{tail}")
    kinds = collections.Counter(k for _a, k, _d in stops)
    last_at, last_kind, last_detail = stops[-1]
    fact = (f"{len(stops)} failed transition(s) in {WINDOW_H} h: "
            + ", ".join(f"{k} ×{n}" for k, n in sorted(kinds.items()))
            + f"; last {time.strftime('%a %H:%M', time.localtime(last_at))} {last_kind}"
            + (f" ({last_detail})" if last_detail else "") + tail)
    state = "fail" if len(stops) >= 3 else "warn"
    return line(NAME, state, fact, "owner palace lane: read the journal around each stop")


def _run(cmd):
    out = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60)
    return out.returncode, out.stdout, " ".join(out.stderr.split())[:120]


def journal_readable(run_cmd=None) -> tuple[bool, str]:
    """Whether the system journal can be read here: PID 1 wrote a line in the window and we can see it."""
    run_cmd = run_cmd or _run  # looked up at call time, so a patched _run is the one used
    try:
        rc, out, err = run_cmd(MARKER_CMD)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__
    if rc != 0:
        return False, f"rc {rc}: {err}"
    for ln in out.splitlines():
        try:
            float(ln.split(" ", 1)[0])
            return True, ""
        except ValueError:
            continue
    return False, f"no line from the system manager in {WINDOW_H} h ({err or 'no output'})"


def nrestarts(run_cmd=None) -> int | None:
    run_cmd = run_cmd or _run
    try:
        rc, out, _err = run_cmd(NRESTARTS_CMD)
        return int(out.strip()) if rc == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def main() -> None:
    ok, why = journal_readable()
    lines = []
    if ok:
        try:
            rc, out, err = _run(JOURNAL_CMD)
            ok, why, lines = rc == 0, f"rc {rc}: {err}", out.splitlines()
        except (OSError, subprocess.SubprocessError) as exc:
            ok, why = False, type(exc).__name__
    triggers, bad = read_triggers()
    emit(NAME, build(classify(lines, triggers), ok, why, nrestarts(), bad))


if __name__ == "__main__":
    sys.exit(run(NAME, main))
