#!/usr/bin/env python3
"""CHECK palace-refile-zero: would re-filing drawers under today's redaction rules change any of them?

A drawer filed before a redaction rule existed keeps what that rule would take (2026-12-26: a lane refiled 418 of
138,447 drawers, in 10 wings filed 12-01..12-15, which an older redactor had written; nothing noticed when the rules
grew). The write path already runs the full ``redact()``; this measures the drawers filed BEFORE a rule was added.

It is ``palace_secrets.py --refile`` as a dry run, nightly, judged by the SAME functions (``refile_scope``,
``refile_slice``, ``judge_refile``, ``full_redactor``, ``meta_redactor``): one rule set for this check and for the
lane's refile, the write path's. It never writes, never calls ``--commit``, and runs its session read-only.

1. **Window (a)**: every drawer filed in the trailing ``PALACE_REFILE_WINDOW_H`` hours (26). Any change is **fail**.
2. **Rotating slice (b)**: the drawers whose md5(id) first byte mod ``PALACE_REFILE_SLICES`` (7) is the UTC day
   number mod 7, so the whole palace is re-judged weekly; read in keyset pages until ``PALACE_REFILE_BUDGET_S``
   (2400 s), then stopped cleanly at a page boundary with how far it got. A change is **warn**, with the exact
   ``--refile --slice K/N`` command to run; a slice not read to its end is **warn** too (not a pass). A budget
   stop keeps where it stopped (the table and the last judged id, ``RESUME_FILE`` in the line dir, 0600, no text),
   and the slice's next run starts after it; a run that reads the slice to its end clears it, and the next starts
   at the top. Before, every run began at the slice's lowest id and a slice bigger than the budget never had its
   tail judged.
3. Counts only: per wing (``safe_label``) and per kind. Rows refused by the refile ("no split_total", "incomplete",
   "unplaced", "link") are counted apart and are not a failure.
4. A drawer that gains only ``code`` (the PIN pass) is information, counted on its own part of the line and never a
   warn, except in the full wings (``psec.FULL_WINGS``), where it counts like any other (Sen 2026-12-27). It is
   ``refile_select``, the refile's own rule: the suggested commands carry ``--as-check``, which reads the same list.

**ok**: both read to their end, 0 would change. The DSN is read in-process from the daemon env file, never argv.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import json
import os
import secrets
import string
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import palace_secrets as psec
from checklib import MAX_NEXT, checks_dir, emit, exc_reason, label, line, read_var, run, saved, unit_argv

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


# Where a slice stopped at its budget (the module docstring, item 2). Each run of a slice started at
# its lowest id, so a slice bigger than the budget had its tail never judged: seven runs of one slice stopped at the
# same place. A budget stop now keeps (table, last judged id) for that slice here, and the slice's next run starts
# after it; a run that reads the slice to its end clears it, so the one after starts at the top (the slice wraps).
# Kept per slice count: a point saved under another PALACE_REFILE_SLICES names another slice and is not used.
RESUME_FILE = "palace-refile-zero.resume.json"


def _read_points(path: Path, n: int) -> dict:
    """{slice: (table, id)} saved under ``n`` slices; {} when there is none, or the file cannot be read as such."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("slices") != n or not isinstance(data.get("points"), dict):
            return {}
        out = {}
        for key, point in data["points"].items():
            if (isinstance(point, list) and len(point) == 2 and point[0] in psec.TABLES
                    and isinstance(point[1], str) and key.isdigit() and int(key) < n):
                out[int(key)] = (point[0], point[1])
        return out
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def load_resume(path: Path, k: int, n: int):
    """The point slice ``k`` of ``n`` stopped at, or None (start at the top)."""
    return _read_points(path, n).get(k)


def save_resume(path: Path, k: int, n: int, point) -> bool:
    """Keep ``point`` for slice ``k`` (None clears it), the other slices' points as they are; the file replaced in one
    step, owner-only. False when it could not be written."""
    points = _read_points(path, n)
    if point is None:
        points.pop(k, None)
    else:
        points[k] = tuple(point)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        if not points:
            path.unlink(missing_ok=True)
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump({"slices": n, "points": {str(s): list(p) for s, p in sorted(points.items())}}, f)
        os.replace(tmp, path)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False


SKEW_STATE = "palace-secret-drawers.skew"  # secret_drawers' state file: the daemon runs an older redactor (#466)


