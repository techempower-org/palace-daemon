#!/usr/bin/env python3
"""CHECK palace-refile-zero: would re-filing drawers under today's redaction rules change any of them?

A drawer filed before a redaction rule existed keeps what that rule would take (2026-12-26: a lane refiled 418 of
138,447 drawers, in 10 wings filed 12-01..12-15, which an older redactor had written; nothing noticed when the rules
grew). The write path already runs the full ``redact()``; this measures the drawers filed BEFORE a rule was added.

It is ``palace_secrets.py --refile`` as a dry run, nightly, judged by the SAME functions (``refile_scope``,
``refile_slice``, ``judge_refile``, ``full_redactor``): one rule set for this check and for the lane's refile. It
never writes, never calls ``--commit``, and runs its session read-only.

1. **Window (a)**: every drawer filed in the trailing ``PALACE_REFILE_WINDOW_H`` hours (26). Any change is **fail**.
2. **Rotating slice (b)**: the drawers whose md5(id) first byte mod ``PALACE_REFILE_SLICES`` (7) is the UTC day
   number mod 7, so the whole palace is re-judged weekly; read in keyset pages until ``PALACE_REFILE_BUDGET_S``
   (2400 s), then stopped cleanly at a page boundary with how far it got. A change is **warn**, with the exact
   ``--refile`` command a lane runs; a slice not read to its end is **warn** too (not a pass).
3. Counts only: per wing (``safe_label``) and per kind. Rows refused by the refile ("no split_total", "incomplete",
   "unplaced", "link") are counted apart and are not a failure.

**ok**: both read to their end, 0 would change. The DSN is read in-process from the daemon env file, never argv.
"""

from __future__ import annotations

import collections
import datetime as dt
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import palace_secrets as psec
from checklib import emit, exc_reason, label, line, read_var, run

NAME = "palace-refile-zero"


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    return psec._env_int(name, default, lo, hi)


def window_hours() -> int:
    return _env_int("PALACE_REFILE_WINDOW_H", 26, 1, 168)


def slices() -> int:
    return _env_int("PALACE_REFILE_SLICES", 7, 1, 64)


def budget_s() -> int:
    """The slice's time budget; the unit's TimeoutStartSec keeps 30 min beyond the maximum."""
    return _env_int("PALACE_REFILE_BUDGET_S", 2400, 60, 5400)


def today_slice(now: dt.datetime, n: int) -> int:
    return now.astimezone(dt.timezone.utc).date().toordinal() % n


def _tally(found, passes, placeholder) -> tuple:
    """(Counter of wings, Counter of kinds) of the rows a refile would change: labels, never values."""
    wings = collections.Counter(psec.safe_label(r[2] or "-", passes, placeholder) for r in found)
    kinds = collections.Counter()
    for r in found:
        kinds += r[5]
    return wings, kinds


def measure(conn, now: dt.datetime, *, window_h=None, n=None, budget=None, page=None) -> dict:
    """Both measurements on ``conn``; no write. A dict of counts and labels only."""
    window_h = window_hours() if window_h is None else window_h
    n = slices() if n is None else n
    budget = budget_s() if budget is None else budget
    passes, placeholder = psec.strong_passes()
    out: dict = {"slice": today_slice(now, n), "slices": n, "window_h": window_h}

    args = type("A", (), {})()
    args.since = (now - dt.timedelta(hours=window_h)).isoformat(timespec="seconds")
    args.until = None
    args.wing = None
    args.room = None
    refused_a, progress_a = collections.Counter(), {}
    found_a, read_a = psec.refile_scope(conn, args, refused_a, progress_a)
    out["a"] = {"read": read_a, "found": len(found_a), "refused": refused_a}
    out["a"]["wings"], out["a"]["kinds"] = _tally(found_a, passes, placeholder)

    refused_b, progress_b = collections.Counter(), {}
    kwargs = {} if page is None else {"page": page}
    found_b = psec.refile_slice(
        conn, out["slice"], n, refused_b, progress_b, stop_at=time.monotonic() + budget, **kwargs
    )
    out["b"] = {
        "read": progress_b.get("rows", 0),
        "found": len(found_b),
        "refused": refused_b,
        "stopped": bool(progress_b.get("stopped")),
        "complete": bool(progress_b.get("complete")),
    }
    out["b"]["wings"], out["b"]["kinds"] = _tally(found_b.values(), passes, placeholder)
    return out


def _counts(c: collections.Counter, limit: int = 6) -> str:
    items = c.most_common(limit)
    text = ", ".join(f"{label(k)}×{v}" for k, v in items)
    return text + (f", +{len(c) - limit} more" if len(c) > limit else "")


def render(m: dict) -> str:
    """The one CHECK line for ``measure``'s result."""
    a, b = m["a"], m["b"]
    state = "ok"
    parts = [f"window {m['window_h']} h: read {a['read']}, {a['found']} would change"]
    if a["found"]:
        state = "fail"
        parts.append(f"wings {_counts(a['wings'])}; kinds {_counts(a['kinds'])}")
    tail = "read to its end" if b["complete"] else ("stopped at the budget" if b["stopped"] else "not completed")
    parts.append(f"slice {m['slice'] + 1}/{m['slices']}: read {b['read']}, {b['found']} would change ({tail})")
    if b["found"]:
        state = "fail" if state == "fail" else "warn"
        parts.append(f"wings {_counts(b['wings'])}; kinds {_counts(b['kinds'])}")
    if not b["complete"] and state == "ok":
        state = "warn"
    refused = a["refused"] + b["refused"]
    if refused:
        parts.append("refused (not a failure): " + ", ".join(f"{label(k)} {v}" for k, v in sorted(refused.items())))
    nxt = "owner palace lane"
    if a["found"] or b["found"]:
        wings = [w for w, _n in (a["wings"] + b["wings"]).most_common(3)]
        flags = " ".join(f"--wing {w}" for w in wings)
        nxt = (
            "owner palace lane: dry run `palace_secrets.py --refile --since 2000-01-01 " + flags
            + "`, then the same with `--commit`"
        )
    elif not b["complete"]:
        nxt = "owner palace lane: raise PALACE_REFILE_BUDGET_S or PALACE_REFILE_SLICES"
    return line(NAME, state, "; ".join(parts), nxt)


def body() -> None:
    import psycopg

    env_file = Path(os.environ.get("PALACE_CHECKS_DSN_FILE") or "~/.config/palace-daemon/env").expanduser()
    dsn = read_var(env_file, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        emit(NAME, line(NAME, "fail", "no DSN in the daemon env file", "owner palace lane: set PALACE_CHECKS_DSN_FILE"))
        return
    psec.full_redactor()  # mempalace importable before any connection
    try:
        with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
            conn.execute("SET default_transaction_read_only = on")  # a dry run, enforced by the session
            conn.execute("SET statement_timeout = '300s'")
            m = measure(conn, dt.datetime.now(dt.timezone.utc))
    except Exception as exc:  # noqa: BLE001 -- the class only: an exception's text may hold drawer text
        emit(NAME, line(NAME, "fail", f"the refile dry run failed ({exc_reason(exc)})", "owner palace lane"))
        return
    emit(NAME, render(m))


def main() -> int:
    return run(NAME, body)


if __name__ == "__main__":
    sys.exit(main())
