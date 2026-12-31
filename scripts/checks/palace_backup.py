#!/usr/bin/env python3
"""CHECK palace-backup: did last night's scheduled palace database dump run, and is the dump whole?

The nightly dump (a system timer outside this repo writes ``<dir>/mempalace-YYYYMMDD.sql.gz`` through a
``.tmp`` file it promotes only after its own ``gzip -t``, and keeps seven days) had no CHECK line at all
(Flow f1f8d214): a dump that stopped, shrank or broke would have gone unseen until a restore was needed.

Daily, read on the host that holds the dumps (``PALACE_BACKUP_DIR`` in ``/etc/palace-checks/env``, the system
unit's env file; no path or host is named in this repo):
- the schedule: the most recent SCHEDULED run (the timer's next elapse minus ``PERIOD_H``) must be
  followed, within 2 h, by a finished run and a dump written after it (a missed night fails even while
  yesterday's dump is young, and so does a timer that never fired); a timer not active or not enabled fails;
- the newest dump's age and size, and its size against the dump before it; how many are kept;
- the dump unit's last result and exit status, and whether its timer is active;
- the last COMPLETED ``--integrity`` run, bound to the dump it read (name, size, mtime): a dump changed
  since or a failed run fails the line; a re-run in progress only adds a note, and one that never
  finishes fails it;
- the off-host copy, when ``PALACE_BACKUP_OFFHOST_HOST`` and ``PALACE_BACKUP_OFFHOST_DIR`` are set (Flow 223d9387:
  a failed copy on the backup server alerted nobody). One ssh read (BatchMode, the dump directory through
  ``sudo -n find``, since it is root-only there): the newest copy there must be the newest dump here, byte for
  byte the same size, and the copying unit (``PALACE_BACKUP_OFFHOST_UNIT``, default ``database-backup.service``)
  loaded with a successful last run. A copy run still going (the unit "activating") only warns; a host that
  cannot be read fails. The line says "off-host" and never names the host or the path.

Weekly, ``--integrity`` decompresses the newest dump end to end at idle I/O; gzip must exit 0 and the
last non-empty line must be pg_dump's closing line. It defers (no record) while the dump unit runs or
when the newest dump is under ``SETTLE_MIN`` minutes old. It is not a restore.

The line carries counts, sizes, dates and times only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import checks_dir, emit, line, run  # noqa: E402

NAME = "palace-backup"
DUMP = re.compile(r"^mempalace-(\d{8})\.sql\.gz$")
UNIT = os.environ.get("PALACE_BACKUP_UNIT", "mempalace-backup.service")
TIMER = os.environ.get("PALACE_BACKUP_TIMER", "mempalace-backup.timer")
WARN_AGE_H, FAIL_AGE_H = 26.0, 50.0
MIN_BYTES = 10 * 1024 * 1024
WARN_SHRINK, FAIL_SHRINK = 0.05, 0.20
MIN_KEPT = 3
INTEGRITY_MAX_DAYS = 8
INTEGRITY_RUN_MAX_MIN = 70      # the integrity unit's TimeoutStartSec is 60 min
RUN_GRACE_H = 2.0               # a dump this soon after its scheduled time may still be running
# The dump timer's period: the most recent scheduled run is its next elapse minus this (daily OnCalendar).
PERIOD_H = float(os.environ.get("PALACE_BACKUP_PERIOD_H", "24"))
SETTLE_MIN = 10
FOOTER = b"-- PostgreSQL database dump complete"
TAIL = 4096
OFFHOST_UNIT_DEFAULT = "database-backup.service"
_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_ABSDIR = re.compile(r"^/[A-Za-z0-9._/-]+$")
_UNITNAME = re.compile(r"^[A-Za-z0-9@._-]+\.service$")
_COPY = re.compile(r"^(mempalace-\d{8}\.sql\.gz) (\d+) (\d+(?:\.\d+)?)$")
# Runs on the backup server (bash -s DIR UNIT); both arguments are checked against _ABSDIR/_UNITNAME first.
OFFHOST_REMOTE = r"""
set -u
sudo -n find "$1" -maxdepth 1 -type f -name 'mempalace-[0-9]*.sql.gz' -printf '%f %s %T@\n' 2>/dev/null \
  || echo '!find-failed'