def fake_secret() -> str:
    """A secret-shaped value built at run time (as needle_probe builds its fake AWS key); never written anywhere."""
    return "AKIA" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(16))


def positive_control(redact) -> bool:
    """True when ``redact`` takes a fake secret out: a zero from a redactor that cannot see is not evidence, and one
    that rewrites only the label beside the key, or only the key's case, has not taken it out."""
    key = fake_secret()
    text = f"aws_access_key_id = {key}"
    out = redact(text)  # a redactor that raises is the caller's: body() reports it by class (exc_reason)
    return out != text and key.lower() not in out.lower()


def _undated(r) -> bool:
    """A hit whose own filed_at is missing or unparseable: the window and --since never select it, --slice does."""
    meta = r[4] if isinstance(r[4], dict) else {}
    return psec._sd().filed(meta.get("filed_at")) is None


def _tally(found, passes, placeholder) -> tuple:
    """(Counter of wings, Counter of kinds, undated count, {label: raw wing}) of the rows a refile would change:
    labels, never values (the raw wing only feeds the suggested command, and only when it is plain)."""
    wings, raw = collections.Counter(), {}
    kinds = collections.Counter()
    undated = 0
    for r in found:
        lab = psec.safe_label(r[2] or "-", passes, placeholder)
        wings[lab] += 1
        raw.setdefault(lab, r[2] or "")
        kinds += r[5]
        undated += _undated(r)
    return wings, kinds, undated, raw


def _select(hits) -> tuple:
    """(the hits that count, how many gain only ``code`` and are left as filed), by the refile's own rule."""
    keep, _full, _only, skipped = psec.refile_select(list(hits), psec.SKIP_KIND, set(psec.FULL_WINGS))
    return keep, skipped


def measure(conn, now: dt.datetime, *, window_h=None, n=None, budget=None, page=None, resume_path=None) -> dict:
    """Both measurements on ``conn``; no palace write. A dict of counts and labels only. With ``resume_path`` the
    slice starts where its last run stopped at the budget; without it the slice is read from the top. Nothing is kept
    here: :func:`keep_resume` keeps where this run stopped, and ``body`` calls it only after the line is saved."""
    window_h = window_hours() if window_h is None else window_h
    n = slices() if n is None else n
    budget = budget_s() if budget is None else budget
    passes, placeholder = psec.strong_passes()
    out: dict = {"slice": today_slice(now, n), "slices": n, "window_h": window_h}

    args = type("A", (), {})()
    args.since = (now - dt.timedelta(hours=window_h)).isoformat(timespec="seconds")
    out["since"] = (now - dt.timedelta(hours=window_h)).astimezone().date().isoformat()
    args.until = None
    args.wing = None
    args.room = None
    refused_a, progress_a = collections.Counter(), {}
    found_a, read_a = psec.refile_scope(conn, args, refused_a, progress_a)
    found_a, skipped_a = _select(found_a)
    out["a"] = {"read": read_a, "found": len(found_a), "skipped": skipped_a, "refused": refused_a}
    out["a"]["wings"], out["a"]["kinds"], out["a"]["undated"], out["a"]["raw"] = _tally(found_a, passes, placeholder)

    refused_b, progress_b = collections.Counter(), {}
    kwargs = {} if page is None else {"page": page}
    start = load_resume(resume_path, out["slice"], n) if resume_path is not None else None
    hits_b = psec.refile_slice(
        conn, out["slice"], n, refused_b, progress_b, stop_at=time.monotonic() + budget, start=start, **kwargs
    )
    found_b, skipped_b = _select(hits_b.values())
    out["b"] = {
        "read": progress_b.get("rows", 0),
        "found": len(found_b),
        "skipped": skipped_b,
        "beyond": len({(r[0], r[1]) for r in found_b} - {(r[0], r[1]) for r in found_a}),  # the window has not
        "refused": refused_b,
        "stopped": bool(progress_b.get("stopped")),
        "complete": bool(progress_b.get("complete")),
        "resumed": start is not None,
        "resume_saved": True,
        # where the next run starts, kept by keep_resume() only after the line is saved (None: from the top)
        "next_point": progress_b.get("resume") if progress_b.get("stopped") else None,
    }
    out["b"]["wings"], out["b"]["kinds"], out["b"]["undated"], out["b"]["raw"] = _tally(
        found_b, passes, placeholder
    )
    return out


