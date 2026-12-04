#!/usr/bin/env python3
"""CHECK palace-nvme-endurance: how much of the palace host's NVMe rated write endurance is used, how fast it is
being written, and roughly how many days remain at that rate.

2026-11-29 (Flow 02bdcda0): the palace host's root NVMe, which also holds the database's data directory and WAL,
read 94% of its rated endurance used, critical_warning 4 (reliability degraded) and ~300 GB/day written, about
40 days from its rating, while nothing showed it. This puts the days-left number on the plan.

Two units, so that nothing here runs as root and nothing escalates (review #366 r1):
- ``palace-nvme-smart.service`` (system, root, sandboxed: read-only system, read access to ``DEVICE`` only, no
  network) writes smartctl's JSON for ``DEVICE`` to ``SOURCE`` at 07:10;
- this check (user unit, 07:15, sandboxed, ``NoNewPrivileges``) reads that file. It appends one sample to
  ``<checks dir>/palace-nvme-endurance.history`` and reports the write rate against the sample nearest 24 h
  before, at least ``MIN_SPAN_H`` back.

The device and the model are fixed here and must match the report: a renumbered or replaced drive fails closed
(a new drive is a code change and starts a new history). A counter that goes down starts a new epoch: samples
from before the reset are dropped, never mixed with the new counter.

Days left is an ESTIMATE: the rated total is extrapolated as written / (percentage_used / 100), and drives often
run past 100%. It is a planning number, not a failure date.

- **fail**: the report is missing, older than ``MAX_AGE_S``, unreadable, not for ``DEVICE``/``MODEL``, or smartctl
  exited non-zero; critical_warning is not 0 (each bit named); percentage used >= ``FAIL_PCT`` (97); the write
  rate >= ``FAIL_BYTES_DAY`` (1 TB/day).
- **warn**: percentage used >= ``WARN_PCT`` (80), fewer than ``WARN_DAYS`` (180) estimated days left, or no rate
  yet (first sample, a new epoch, or none ``MIN_SPAN_H`` back).
- **ok**: otherwise.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import checks_dir, emit, line, run

NAME = "palace-nvme-endurance"
DEVICE = "/dev/nvme0"                          # fixed: the system unit's argv names the same device
MODEL = "KINGSTON SNV3S1000G"                 # the drive this history belongs to (in since 2026-12-04, replacing the worn KXG50ZNV256G); a new drive is a code change
SOURCE = Path("/run/palace-nvme-endurance/smart.json")
MAX_AGE_S = 2 * 3600                            # written 07:10, read 07:15
UNIT_BYTES = 512_000                            # an NVMe "data unit" is 1000 sectors of 512 bytes
FAIL_PCT, WARN_PCT = 97, 80
FAIL_BYTES_DAY = 1_000_000_000_000
WARN_DAYS = 180
MIN_SPAN_H = 6
KEEP_DAYS = 60
CRIT_BITS = ("spare below threshold", "temperature", "reliability degraded", "read-only", "volatile backup failed")
NEXT = "owner palace lane: cut the write rate (Flow 02bdcda0); a new drive is a code change here (MODEL)"


def _text(value: object, limit: int = 80) -> str:
    return "".join(ch for ch in str(value) if ch.isalnum() or ch in " ._-/:=()")[:limit].strip()


def identity(doc: dict) -> None:
    """Raise ValueError unless the report is a clean smartctl run for DEVICE and MODEL."""
    meta = doc.get("smartctl") if isinstance(doc, dict) else None
    code = meta.get("exit_status") if isinstance(meta, dict) else None
    if not isinstance(code, int) or isinstance(code, bool):
        raise ValueError("smartctl exit status missing from the report")
    if code != 0:
        msgs = [m.get("string") for m in (meta.get("messages") or []) if isinstance(m, dict)]
        raise ValueError(f"smartctl exited {code}" + (f": {_text('; '.join(map(str, msgs)), 160)}" if msgs else ""))
    name = (doc.get("device") or {}).get("name") if isinstance(doc.get("device"), dict) else None
    if name != DEVICE:
        raise ValueError(f"report is for {_text(name) or 'no device'}, not {DEVICE}")
    if doc.get("model_name") != MODEL:
        raise ValueError(f"model is {_text(doc.get('model_name')) or 'missing'}, not {MODEL} (a new drive: update MODEL)")


def parse(doc: dict) -> dict:
    """The health fields this check uses; raises ValueError when a required one is missing."""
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
    out["model"] = _text(doc.get("model_name"), 40) or "?"
    return out


def crit_names(value: int) -> list[str]:
    names = [CRIT_BITS[i] for i in range(len(CRIT_BITS)) if value >> i & 1]
    return names + ([f"bits 0x{value & ~0x1f:x}"] if value & ~0x1f else [])


def epoch(history: list[dict], units: int) -> list[dict]:
    """The samples of the current counter epoch: in time order, everything after the last decrease (a reset),
    and nothing at all when ``units`` itself is below the newest sample."""
    seq = sorted(history, key=lambda s: s["t"])
    start = 0
    for i in range(1, len(seq)):
        if seq[i]["units"] < seq[i - 1]["units"]:
            start = i
    seq = seq[start:]
    if seq and units < seq[-1]["units"]:
        return []
    return seq


def rate(history: list[dict], now: float, units: int) -> tuple[float | None, float]:
    """(bytes per day or None, span in hours) against the current epoch's sample nearest 24 h before ``now`` that
    is at least MIN_SPAN_H old."""
    best = None
    for s in epoch(history, units):
        age_h = (now - s["t"]) / 3600
        if age_h < MIN_SPAN_H:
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
        (f"+{per_day / 1e9:.0f} GB/day over {span_h:.0f} h" if per_day is not None
         else f"rate: pending (no sample {MIN_SPAN_H} h back in this counter epoch yet)"),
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


def read_report(path: Path, now: float) -> dict:
    """smartctl's JSON from the system unit; raises ValueError when missing, stale, or not a clean run for DEVICE."""
    try:
        age = now - path.stat().st_mtime
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"no report at {path} (palace-nvme-smart.service has not run)") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"report unreadable ({type(exc).__name__})") from None
    if age > MAX_AGE_S:
        raise ValueError(f"report is {age / 3600:.1f} h old (palace-nvme-smart.service did not run)")
    if not isinstance(doc, dict):
        raise ValueError("report is not a JSON object")
    identity(doc)
    return doc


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
    now = time.time()
    try:
        doc = read_report(SOURCE, now)
        h = parse(doc)
    except ValueError as exc:
        emit(NAME, line(NAME, "fail", f"{DEVICE}: {exc}", NEXT))
        return
    path = _history_path()
    history = _load(path, now)
    units = h["data_units_written"]
    per_day, span_h = rate(history, now, units)
    state, fact = assess(h, per_day, span_h)
    try:
        # only the current counter epoch is kept: a reset drops what came before it
        _save(path, epoch(history, units) + [{"t": now, "units": units, "pct": h["percentage_used"]}])
    except OSError as exc:
        fact += f" [history not saved: {type(exc).__name__}]"
    emit(NAME, line(NAME, state, fact, NEXT if state != "ok" else "nothing"))


if __name__ == "__main__":
    sys.exit(run(NAME, body))