echo '---'
systemctl show "$2" --timestamp=unix -p LoadState -p Result -p ExecMainStatus -p ActiveState
"""


def dumps(directory: Path) -> list[tuple[str, int, float]]:
    """(name, size, mtime) of each dump file, oldest first by the date in its name."""
    out = []
    for p in directory.iterdir():
        m = DUMP.match(p.name)
        if m and p.is_file():
            st = p.stat()
            out.append((p.name, st.st_size, st.st_mtime))
    return sorted(out, key=lambda d: DUMP.match(d[0]).group(1))


def unit_state(show: str) -> dict:
    """``systemctl show -p … --timestamp=unix`` output (KEY=value lines) as a dict."""
    return dict(ln.split("=", 1) for ln in show.splitlines() if "=" in ln)


def stamp(value: str | None) -> float | None:
    """``@<unix seconds>`` (systemctl --timestamp=unix) as a float; None when unset."""
    m = re.fullmatch(r"@(\d+(?:\.\d+)?)", (value or "").strip())
    return float(m.group(1)) if m else None


def hhmm(t: float) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%m-%d %H:%M")


def schedule(found, now: float, unit: dict, fails: list, warns: list, fact: list) -> None:
    """The most recent SCHEDULED run (the timer's next elapse minus its period) must be followed, within
    ``RUN_GRACE_H``, by a finished run and a new dump. Review r4: the last ACTUAL trigger is not enough, since a
    timer that never fired (disabled, stopped, the host asleep past Persistent) leaves no new trigger."""
    trig = stamp(unit.get("LastTriggerUSec"))
    if trig is not None:
        fact.append(f"last trigger {hhmm(trig)}")
    if unit.get("TimerActive") != "active":
        fails.append(f"the dump timer is {unit.get('TimerActive') or 'unknown'}")
    if unit.get("TimerEnabled") not in ("enabled", "enabled-runtime", "static", "linked", "linked-runtime"):
        fails.append(f"the dump timer is {unit.get('TimerEnabled') or 'not enabled'}")
    nxt = stamp(unit.get("TimerNext"))
    if nxt is None:
        fails.append("the dump timer has no next run scheduled")
        return
    sched = nxt - PERIOD_H * 3600
    fact.append(f"scheduled {hhmm(sched)}")
    exited = stamp(unit.get("ExecMainExitTimestamp"))
    ran = exited is not None and exited >= sched
    wrote = bool(found) and found[-1][2] >= sched
    running = unit.get("ActiveState") in ("activating", "active", "deactivating")
    if now < sched + RUN_GRACE_H * 3600:
        if running:
            warns.append(f"backup still running since {hhmm(trig if trig and trig >= sched else sched)}")
        elif not (ran and wrote):
            warns.append(f"the {hhmm(sched)} run has not finished yet")
        return
    if not ran:
        fails.append(f"no dump run finished after the scheduled {hhmm(sched)}")
    if not wrote:
        fails.append(f"the run scheduled {hhmm(sched)} wrote no dump")


def integrity_facts(rec: dict | None, current: tuple[int, float] | None, newest: str | None, now: float,
                    fails: list, warns: list, fact: list) -> None:
    """The last COMPLETED integrity run, judged against the dump it read as that dump is now; a run in progress
    only adds a note (review r3: starting a re-run must never hide a recorded failure)."""
    rec = rec or {}
    done = rec.get("last_completed")
    if not done:
        warns.append("no integrity run completed yet")
    else:
        dump = str(done.get("dump", "?"))
        days = (now - float(done.get("at", 0))) / 86400
        which = "" if dump == newest else " (not the newest)"
        fact.append(f"integrity {done.get('result', '?')} on "
                    f"{DUMP.match(dump).group(1) if DUMP.match(dump) else '?'}{which} {days:.0f} d ago")
        if done.get("result") == "unreadable":
            # The check could not open the dump: it is blind, which says nothing about the file (2026-12-15: root
            # 0600 dumps read as "integrity fail" by a check running as the checks owner).
            fails.append(f"the check cannot read the dump: {done.get('why', 'unreadable')} (blind, not an integrity "
                         "failure)")
        elif done.get("result") != "ok":
            fails.append("the last integrity run failed")
        elif current is not None and (current[0] != done.get("size") or current[1] != done.get("mtime")):
            fails.append("the dump changed since its integrity run")
        elif days > INTEGRITY_MAX_DAYS:
            warns.append(f"integrity older than {INTEGRITY_MAX_DAYS} d")
        if done.get("globals") == "unreadable":
            fails.append(f"the check cannot read the globals file: {done.get('globals_why', 'unreadable')} (blind, "
                         "not an integrity failure)")
        elif done.get("globals") == "fail":
            fails.append("the globals file failed its integrity check")
    since = rec.get("running_since")
    if since:
        since = float(since)
        if (now - since) / 60 > INTEGRITY_RUN_MAX_MIN:
            fails.append(f"the integrity re-run started {hhmm(since)} never finished")
        else:
            fact.append(f"integrity re-run in progress since {hhmm(since)}")


def parse_offhost(out: str) -> dict:
    """The remote read's stdout as {"copies": [(name, size, mtime)…] oldest first, "unit": {…}}, or {"error": why}
    when its shape is not the one OFFHOST_REMOTE prints (never what it printed)."""
    lines = out.splitlines()
    if "---" not in lines:
        return {"error": "unexpected output"}
    cut = lines.index("---")
    head, tail = "\n".join(lines[:cut]), "\n".join(lines[cut + 1:])
    rows = [ln for ln in head.splitlines() if ln.strip()]
    if "!find-failed" in rows:
        return {"error": "the copy directory could not be listed"}
    copies = []
    for ln in rows:
        m = _COPY.match(ln.strip())
        if not m:
            return {"error": "unexpected output"}
        copies.append((m.group(1), int(m.group(2)), float(m.group(3))))
    copies.sort(key=lambda c: DUMP.match(c[0]).group(1))
    return {"copies": copies, "unit": unit_state(tail)}


def read_offhost(host: str, directory: str, unit: str) -> dict:
    """One ssh read of the backup server (see OFFHOST_REMOTE); {"error": why} when it cannot be done."""
    # fullmatch: re.match with $ accepts a trailing newline (r1 F2)
    if not (_HOST.fullmatch(host) and _ABSDIR.fullmatch(directory) and ".." not in directory
            and _UNITNAME.fullmatch(unit)):
        return {"error": "the off-host settings are not understood"}
    try:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", host, "bash", "-s", "--",
                            directory, unit], input=OFFHOST_REMOTE, capture_output=True, text=True, timeout=90,
                           check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"ssh failed ({type(exc).__name__})"}
    if p.returncode != 0:
        return {"error": f"ssh exit {p.returncode}"}
    return parse_offhost(p.stdout)


def offhost_facts(off: dict | None, found, fails: list, warns: list, fact: list) -> None:
    """The off-host copy against the newest dump here (``off`` None: not configured, nothing said)."""
    if off is None:
        return
    if off.get("error"):
        fails.append(f"the off-host copy could not be read: {off['error']}")
        return
    copies, unit = off.get("copies") or [], off.get("unit") or {}
    # Only "activating" is a copy in progress: a oneshot with RemainAfterExit=yes, or a long-running unit, reads
    # "active" after it finished (r1 F1).
    running = unit.get("ActiveState") == "activating"
    if not copies:
        (warns if running else fails).append("no off-host copy" + (" yet (the copy is running)" if running else ""))
    elif found:
        name, size, _ = copies[-1]
        date = DUMP.match(name).group(1)
        if name != found[-1][0]:
            if running:
                warns.append(f"off-host copy still running (newest off-host {date})")
            else:
                fails.append(f"the newest off-host copy is {date}, not the newest dump")
        elif size != found[-1][1]:
            (warns if running else fails).append(f"the off-host copy of {date} differs in size from the dump")
        else:
            fact.append(f"off-host copy {date} same size")
    load, result, status = unit.get("LoadState", "?"), unit.get("Result", "?"), unit.get("ExecMainStatus", "?")
    if load != "loaded":
        fails.append(f"the off-host copy unit is {load}")
    else:
        fact.append(f"off-host unit last result {result} (exit {status})")
        if result != "success" or status != "0":
            fails.append("the off-host copy unit's last run failed")


def globals_name(dump: str) -> str:
    """The globals file written by the same run as ``dump`` (the role and its settings, no passwords)."""
    return f"mempalace-globals-{DUMP.match(dump).group(1)}.sql.gz"


def assess(found: list[tuple[str, int, float]], now: float, unit: dict, timer_active: str,
           integrity: dict | None, integrity_current: tuple[int, float] | None = None,
           globals_ok: bool | None = None, offhost: dict | None = None) -> tuple[str, str]:
    """(state, fact). ``integrity_current`` is (size, mtime) of the dump the integrity record names, as it
    is now, or None when that dump has aged out. ``globals_ok``: whether the newest dump's globals file exists
    and is non-empty (None: not looked at). ``offhost``: the off-host read (None: not configured)."""
    fails, warns, fact = [], [], []
    if found and globals_ok is not None:
        if globals_ok:
            fact.append("globals present")
        else:
            warns.append("no globals file for the newest dump (a rebuild would lack the role's settings)")
    if found:
        name, size, mtime = found[-1]
        age_h = (now - mtime) / 3600
        fact.append(f"newest {DUMP.match(name).group(1)} ({age_h:.0f} h old, {size / 1e9:.2f} GB)")
        if age_h > FAIL_AGE_H:
            fails.append(f"newest older than {FAIL_AGE_H:.0f} h")
        elif age_h > WARN_AGE_H:
            warns.append(f"newest older than {WARN_AGE_H:.0f} h")
        if size < MIN_BYTES:
            fails.append("newest under 10 MiB")
        if len(found) >= 2:
            prev = found[-2][1]
            change = (size - prev) / prev if prev else 0.0
            fact.append(f"{change:+.1%} on the dump before")
            if change < -FAIL_SHRINK:
                fails.append(f"shrank more than {FAIL_SHRINK:.0%}")
            elif change < -WARN_SHRINK:
                warns.append(f"shrank more than {WARN_SHRINK:.0%}")
        fact.append(f"{len(found)} kept")
        if len(found) < MIN_KEPT:
            warns.append(f"fewer than {MIN_KEPT} dumps kept")
    else:
        fails.append("no dump in the backup directory")
    schedule(found, now, unit, fails, warns, fact)
    result, status = unit.get("Result", "?"), unit.get("ExecMainStatus", "?")
    fact.append(f"unit last result {result} (exit {status})")
    if result != "success" or status not in ("0", "?"):
        fails.append("the dump unit's last run failed")
    integrity_facts(integrity, integrity_current, found[-1][0] if found else None, now, fails, warns, fact)
    offhost_facts(offhost, found, fails, warns, fact)
    state = "fail" if fails else "warn" if warns else "ok"
    return state, ", ".join(fact) + (f" [{'; '.join(fails + warns)}]" if fails or warns else "")


def integrity_of(path: Path, opener=None) -> tuple[str, str]:
    """('ok'|'fail', why): gzip decompresses the whole stream (exit 0) and the last non-empty line of the
    decompressed dump is exactly pg_dump's closing line."""
    proc = (opener or (lambda p: subprocess.Popen(["gzip", "-dc", str(p)], stdout=subprocess.PIPE,
                                                  stderr=subprocess.DEVNULL)))(path)
    tail = b""
    while True:
        chunk = proc.stdout.read(1 << 20)
        if not chunk:
            break
        tail = (tail + chunk)[-TAIL:]
    rc = proc.wait()
    if rc != 0:
        return "fail", f"gzip exit {rc}"
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip() and ln.strip() != b"--"]
    if lines and re.fullmatch(rb"\\unrestrict \S+", lines[-1]):
        lines.pop()                                    # pg_dump >= 17.6 closes its \restrict block after the footer
    if not lines or lines[-1] != FOOTER:
        return "fail", "the last line is not pg_dump's closing line"
    return "ok", "whole stream, closing line last"


