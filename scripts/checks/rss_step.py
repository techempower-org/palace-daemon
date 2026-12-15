#!/usr/bin/env python3
"""CHECK palace-rss-step: did the daemon's memory jump between two samples five minutes apart?

On 2026-11-04 (#323) the daemon went from 1.19 GB RSS at 12:13 to 5.38 GB at 12:18, then sat at the
cgroup's MemoryHigh for 20 minutes: /mcp's in-flight cap filled with hung calls, every lane's diary save
was refused, and systemd-oomd killed a lead session's scope. The only instrument was a hand-run 5-minute
RSS log, read after the restart. This check is that log with a threshold: every 5 minutes it reads the
daemon's MainPID (``systemctl show``) and that process's ``VmRSS`` + ``VmSwap`` from ``/proc/<pid>/status``,
and compares them with the previous sample, kept beside the line as ``.palace-rss-step.sample``.

Memory is RSS plus swap: above MemoryHigh the kernel pushes the daemon's pages to swap, so RSS alone
can FALL while the process keeps growing (11-04: RSS 5.13 GB with 3.14 GB more in swap). It is the
process's RSS + VmSwap, not full cgroup accounting (VmSwap leaves out swapped shmem).

Which process: a sample names it by boot id, pid and the pid's start time (``/proc/<pid>/stat`` field 22),
so a restart that reuses the pid is a restart, not a step. MainPID and the start time are read before and
after the memory read; a change in between is retried once, then fails (the check could not read THE
daemon). Ages use the boot-scoped CLOCK_BOOTTIME, so a wall-clock jump neither hides a step nor ends a
held one early; a sample from another boot is no baseline. Wall time is kept only for the line.

- **fail**: the daemon grew by ``PALACE_RSS_STEP_GIB`` (default 2) or more since a sample from the same
  process at most ``WINDOW_S`` old; or the daemon could not be read (MainPID 0, /proc unreadable, VmRSS or
  VmSwap missing, or it changed under the read twice).
- **warn**: RSS + swap at or above ``PALACE_RSS_WARN_GIB`` (default 4; MemoryHigh is 5G); a step seen by
  the same process in the last ``HOLD_S``; or the sample could not be saved (the next run compares with the previous sample; a step seen
  on this run is not kept, so its warning may end early, and the line says so). Runs are serialized by
  a flock on ``.palace-rss-step.lock``, from reading the previous sample to writing the line.
- **ok**: none of these. The line says when the daemon restarted since the last sample, and when the
  previous sample was unusable (missing fields, another boot, corrupt), which only means no baseline.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import checks_dir, emit, line, run  # noqa: E402

NAME = "palace-rss-step"
UNIT = os.environ.get("PALACE_UNIT_NAME", "palace-daemon.service")
WINDOW_S = 15 * 60        # an older sample (a missed run, a suspend) is not a step baseline
HOLD_S = 6 * 3600         # how long a seen step keeps the line at warn
OWNER = "owner palace lane"
GIB = 1024 * 1024         # kB per GiB (/proc reports kB)
PROC = Path("/proc")


def gib_env(name: str, default: float) -> float:
    """A positive, finite GiB threshold from the environment, else the default (inf would disable it)."""
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def sample_file() -> Path:
    return checks_dir() / f".{NAME}.sample"


def boot_id(proc: Path = PROC) -> str:
    return (proc / "sys" / "kernel" / "random" / "boot_id").read_text().strip()


def uptime_clock() -> float:
    """Seconds on a boot-scoped clock that counts suspend and never jumps with the wall clock."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


SYSTEMCTL_TIMEOUT_S = 5     # per systemctl call; collect() makes at most 2 per try, 2 tries


def main_pid(unit: str = UNIT) -> int:
    out = subprocess.run(
        ["systemctl", "show", unit, "-p", "MainPID"],
        capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT_S, check=True,
    ).stdout
    for ln in out.splitlines():
        if ln.startswith("MainPID="):
            return int(ln.split("=", 1)[1] or 0)
    return 0