def keep_resume(m: dict, resume_path: Path) -> bool:
    """Keep where ``measure``'s slice read stopped (a budget stop) or clear it (read to its end); a run that did
    neither keeps the old point. Sets ``m["b"]["resume_saved"]`` and returns it. Called only once the run's line is
    saved: a point moved before that would skip pages whose hits no saved line names."""
    b = m["b"]
    if b["stopped"] or b["complete"]:
        b["resume_saved"] = save_resume(resume_path, m["slice"], m["slices"], b["next_point"])
    return b["resume_saved"]


def _counts(c: collections.Counter, limit: int = 6) -> str:
    items = c.most_common(limit)
    text = ", ".join(f"{label(k)}×{v}" for k, v in items)
    return text + (f", +{len(c) - limit} more" if len(c) > limit else "")


def _skewed() -> bool:
    """secret_drawers' state file exists: the daemon runs an older redactor than the disk (read only)."""
    try:
        return (checks_dir() / SKEW_STATE).exists()
    except OSError:
        return False


def _repair_next(m: dict) -> str:
    """The next field when a refile would change drawers: commands a lane can follow whole, each bounded (it was
    ``--since 2000-01-01``, which reads the whole palace into memory).

    The slice's hits get ``--slice K/N``, today's own slice: it judges just what the check counted, undated drawers
    included, a page at a time (left out when the window holds them all). The window's get ``--since`` the window's
    first day (local time, as --refile reads a naive stamp), so a run some hours later still covers it.

    The ``--wing`` filters (``--since`` alone takes them) name EVERY affected wing or none (CodeRabbit 5062651526): a
    filter that leaves a wing out leaves its hits behind after ``--commit``. A flag only for a wing whose printed
    label IS its name: a masked or altered label would put the raw (maybe secret-shaped) name on the line (Oracle r2
    N1). The name is bound with ``=``: a wing that starts with a hyphen would else be read as an option. The field is
    kept within ``MAX_NEXT`` by dropping the filters, never by cutting (CodeRabbit 5062651538).

    ``--as-check``: without it the refile would also write the code-only drawers this check leaves as filed."""
    a, b = m["a"], m["b"]
    head = "owner palace lane: " + ("restart palace-daemon, then " if _skewed() else "")
    window = f"palace_secrets.py --refile --as-check --since {m['since']}"
    piece = f"palace_secrets.py --refile --as-check --slice {m['slice'] + 1}/{m['slices']}"
    if a["found"] and b.get("beyond"):
        return f"{head}dry run `{window}` and `{piece}`, then each with `--commit`"  # 198 characters at most
    if not a["found"]:
        return f"{head}dry run `{piece}`, then the same with `--commit`"
    raw = a.get("raw", {})
    if all(raw.get(lab) == lab for lab in a["wings"]):
        nxt = f"{head}dry run `{window} {' '.join(f'--wing={w}' for w in sorted(raw))}`, then the same with `--commit`"
        if len(nxt) <= MAX_NEXT:
            return nxt
    return f"{head}dry run `{window}`, then the same with `--commit`"