def globals_integrity_of(path: Path, opener=None) -> tuple[str, str]:
    """('ok'|'fail', why): gzip decompresses the whole globals file (exit 0) and it creates a role. The stream is
    drained to its end in chunks whatever its size (review #367 r1: stopping early leaves gzip blocked on a full
    pipe), and only one line at a chunk boundary is carried over, so memory stays bounded."""
    proc = (opener or (lambda p: subprocess.Popen(["gzip", "-dc", str(p)], stdout=subprocess.PIPE,
                                                  stderr=subprocess.DEVNULL)))(path)
    role, carry = False, b""
    while True:
        chunk = proc.stdout.read(1 << 20)
        if not chunk:
            break
        buf = carry + chunk
        cut = buf.rfind(b"\n") + 1
        if not role and re.search(rb"(?m)^CREATE ROLE \S+;$", buf[:cut]):
            role = True
        carry = buf[cut:][-TAIL:]
    if not role and re.search(rb"(?m)^CREATE ROLE \S+;$", carry):
        role = True
    rc = proc.wait()
    if rc != 0:
        return "fail", f"gzip exit {rc}"
    if not role:
        return "fail", "no CREATE ROLE line"
    return "ok", "role present"


def integrity_file() -> Path:
    return checks_dir() / f"{NAME}.integrity.json"