def start_time(pid: int, proc: Path = PROC) -> int | None:
    """The pid's start time in clock ticks since boot (/proc/<pid>/stat field 22), or None."""
    if pid <= 0:
        return None
    try:
        stat = (proc / str(pid) / "stat").read_text()
        return int(stat[stat.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def read_status(pid: int, proc: Path = PROC) -> dict | None:
    """{rss_kb, swap_kb} of the process, or None when either can't be read (both are this check's measure)."""
    if pid <= 0:
        return None
    try:
        text = (proc / str(pid) / "status").read_text()
    except OSError:
        return None
    got = {}
    for ln in text.splitlines():
        key, _, rest = ln.partition(":")
        if key in ("VmRSS", "VmSwap"):
            try:
                got[key] = int(rest.split()[0])
            except (IndexError, ValueError):
                return None
    if "VmRSS" not in got or "VmSwap" not in got:
        return None  # a zombie, or a kernel without VmSwap: not this check's measure
    return {"rss_kb": got["VmRSS"], "swap_kb": got["VmSwap"]}


def collect(pid_of=None, proc: Path = PROC, tries: int = 2) -> tuple[dict | None, str]:
    """The daemon's identity and memory, read so that both belong to one process: (sample, why-not).
    The sample carries the boot-clock and wall-clock seconds of its memory read (mono, at)."""
    pid_of = pid_of or main_pid  # looked up at call time, so the module's main_pid is the one used
    why = "MainPID 0, or /proc unreadable"
    for _ in range(tries):
        pid = pid_of()
        before = start_time(pid, proc)
        status = read_status(pid, proc) if before is not None else None
        # The clocks belong to the memory read, not to the start of a collection that may have waited
        # on systemctl: a step is judged over the time between two READINGS.
        mono, at = uptime_clock(), time.time()
        after = start_time(pid, proc)
        pid2 = pid_of()
        if before is None or status is None:
            why = "MainPID 0, /proc unreadable, or VmRSS/VmSwap missing"
            continue
        if after != before or pid2 != pid:
            why = "the daemon changed while it was read"
            continue
        return {"pid": pid, "start": before, **status, "mono": mono, "at": at}, ""
    return None, why


MAX_COUNT = 2**53         # pids, ticks and kB: anything larger is not a reading (and would overflow a float)
MAX_TIME = 1e11           # seconds, boot clock or epoch: about 3,000 years


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_COUNT


def _is_time(v) -> bool:
    """A non-negative time in range. Compared before any float conversion, so a 10**400 int cannot overflow."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    if isinstance(v, float) and not math.isfinite(v):
        return False
    return 0 <= v <= MAX_TIME


def valid_sample(s) -> bool:
    """A baseline only if every field the judge reads is there and sane; anything else is no baseline."""
    if not isinstance(s, dict):
        return False
    if not (isinstance(s.get("boot"), str) and s["boot"]):
        return False
    if not (_is_count(s.get("pid")) and s["pid"] > 0 and _is_count(s.get("start"))):
        return False
    if not (_is_count(s.get("rss_kb")) and _is_count(s.get("swap_kb"))):
        return False
    if not (_is_time(s.get("mono")) and _is_time(s.get("at"))):
        return False
    step = s.get("step")
    if step is not None and not (
        isinstance(step, dict) and _is_count(step.get("kb")) and _is_time(step.get("mono")) and _is_time(step.get("at"))
    ):
        return False
    return True


def _gib(kb: int) -> str:
    return f"{kb / GIB:.2f}"


def _clock(epoch: float) -> str:
    """HH:MM for the line; '?' for a time the platform cannot convert (never raises)."""
    try:
        return time.strftime("%H:%M", time.localtime(epoch))
    except (OverflowError, OSError, ValueError):
        return "?"


def judge(prev, cur: dict | None, boot: str, mono: float, now: float,
          step_gib: float, warn_gib: float, why: str = "") -> tuple[str, str, str, dict | None]:
    """(state, fact, next, sample to keep). ``cur`` carries pid, start, rss_kb, swap_kb; None = unreadable."""
    if cur is None:
        return ("fail", f"could not read {UNIT}: {why or 'no process'}",
                f"{OWNER}: is the daemon running? (systemctl status {UNIT})", None)
    total = cur["rss_kb"] + cur["swap_kb"]
    keep = {"boot": boot, "pid": cur["pid"], "start": cur["start"], "rss_kb": cur["rss_kb"],
            "swap_kb": cur["swap_kb"], "mono": mono, "at": now}
    facts = [f"daemon RSS {_gib(cur['rss_kb'])} GiB + swap {_gib(cur['swap_kb'])} GiB"]
    state = "ok"
    if prev is None:
        facts.append("first sample")
    elif not valid_sample(prev):
        facts.append("the previous sample is unusable: no baseline")
    elif prev["boot"] != boot:
        facts.append("first sample since a reboot")
    elif (prev["pid"], prev["start"]) != (cur["pid"], cur["start"]):
        facts.append("restarted since the last sample")
    else:
        age = mono - prev["mono"]
        delta = total - (prev["rss_kb"] + prev["swap_kb"])
        if 0 < age <= WINDOW_S:
            facts.append(f"{'+' if delta >= 0 else '-'}{_gib(abs(delta))} GiB in {age / 60:.0f} min")
            if delta >= step_gib * GIB:
                state = "fail"
                keep["step"] = {"kb": delta, "mono": mono, "at": now}
        else:
            facts.append("no sample in the last 15 min to compare")
        # A step seen earlier by this same process stays on the line for HOLD_S (boot clock).
        held = prev.get("step")
        if "step" not in keep and held is not None and 0 <= mono - held["mono"] <= HOLD_S:
            keep["step"] = held
            facts.append(f"stepped +{_gib(held['kb'])} GiB at {_clock(held['at'])}")
            state = "warn"
    if total >= warn_gib * GIB:
        facts.append(f"at or above {warn_gib:g} GiB")
        if state == "ok":
            state = "warn"
    nxt = {
        "fail": f"{OWNER}: read the journal's /mcp in-flight lines now; a restart clears it (#323)",
        "warn": f"{OWNER}: watch for /mcp busy refusals; restart if saves are refused (#323)",
        "ok": OWNER,
    }[state]
    return state, "; ".join(facts), nxt, keep


def load_prev():
    """The previous sample as parsed JSON (validated by the judge), or None when there is none."""
    try:
        return json.loads(sample_file().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return {}  # present but unreadable (deeply nested JSON raises RecursionError): reported as unusable


def save(sample: dict | None) -> str:
    """Write the sample atomically through a private, uniquely named temp file. '' or the error class."""
    if sample is None:
        return ""
    path = sample_file()
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{NAME}.", suffix=".tmp", dir=path.parent)  # O_EXCL, 0600
        with os.fdopen(fd, "w") as f:
            json.dump(sample, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
        return ""
    except OSError as exc:
        return type(exc).__name__
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


LOCK_WAIT_S = 20.0        # with collect()'s worst case (4 x SYSTEMCTL_TIMEOUT_S) inside the unit's 1 min TimeoutStartSec


def _lock(path: Path, wait_s: float = LOCK_WAIT_S):
    """An exclusive flock on ``path`` (created 0600, never through a symlink), or None after wait_s."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.2)


def body() -> None:
    # One run at a time, from the read of the previous sample to the line: two overlapping runs (a hand
    # run beside the timer's) could otherwise both read sample N and the later save drop the other's step.
    checks_dir().mkdir(parents=True, exist_ok=True)
    fd = _lock(checks_dir() / f".{NAME}.lock")
    if fd is None:
        print(f"{NAME}: another run holds the lock; this one wrote nothing", file=sys.stderr)
        return
    try:
        cur, why = collect()
        mono, now = (cur["mono"], cur["at"]) if cur else (uptime_clock(), time.time())
        state, fact, nxt, keep = judge(
            load_prev(), cur, boot_id(), mono, now,
            gib_env("PALACE_RSS_STEP_GIB", 2.0), gib_env("PALACE_RSS_WARN_GIB", 4.0), why,
        )
        err = save(keep)
        if err:
            # A failed save leaves the PREVIOUS sample (if any) as the next run's baseline, not none.
            fact += f"; the sample was not saved ({err}): the next run compares with the previous sample"
            new_step = keep and isinstance(keep.get("step"), dict) and keep["step"].get("mono") == mono
            if new_step:
                fact += "; the step seen now is not kept, so its 6 h warning may end early"
            if state == "ok":
                state = "warn"
            nxt = f"{OWNER}: fix {sample_file().parent} (the sample could not be written)"
        emit(NAME, line(NAME, state, fact, nxt))
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(run(NAME, body))