def render(m: dict) -> str:
    """The one CHECK line for ``measure``'s result."""
    a, b = m["a"], m["b"]
    state = "ok"
    parts = [f"window {m['window_h']} h: read {a['read']}, {a['found']} would change"]
    if a["found"]:
        state = "fail"
        parts.append(f"wings {_counts(a['wings'])}; kinds {_counts(a['kinds'])}")
    if b["complete"]:
        tail = "read to its end" + (", resumed where its last run stopped" if b.get("resumed") else "")
        if not b.get("resume_saved", True):  # the old point stays: the next run resumes there, not at the top
            tail += "; its resume point could not be cleared"
    elif b["stopped"]:
        tail = "stopped at the budget" + (
            "; the next run of this slice resumes there" if b.get("resume_saved", True)
            else "; its resume point could not be saved"
        )
    else:
        tail = "not completed"
    parts.append(f"slice {m['slice'] + 1}/{m['slices']}: read {b['read']}, {b['found']} would change ({tail})")
    if b["found"]:
        state = "fail" if state == "fail" else "warn"
        parts.append(f"wings {_counts(b['wings'])}; kinds {_counts(b['kinds'])}")
    if (not b["complete"] or not b.get("resume_saved", True)) and state == "ok":
        state = "warn"
    if a.get("skipped") or b.get("skipped"):
        parts.append(
            f"code-only, left as filed (not a failure): {a.get('skipped', 0)} in the window, "
            f"{b.get('skipped', 0)} in the slice"
        )
    undated = a.get("undated", 0) + b.get("undated", 0)
    if undated:
        parts.append(f"{undated} of them have no filed_at (--since cannot select them, --slice does)")
    if a["read"] == 0:
        state = "warn" if state == "ok" else state
        parts.append("blind (window read 0 rows)")
    refused = a["refused"] + b["refused"]
    if refused:
        parts.append("refused (not a failure): " + ", ".join(f"{label(k)} {v}" for k, v in sorted(refused.items())))
    nxt = "owner palace lane"
    if a["found"] or b["found"]:
        nxt = _repair_next(m)
    elif a["read"] == 0:
        nxt = "owner palace lane: did the filed_at format or the window query change? read the table"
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
    try:
        redact = psec.full_redactor()  # mempalace importable before any connection
        proven = positive_control(redact)
    except Exception as exc:  # noqa: BLE001 -- the class (and a vault-locked hint) only
        emit(NAME, line(NAME, "fail", f"the redactor could not run ({exc_reason(exc)})", "owner palace lane"))
        return
    if not proven:
        emit(NAME, line(NAME, "fail", "blind: the redactor did not change a fake secret (positive control)",
                        "owner palace lane: mempalace.redact stopped matching"))
        return
    resume_path = checks_dir() / RESUME_FILE
    try:
        with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
            # a dry run; the session is set read-only (live PostgreSQL enforcement not verified here)
            conn.execute("SET default_transaction_read_only = on")
            conn.execute("SET statement_timeout = '300s'")
            m = measure(conn, dt.datetime.now(dt.timezone.utc), resume_path=resume_path)
    except Exception as exc:  # noqa: BLE001 -- the class only: an exception's text may hold drawer text
        emit(NAME, line(NAME, "fail", f"the refile dry run failed ({exc_reason(exc)})", "owner palace lane"))
        return
    emit(NAME, render(m))
    # The point moves only after the line is saved: an unsaved line, or a kill before this, leaves it where it was,
    # so the next run judges these pages again and names their hits on a saved line (pd#519 r1).
    if saved(NAME) and not keep_resume(m, resume_path):
        emit(NAME, render(m))  # the same line, now saying the point could not be saved


def _receipt() -> Path:
    return checks_dir() / "palace-refile-zero.receipt"


def write_receipt(invocation: str) -> None:
    """After this invocation's line is written: its $INVOCATION_ID, for ExecStopPost (as palace_secrets does)."""
    if invocation:
        with contextlib.suppress(OSError):
            _receipt().write_text(invocation, encoding="ascii")


def stopped_line(invocation: str, result: str, code: str, status: str) -> str | None:
    """ExecStopPost: None when this invocation wrote its line, else a fail line in systemd's words, so a kill
    never leaves yesterday's line current."""
    if invocation:
        with contextlib.suppress(OSError, ValueError):
            if _receipt().read_text(encoding="ascii") == invocation:
                return None
    elif result == "success":
        return None
    safe = "".join(c for c in f"{result} {code} {status}".strip() if c.isalnum() or c in " -_")[:80]
    return line(NAME, "fail", f"the service ended ({safe or 'no result'}) with no line from this run",
                "owner palace lane: read the unit's journal; the reads are budgeted (statement_timeout, "
                "PALACE_REFILE_BUDGET_S)")


USAGE = """\
usage: refile_zero.py             the nightly dry-run refile check; writes one CHECK line (never writes a drawer)
       refile_zero.py --stopped   ExecStopPost: a fail line if this invocation wrote none
       refile_zero.py --help | -h this text
"""


def main() -> int:
    invocation = os.environ.get("INVOCATION_ID", "")
    gate = unit_argv("refile_zero.py", sys.argv[1:], USAGE)
    if gate is not None:  # --help, or an argument the unit never passes: nothing starts
        return gate
    if sys.argv[1:] == ["--stopped"]:
        env = (os.environ.get(v, "") for v in ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS"))
        text = stopped_line(invocation, *env)
        if text:
            emit(NAME, text)
        return 0
    rc = run(NAME, body)
    if saved(NAME):  # only a confirmed save: else ExecStopPost must replace yesterday's line (CodeRabbit 5062651541)
        write_receipt(invocation)
    return rc


if __name__ == "__main__":
    sys.exit(main())