def read_integrity() -> dict | None:
    try:
        return json.loads(integrity_file().read_text())
    except (OSError, ValueError):
        return None


def write_integrity(rec: dict) -> None:
    f = integrity_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec) + "\n")
    os.replace(tmp, f)


def show(unit: str, *props: str) -> dict:
    args = ["systemctl", "show", unit, "--timestamp=unix"] + [x for p in props for x in ("-p", p)]
    return unit_state(subprocess.run(args, capture_output=True, text=True, timeout=30, check=False).stdout)


def integrity_run(directory: Path, found, unit: dict, now: float) -> str | None:
    """Run the integrity pass on the newest dump; a reason string when it deferred instead."""
    if not found:
        return None
    name, size, mtime = found[-1]
    if unit.get("ActiveState") in ("activating", "active", "deactivating"):
        return "integrity deferred: the dump unit is running"
    if (now - mtime) / 60 < SETTLE_MIN:
        return f"integrity deferred: the newest dump is under {SETTLE_MIN} min old"
    rec = read_integrity() or {}
    rec.update({"running_since": now, "running_dump": name})          # last_completed stays as it was
    write_integrity(rec)
    blind = unreadable(directory / name)
    result, why = ("unreadable", blind) if blind else integrity_of(directory / name)
    gpath = directory / globals_name(name)
    gwhy = None
    if not gpath.is_file():
        gresult = "absent"
    else:
        gwhy = unreadable(gpath)
        gresult = "unreadable" if gwhy else globals_integrity_of(gpath)[0]
    done = {"result": result, "why": why, "dump": name, "size": size, "mtime": mtime, "globals": gresult,
            "started": now, "at": dt.datetime.now().timestamp()}
    if gwhy:
        done["globals_why"] = gwhy
    write_integrity({"last_completed": done, "running_since": None})
    return None


