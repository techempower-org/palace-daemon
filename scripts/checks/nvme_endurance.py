#!/usr/bin/env python3
"""CHECK palace-nvme-endurance: how much of the palace host's NVMe rated write endurance is used, how fast it is being
written, and roughly how many days remain at that rate.

2026-11-29 (Flow 02bdcda0): the palace host's root NVMe, which also holds the database's data directory and WAL,
read 94% of its rated endurance used, critical_warning 4 (reliability degraded) and ~300 GB/day written, about
40 days from its rating, while nothing showed it. This puts the days-left number on the plan.

Each run reads the controller's health log (``sudo -n smartctl -j -i -A <device>``, a fixed argv), appends one
sample to ``<checks dir>/palace-nvme-endurance.history`` (JSON lines: time, data units written, percentage used) and
reports the write rate against the sample nearest 24 h before (at least ``MIN_SPAN_H`` back; the oldest one
otherwise).

Days left is an ESTIMATE: the rated total is extrapolated as written / (percentage_used / 100), and drives often
run past 100%. It is a planning number, not a failure date.

- **fail**: the health log could not be read; critical_warning is not 0 (any bit: spare low, temperature,
  reliability degraded, read-only, backup failed); percentage used >= ``FAIL_PCT`` (97); the write rate >=
  ``FAIL_BYTES_DAY`` (1 TB/day).
- **warn**: percentage used >= ``WARN_PCT`` (80), or fewer than ``WARN_DAYS`` (180) estimated days left, or no rate
  yet (first sample, or none ``MIN_SPAN_H`` back).
- **ok**: otherwise.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import checks_dir, emit, line, run

NAME = "palace-nvme-endurance"
DEVICE = os.environ.get("NVME_ENDURANCE_DEVICE", "/dev/nvme0")
SMARTCTL = "/usr/sbin/smartctl"
UNIT_BYTES = 512_000  # an NVMe "data unit" is 1000 sectors of 512 bytes
FAIL_PCT, WARN_PCT = 97, 80
FAIL_BYTES_DAY = 1_000_000_000_000
WARN_DAYS = 180
MIN_SPAN_H = 6
KEEP_DAYS = 60
CRIT_BITS = ("spare below threshold", "temperature", "reliability degraded", "read-only", "volatile backup failed")
NEXT = "owner palace lane: cut the write rate (Flow 02bdcda0); a new drive is JP's (the JP Queue card for the drive)"


def parse(doc: dict) -> dict:
    """The fields this check uses, from smartctl's JSON; raises ValueError when a required one is missing."""
    log = doc.get("nvme_smart_health_information_log")
    if not isinstance(log, dict):
        raise ValueError("no nvme_smart_health_information_log")
    out = {}
    for key in ("critical_warning", "available_spare", "available_spare_threshold", "percentage_used",
                "data_units_written", "media_errors", "power_on_hours"):
        v = log.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"{key} missing or not a count")
        out[key] = v
    model = doc.get("model_name")
    out["model"] = "".join(ch for ch in str(model or "?") if ch.isalnum() or ch in " ._-")[:40].strip() or "?"
    return out


def crit_names(value: int) -> list[str]:
    names = [CRIT_BITS[i] for i in range(len(CRIT_BITS)) if value >> i & 1]
    return names + ([f"bits 0x{value & ~0x1f:x}"] if value & ~0x1f else [])


def rate(history: list[dict], now: float, units: int) -> tuple[float | None, float]:
    """(bytes per day or None, span in hours) against the sample nearest 24 h before ``now`` that is at least
    MIN_SPAN_H old; the oldest qualifying one when none is nearer. Samples whose units exceed ``units`` (another
    drive, or a reset) are ignored."""
    best = None
    for s in history:
        age_h = (now - s["t"]) / 3600
        if age_h < MIN_SPAN_H or s["units"] > units:
            continue
        if best is None or abs(age_h - 24) < abs((now - best["t"]) / 3600 - 24):
            best = s
    if best is None:
        return None, 0.0
    span_h = (now - best["t"]) / 3600
    return (units - best["units"]) * UNIT_BYTES / (span_h / 24), span_h


def assess(h: dict, per_day: float | None, span_h: float) -> tuple[str, str]:
    written = h["data_units_written"] * UNIT_BYTES
    pct = h["percentage_used"]
    days = None
    if per_day and per_day > 0 and pct > 0:
        rated = written / (pct / 100)
        days = max(0.0, (rated - written) / per_day)
    parts = [
        f"{DEVICE} ({h['model']}) {pct}% of rated endurance used",
        f"{written / 1e12:.1f} TB written",
        (f"+{per_day / 1e9:.0f} GB/day over {span_h:.0f} h" if per_day is not None else "rate: pending (no sample "
                                                                                      f"{MIN_SPAN_H} h back yet)"),
        (f"~{days:.0f} days to the rated total (estimate)" if days is not None else "days left: pending"),
        f"spare {h['available_spare']}% (threshold {h['available_spare_threshold']}%)",
        f"{h['media_errors']} media errors",
        f"{h['power_on_hours']} h on",
    ]
    if h["critical_warning"]:
        parts.insert(0, f"critical_warning {h['critical_warning']} ({', '.join(crit_names(h['critical_warning']))})")
    fact = ", ".join(parts)
    if h["critical_warning"] or pct >= FAIL_PCT or (per_day is not None and per_day >= FAIL_BYTES_DAY):
        return "fail", fact
    if pct >= WARN_PCT or per_day is None or (days is not None and days < WARN_DAYS):
        return "warn", fact
    return "ok", fact


def _history_path() -> Path:
    return checks_dir() / "palace-nvme-endurance.history"


def _load(path: Path, now: float) -> list[dict]:
    out = []
    try:
        rows = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for row in rows:
        try:
            s = json.loads(row)
            if isinstance(s.get("t"), (int, float)) and isinstance(s.get("units"), int) and now - s["t"] <= KEEP_DAYS * 86400:
                out.append({"t": float(s["t"]), "units": s["units"], "pct": s.get("pct")})
        except (ValueError, AttributeError):
            continue
    return out


def _save(path: Path, history: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(s, sort_keys=True) + "\n" for s in history), encoding="utf-8")
    os.replace(tmp, path)


def body() -> None:
    try:
        cp = subprocess.run(["sudo", "-n", SMARTCTL, "-j", "-i", "-A", DEVICE],
                            capture_output=True, text=True, timeout=60)
        h = parse(json.loads(cp.stdout))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        emit(NAME, line(NAME, "fail", f"{DEVICE}: health log unreadable ({type(exc).__name__})", NEXT))
        return
    now = time.time()
    path = _history_path()
    history = _load(path, now)
    per_day, span_h = rate(history, now, h["data_units_written"])
    state, fact = assess(h, per_day, span_h)
    try:
        _save(path, history + [{"t": now, "units": h["data_units_written"], "pct": h["percentage_used"]}])
    except OSError as exc:
        fact += f" [history not saved: {type(exc).__name__}]"
    emit(NAME, line(NAME, state, fact, NEXT if state != "ok" else "nothing"))


if __name__ == "__main__":
    sys.exit(run(NAME, body))