def unreadable(path: Path) -> str | None:
    """Why this check cannot open ``path`` for reading ("unreadable (permission)", ...), or None when it can. gzip
    reports a file it cannot open as exit 1, the same as a corrupt one; this probe tells the two apart when the
    file is already unreadable here. A change between this probe and gzip's own open (a removal, a mode change)
    still reads as an integrity failure (xreview #396 r1)."""
    try:
        with open(path, "rb") as fh:
            fh.read(1)
    except PermissionError:
        return "unreadable (permission)"
    except OSError as exc:
        return f"unreadable ({type(exc).__name__})"
    return None


def body(do_integrity: bool) -> None:
    raw = os.environ.get("PALACE_BACKUP_DIR", "")
    if not raw:
        emit(NAME, line(NAME, "fail", "PALACE_BACKUP_DIR is not set in /etc/palace-checks/env (the system unit's env file)"))
        return
    directory = Path(raw)
    try:
        found = dumps(directory)
    except OSError as exc:
        emit(NAME, line(NAME, "fail", f"backup directory unreadable ({type(exc).__name__})"))
        return
    def snapshot():
        u = show(UNIT, "Result", "ExecMainStatus", "ExecMainExitTimestamp", "ActiveState")
        t = show(TIMER, "LastTriggerUSec", "NextElapseUSecRealtime", "ActiveState", "UnitFileState")
        u.update({"LastTriggerUSec": t.get("LastTriggerUSec"), "TimerNext": t.get("NextElapseUSecRealtime"),
                  "TimerActive": t.get("ActiveState"), "TimerEnabled": t.get("UnitFileState")})
        return u
    unit = snapshot()
    deferred = integrity_run(directory, found, unit, dt.datetime.now().timestamp()) if do_integrity else None
    if do_integrity:                                   # review r2: the run can take an hour; judge the state now
        try:
            found = dumps(directory)
        except OSError as exc:
            emit(NAME, line(NAME, "fail", f"backup directory unreadable ({type(exc).__name__})"))
            return
        unit = snapshot()
    timer = unit.get("TimerActive") or ""
    rec = read_integrity()
    current = None
    done = (rec or {}).get("last_completed") or {}
    if done.get("dump"):
        try:
            st = (directory / str(done["dump"])).stat()
            current = (st.st_size, st.st_mtime)
        except OSError:
            current = None
    gok = None
    if found:
        try:
            gok = (directory / globals_name(found[-1][0])).stat().st_size > 0
        except OSError:
            gok = False
    off = None
    host = os.environ.get("PALACE_BACKUP_OFFHOST_HOST", "")
    if host:
        off = read_offhost(host, os.environ.get("PALACE_BACKUP_OFFHOST_DIR", ""),
                           os.environ.get("PALACE_BACKUP_OFFHOST_UNIT", OFFHOST_UNIT_DEFAULT))
    state, fact = assess(found, dt.datetime.now().timestamp(), unit, timer, rec, current, gok, off)
    if deferred:
        fact += f" ({deferred})"
        state = "warn" if state == "ok" else state
    nxt = {"ok": "nothing",
           "warn": "owner palace lane: read the dump unit's journal, or run this check with --integrity",
           "fail": "owner palace lane: read the dump unit's journal; rerun the dump before the oldest one ages out"}[state]
    emit(NAME, line(NAME, state, fact, nxt))


if __name__ == "__main__":
    sys.exit(run(NAME, lambda: body("--integrity" in sys.argv[1:])))
