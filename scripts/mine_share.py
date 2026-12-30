#!/usr/bin/env python3
"""Mine the fleet share's Claude Code transcripts that reach this host no other way (row ebd7f627).

    mine_share.py [--share DIR] [--local DIR] [--state FILE] [--settle-min N] [--max N] [--max-checks N] [--dry-run]

    exit: 0 every posted file mined, skipped by the daemon, or nothing to do
          1 at least one mine failed, the daemon could not be asked, the state file could not be read, or a session
            is still deferred after a failed drawer check
          2 usage (including a share or local directory that is not there)

Lane hosts copy their ~/.claude/projects into <share>/<host>/<encoded launch dir>/<id>.jsonl. Most of those
sessions also reach this host through Syncthing and are mined from the local copy; this sweep takes only the
rest: a top-level <id>.jsonl whose id has no transcript under this host's projects dir. Skipped: launches
under ~/.cache (the probe dirs), subagent transcripts below <id>/, symlinks, Syncthing conflict copies
(<id>.sync-conflict-*.jsonl), and a file changed in the last --settle-min minutes (still being written; the
next run takes it).

Conflict copies are not sessions. Measured 2026-12-10: the 5 files that looked share-only (27-103 MB) were
conflict copies of one session mined here; 32 of their 45,754 records were not in its main transcript (10 of
them conversation turns). Mining them would re-file the whole session under five new paths. With them skipped,
the share held no transcript this host lacks: the timer is the guard for the day a host's sync stops covering
~/.claude.

Each file goes to POST /mine alone, in convos mode, blocking (so the exit code is the mine's), under the wing
the Stop hook would give it here: hook._launch_wing on ~/.claude/projects/<enc>/<id>.jsonl. One rule, one
copy of it. The POST is mine_source.post_body: the key read quietly from the daemon's env file, loopback
only, no proxy, no redirect.

Trust: the share is the same trust as ~/.claude/projects, whose paths the hooks post the same way. On the palace
host it is 0700 and this uid's; it may be an NFS export, whose server's same user (and root) can write it too, the
same administrative domain. The checks here (an absolute root with no link in it, each file resolving to itself
below it, no symlinked file or directory) are made before the POST; the daemon opens the path later, so a writer
with that access could still swap an entry in between. That writer could also edit ~/.claude/projects.

A share that cannot be read (a soft NFS mount whose server is away answers with an I/O error) is one line and exit
1, so the unit's bounded retry runs; nothing is recorded.

A session the palace already holds is not posted (2026-12-23, Flow 26ac2563: a transcript moved off this host
after its drawers were confirmed left its id with no local file, and this sweep re-filed lane hosts' stale copies
of it under share paths, 27994 and 64305 duplicate drawers). Before a post the sweep asks the daemon's
/status/source for the drawers at the session's own transcript path, ~/.claude/projects/<enc>/<id>.jsonl, where
the Stop hook files them; any drawer there is a skip, and a count the daemon cannot give is a failure, not a mine. The checks run inside
the post loop: at most --max-checks per run (default 50), and an unreachable daemon stops the run at the first
one, recording that check as failed (a request refused before sending, for an off-host daemon URL, stops the
run before any check). A held session is remembered per session id for HELD_RECHECK_S (6 h) and then asked again, through
whichever of its copies comes first, so a session whose drawers go away is mined again; a failed check backs that
session off for FAIL_BACKOFF_S (3 h) without using the run's checks (the run still exits 1 while any session's
backoff lasts, read from the check records, whether or not its file is a candidate this run). Every check is recorded with its time,
whatever it found (a count, a failure, or none and then a mine, failed or not), at the time the check returned. Each run checks the candidates
in one order, oldest first: the time of a session's last check, or, for one never asked, when this sweep first
saw a copy of it (``_first_seen`` in the state file, persisted; a check time in the future counts as never asked,
and a first-seen time in the future is restamped). So failing sessions and mined ones whose files keep changing go
behind the rest, a session asked earlier goes before sessions first seen after that check, and new copies whose
files keep old mtimes go behind every session already waiting, however fast they come (Flow 58796d03; xreview r6
at ecc1f511 on #435). A session's first-seen time goes when no copy of it is left in the share.

A state file that is there but cannot be read or parsed stops a real run (exit 1, nothing asked or posted, the
file left for a person): starting empty would forget which sessions were mined from which copy and post their
other copies again. A dry run goes on from empty and says so.

Limit: the mined record is written after the daemon answers. A mine that succeeds while the state write fails (or
the run is killed between the two), or one the daemon took whose answer never came back (the connection dropped),
leaves no record; if that copy then disappears, another host's copy could be mined again under its own path. A
write failure stops the run and says so; the sweep cannot close the gap alone (the daemon has no session identity
across paths).
That also covers a session archived to the disks host, which happens only after its drawers there are counted. A
session mined from one host's copy (in the state file) is not mined again from another's, nor one whose copy the
daemon queued for its drain (the drain files those drawers under the share path, which the drawer check does not
read); a copy with a record of its own is still mined again when it changes. One run takes one copy of a
session: the oldest.

A queued copy whose share file has gone (not there at all; any other stat failure keeps the hold) is reconciled
with the drain's own answer for that path, GET /mine/drain-state (Flow 26367afd; pd#437 r1 #3, CodeRabbit on
1f3745ff), before any check or post:
  - pending, active or unknown: the drain may still file it; it keeps holding and is asked again next run;
  - done or dropped with drawers filed under that share path: the session is in the palace from that copy; the
    record becomes a mined one (asked no more), so a sibling is not mined a second time;
  - done or dropped with no drawers under it: the drain filed nothing from it; the record goes and its siblings are
    released, every time (the one-release bound of xreview r2 #2 is gone with the guess it bounded);
  - no usable answer: it keeps holding and the run exits 1. A dry run asks and writes nothing; one with no key
    cannot ask, so it holds.
The record changed is saved before any check or post; a save that fails stops the run.

A mined record is a receipt: it vetoes the session's other copies, and its own file while unchanged. Every
RECEIPT_RENEW_S (24 h) it is renewed against the drawers it stands for, for a session with a copy among this run's
candidates, at most --max-renewals per run (default 20), the longest unconfirmed first, through the same
GET /mine/drain-state (Flow 58796d03; CodeRabbit (b) on pd#435):
  - drawers under its path: renewed;
  - none, and the drain says pending, active or unknown: it stands, and is asked again next run;
  - none, and the drain says done or dropped: the receipt goes, and the session may be mined again from its
    oldest copy (a drawer check at its own transcript path still comes first);
  - no usable answer: it stands and the run exits 1.
A mine, or a queued copy found to have drawers, confirms its receipt at that moment. A dry run asks and writes
nothing.

Limits, each with its own row (xreview r1 on #437):
  - A /mine skip that means "already mined from this path" records no ownership, so a later sibling can be mined
    under another path: Flow 28b20196.
  - Copies of one session under differently encoded project dirs check different home paths; a daemon lookup by
    session id over all paths would close it: Flow 104ffdd8.

A file mined with rc 0 is recorded by (size, mtime_ns) in the state file (0600) and not posted again until
it changes. The miner is idempotent anyway (file_already_mined with check_mtime), so the state only saves a
subprocess and the mine lock per settled file per run.

A file the daemon answers 202 queued (an oversized transcript it mines in pieces through its drain) is recorded as
queued, not mined: it is left alone for QUEUED_RECHECK_S (6 h), so a few oversized files cannot take every run's
--max posts, and then posted again (a drain that dropped it is retried; one that finished makes it a quick skip),
or at once if it changes.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "clients"))

import hook  # noqa: E402
from mine_source import REFUSED, daemon_url_ok, get_json, guarded, load_key, post_body, say, shown  # noqa: E402

WHO = "mine_share"
_CONFLICT = ".sync-conflict-"  # Syncthing's conflict-copy infix
CHECK_TIMEOUT_S = 30.0  # urllib socket timeout for one /status/source read (per blocking read, not a deadline)
HELD_RECHECK_S = 6 * 3600.0  # a session found held is asked again after this, through any of its copies
FAIL_BACKOFF_S = 3 * 3600.0  # a session whose check failed waits this long, so later sessions get the checks
QUEUED_RECHECK_S = 6 * 3600.0  # a file the daemon queued for its drain is posted again after this (or on a change)
_DRAIN_STATES = frozenset({"pending", "active", "done", "dropped", "unknown"})  # GET /mine/drain-state (26367afd)
RECEIPT_RENEW_S = 24 * 3600.0  # a mined record is renewed against its drawers this often (Flow 58796d03)
_FIRST_SEEN = "_first_seen"  # state key: {session id: when this sweep first saw a copy of it} (Flow 58796d03)
_RECEIPTS = "_receipts"  # state key: {share path: when its mined record was last confirmed against its drawers}
_CHECKS = "_checks"  # state key: {session id: {"asked": t[, "held": n | "failed": true]}}; mined entries are paths
TIMEOUT_S = 3600.0  # urllib socket timeout: per blocking read, not a whole-request deadline (the unit has that)
TAIL = 300


def _default_state() -> Path:
    base = os.environ.get("STATE_DIRECTORY") or str(Path.home() / ".local" / "state" / "palace-share-mine")
    return Path(base) / "mined.json"


def _queued_recently(entry, st: os.stat_result, now: float) -> bool:
    """A queued record ({"queued": [size, mtime_ns], "at": t}) for this very file, inside QUEUED_RECHECK_S. A
    time that is not a number, or in the future, does not count (a clock that went back must not hold it)."""
    if not isinstance(entry, dict) or entry.get("queued") != [st.st_size, st.st_mtime_ns]:
        return False
    at = entry.get("at")
    return type(at) in (int, float) and 0 <= now - at < QUEUED_RECHECK_S


def _load_state(path: Path) -> dict | None:
    """The state, {} when there is none yet, or None when a file is there and cannot be read or is not a state."""
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        say(f"{WHO}: state {path} unreadable ({type(exc).__name__})", err=True)
        return None
    if not isinstance(doc, dict):
        say(f"{WHO}: state {path} is not a state (a JSON {type(doc).__name__})", err=True)
        return None
    return doc


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".mined.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=0, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _is_probe(enc: str, cache_enc: str) -> bool:
    return enc == cache_enc or enc.startswith(cache_enc + "-")


def candidates(share: Path, local: Path, settle_s: float, now: float) -> list[tuple[float, Path, str, os.stat_result]]:
    """(mtime, path, wing, stat) for every share-only, settled, top-level transcript, oldest first."""
    local_ids = {p.name for p in local.glob("*/*.jsonl")}
    cache_enc = hook._encode_like_claude(str(Path.home() / ".cache"))
    hook_root = Path.home() / ".claude" / "projects"
    out = []
    for host in sorted(p for p in share.iterdir() if p.is_dir() and not p.is_symlink()):
        for proj in sorted(p for p in host.iterdir() if p.is_dir() and not p.is_symlink()):
            if _is_probe(proj.name, cache_enc):
                continue
            for f in sorted(proj.glob("*.jsonl")):
                if f.is_symlink() or not f.is_file() or f.name in local_ids or _CONFLICT in f.name:
                    continue
                if os.path.realpath(f) != str(f):  # a link anywhere on the way, or a path that left the root
                    say(f"{WHO}: {f} does not resolve to itself; skipped", err=True)
                    continue
                st = f.stat()
                if now - st.st_mtime < settle_s:
                    continue
                # the path the Stop hook would see here; _launch_wing reads /.claude/projects/<enc>/ from it, so it
                # is built from the home dir, never from --local (the 2026-12-10 control found that)
                wing = hook._launch_wing(str(hook_root / proj.name / f.name))
                if not wing:
                    say(f"{WHO}: no wing for {f}; skipped", err=True)
                    continue
                out.append((st.st_mtime, f, wing, st))
    out.sort(key=lambda t: (t[0], str(t[1])))
    return out


def _now() -> float:
    return time.time()


def _usable_time(at, now: float) -> bool:
    """Whether ``at`` is a recorded time to go by: an int or float (not a bool), finite, and not in the future. NaN
    compares false with everything and -inf is before every time, so neither can order a session or age an entry
    (nebula r1 on #496); a time in the future would hold one for as long as the clock is behind."""
    return type(at) in (int, float) and math.isfinite(at) and at <= now


def _age(now: float, at) -> float:
    """Seconds since ``at`` (a recorded time), or infinity when there is no usable one (absent, not a number, not
    finite, or in the future: a clock that went back must not make an entry last for ever)."""
    if not _usable_time(at, now):
        return float("inf")
    return now - at


def _last_asked(checks_state: dict, sid: str, now: float, arrived: float = float("-inf")) -> float:
    """The session's place in the check order: when its drawers were last asked about, or, never asked (or no
    usable time), ``arrived``: when this sweep first saw a copy of it (the persisted ``_first_seen`` time, not the
    file's mtime: Flow 58796d03). A time in the future, or one not finite, is not usable, as in _age,
    or it would put the session behind every other for as long as the clock is behind. Ordering by one clock makes
    it first come, first served: a session asked earlier goes before sessions that arrived after that check, so
    neither failing sessions nor a stream of new ones can hold any session back for ever."""
    seen = checks_state.get(sid)
    at = seen.get("asked") if isinstance(seen, dict) else None
    return float(at) if _usable_time(at, now) else arrived


def _label(f: Path, wing: str, st: os.stat_result) -> str:
    return f"{f.parent.parent.name}/{f.parent.name}/{f.name} wing={wing} {st.st_size / 1048576:.1f} MB"


def _share_file_gone(path: str) -> bool:
    """True only when the file is not there (FileNotFoundError). Any other failure to stat it is no proof that the
    drain dropped its work, so the queued record keeps holding its siblings back."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _drain_verdict(path: str) -> tuple[int, str | None, int | None]:
    """(HTTP status, the drain's state for this share path, drawers filed under it), from GET /mine/drain-state
    (Flow 26367afd). The state is None when the daemon could not say; the count is None when it did not give one
    (a JSON true is an int subclass: not a count)."""
    status, doc = get_json("/mine/drain-state", {"path": path, "mode": "convos"}, timeout=CHECK_TIMEOUT_S, who=WHO)
    if status != 200 or not isinstance(doc, dict) or doc.get("state") not in _DRAIN_STATES:
        return status, None, None
    n = doc.get("drawers")
    return status, doc["state"], (n if type(n) is int and n >= 0 else None)


def _as_mined(entry: dict) -> list:
    """A queued record turned into a mined one: its queued witness, or [-1, -1] (no file has that size)."""
    q = entry.get("queued")
    return list(q) if isinstance(q, list) and len(q) == 2 else [-1, -1]


def _backed_off(seen: dict, now: float) -> bool:
    """True while a session's last drawer check failed less than FAIL_BACKOFF_S ago."""
    return seen.get("failed") is True and _age(now, seen.get("asked")) < FAIL_BACKOFF_S


def _held_drawers(f: Path) -> tuple[int, int | None, str]:
    """(HTTP status, drawers the palace holds from this session's own transcript path, that path). The count is
    None when the daemon could not say (status 0 = not asked at all). The path is the one the Stop hook mines here,
    built from the home dir like the wing (never from --local)."""
    own = str(Path.home() / ".claude" / "projects" / f.parent.name / f.name)
    status, doc = get_json("/status/source", {"path": own}, timeout=CHECK_TIMEOUT_S, who=WHO)
    n = (doc or {}).get("drawers")
    if status != 200 or type(n) is not int or n < 0:  # JSON true is an int subclass: not a count
        return status, None, own
    return status, n, own


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="mine_share.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--share", default="/srv/fleet/transcripts")
    ap.add_argument("--local", default=str(Path.home() / ".claude" / "projects"))
    ap.add_argument("--state", default=None)
    ap.add_argument("--settle-min", type=float, default=60.0)
    ap.add_argument("--max", type=int, default=10, help="posts per run (default 10)")
    ap.add_argument("--max-checks", type=int, default=50, help="drawer checks per run (default 50)")
    ap.add_argument("--max-renewals", type=int, default=20, help="receipt renewals per run (default 20)")
    ap.add_argument("--dry-run", action="store_true")
    try:
        args = ap.parse_args(argv[1:])
    except SystemExit as exc:
        return 2 if exc.code else 0
    # The key is read and registered for redaction before any line with variable text (xreview r6 on #382). A dry
    # run sends nothing, so it goes on without one; a real run stops here.
    have_key = load_key(WHO) is not None
    if not have_key and not args.dry_run:
        return 1
    # a request refused before sending is no check: refuse here, so a status 0 in the loop means "asked, no answer"
    # and is recorded as a failed check (xreview r1 #2 on pd#437)
    if have_key and not daemon_url_ok(WHO):
        return 1
    share, local = Path(args.share), Path(args.local)
    for name, d in (("share", share), ("local", local)):
        try:
            is_dir = d.is_dir()
        except OSError as exc:  # EIO from a soft NFS mount whose server is away: a retry, not a usage error
            say(f"{WHO}: --{name} {d} could not be read: {type(exc).__name__}: {exc.strerror}", err=True)
            return 1
        if not is_dir:
            say(f"{WHO}: --{name} {d} is not a directory", err=True)
            return 2
    # The daemon opens the path we send, so it must be absolute and mean what it says: the root given by its real
    # path (no link on the way), each file resolving to itself below it (candidates()).
    if not share.is_absolute() or os.path.realpath(share) != str(share):
        say(f"{WHO}: --share {share} must be an absolute path with no link in it (real path: "
              f"{os.path.realpath(share)})", err=True)
        return 2
    state_path = Path(args.state) if args.state else _default_state()
    state = _load_state(state_path)
    if state is None:
        if not args.dry_run:
            say(f"{WHO}: stopping; nothing asked or posted (move the file aside to start empty)", err=True)
            return 1
        say(f"{WHO}: dry run: going on from an empty state", err=True)
        state = {}

    try:
        found = candidates(share, local, args.settle_min * 60, _now())
    except OSError as exc:  # a soft NFS mount whose server is away; retried by the unit, nothing recorded
        say(f"{WHO}: the share or the local projects dir could not be read: {type(exc).__name__}: {exc.strerror}",
            err=True)
        return 1
    mined = failed = skipped = deferred = 0
    mined_from: dict[str, set[str]] = {}  # id -> share copies this sweep mined
    receipts = state.get(_RECEIPTS)
    if not isinstance(receipts, dict):
        receipts = state[_RECEIPTS] = {}
    gone_queued: list[str] = []
    for recorded in list(state):
        if recorded.startswith("/"):
            if isinstance(state[recorded], dict) and _share_file_gone(recorded):
                gone_queued.append(recorded)  # holds until the drain says otherwise (below)
            mined_from.setdefault(Path(recorded).name, set()).add(recorded)
    # A queued copy whose share file has gone is reconciled with the drain's own state for that path, not released
    # on its absence (Flow 26367afd; pd#437 r1 #3, CodeRabbit on 1f3745ff): see the module docstring.
    reconciled = False
    for recorded in gone_queued:
        if not have_key:  # a dry run with no key cannot ask; the record holds
            say(f"  {recorded}: queued and its share file gone; not reconciled (no key)")
            continue
        status, verdict, n = _drain_verdict(recorded)
        if status == REFUSED:
            return 1  # not sent: as on the drawer check
        # An unusable answer fails the run before the hold shortcut (CodeRabbit 5087713641): a hold state with a
        # missing, null, negative or boolean count holds too, but is not a good answer.
        if verdict is None or n is None:
            failed += 1
            say(f"{WHO}: {recorded}: queued and its share file gone, and the drain's state for it could not be read "
                f"(status {status}); it keeps holding", err=True)
            if status == 0:
                break  # sent and no answer: the rest would fail the same way
            continue
        if verdict in ("pending", "active", "unknown"):
            say(f"  holding {recorded}: queued and its share file gone, and the drain says {verdict}")
            continue
        if n > 0:
            state[recorded] = _as_mined(state[recorded])
            receipts[recorded] = _now()  # confirmed against its drawers just now
            say(f"  {recorded}: queued and its share file gone; the drain filed {n} drawers under it ({verdict}), "
                f"so it counts as mined")
        else:
            del state[recorded]
            mined_from[Path(recorded).name].discard(recorded)
            say(f"  released {recorded}: queued and its share file gone, and the drain {verdict} it with no drawers")
        reconciled = True
    # A mined record is a receipt: it vetoes the session's other copies and its own unchanged file. It is renewed
    # against the drawers it stands for (Flow 58796d03; CodeRabbit (b) on pd#435): see the module docstring.
    now = _now()
    found_ids = {f.name for _, f, _, _ in found}
    due = [r for r in state if r.startswith("/") and isinstance(state[r], list) and Path(r).name in found_ids
           and _age(now, receipts.get(r)) >= RECEIPT_RENEW_S]
    due.sort(key=lambda r: now - _age(now, receipts.get(r)))  # the longest unconfirmed first
    renewals = 0
    for recorded in due:
        if not have_key:  # a dry run with no key cannot ask; the receipt stands
            say(f"  {recorded}: receipt due for renewal; not asked (no key)")
            break
        if renewals >= max(args.max_renewals, 0):
            say(f"{WHO}: receipt-renewal cap ({args.max_renewals}) reached; the rest wait for the next run")
            break
        renewals += 1
        status, verdict, n = _drain_verdict(recorded)
        if status == REFUSED:
            return 1  # not sent: as on the drawer check
        if verdict is None or n is None:
            failed += 1
            say(f"{WHO}: {recorded}: its receipt could not be renewed: the drawers under it could not be read "
                f"(status {status}); it stands", err=True)
            if status == 0:
                break  # sent and no answer: the rest would fail the same way
            continue
        if n > 0:
            receipts[recorded] = _now()
            say(f"  renewed the receipt for {recorded}: {n} drawers under it")
        elif verdict in ("pending", "active", "unknown"):
            say(f"  holding the receipt for {recorded}: no drawers under it, and the drain says {verdict}")
            continue
        else:
            del state[recorded]
            receipts.pop(recorded, None)
            mined_from[Path(recorded).name].discard(recorded)
            say(f"  released {recorded}: its receipt stands for no drawers now (the drain {verdict} it), so the "
                f"session may be mined again")
        reconciled = True
    for r in [r for r in receipts if not isinstance(state.get(r), list)]:
        del receipts[r]  # a receipt time outlives no receipt
        reconciled = True
    if reconciled and not args.dry_run:
        try:
            _save_state(state_path, state)
        except OSError as exc:
            say(f"{WHO}: state {state_path} not written: {type(exc).__name__}: {exc.strerror}; stopping", err=True)
            return 1
    checks_state = state.get(_CHECKS)
    if not isinstance(checks_state, dict):
        checks_state = state[_CHECKS] = {}
    now = _now()
    taken: set[str] = set()
    todo = []
    for mtime, f, wing, st in found:
        if state.get(str(f)) == [st.st_size, st.st_mtime_ns]:
            continue
        if _queued_recently(state.get(str(f)), st, now):
            continue  # left to the daemon's drain for now (xreview r2 on #436)
        label = _label(f, wing, st)
        other = sorted(mined_from.get(f.name, set()) - {str(f)})
        # a queued copy counts too: the drain files its drawers under its share path (#436). A copy with a record of
        # its own is the one chosen before, refreshed when it changes, whatever other copies an older state holds
        # (CodeRabbit on 2a0aa18e: two such records would veto each other for ever)
        if other and str(f) not in state:
            how = "is queued for the daemon's drain" if isinstance(state.get(other[0]), dict) else "was mined"
            say(f"  skipped {label}: this session {how} from {other[0]}")
            continue
        if f.name in taken:
            say(f"  skipped {label}: an older copy of this session is taken this run")
            continue
        taken.add(f.name)
        todo.append((f, wing, st))
    # Fairness (xreview r3-r5 on #435): one clock for every candidate, the last check or else the file's arrival,
    # oldest first, so a run's checks rotate through all of them however many keep failing, stay held, keep
    # changing or keep arriving.
    # The clock for a session never asked is when this sweep first saw a copy of it, persisted, not its file's mtime
    # (Flow 58796d03, xreview r6 at ecc1f511 on #435): a copy keeps its old mtime, so a stream of copies with older
    # mtimes would go first. A time in the future is restamped; the record of a session never asked goes when no
    # copy of it is left in the share.
    # A time that is not finite (NaN, ±inf: a hand-edited or corrupt state file) is restamped too (nebula r1, #496).
    first_seen = state.get(_FIRST_SEEN)
    if not isinstance(first_seen, dict):
        first_seen = state[_FIRST_SEEN] = {}
    stamped = False
    for sid in sorted(found_ids):
        at = first_seen.get(sid)
        if not _usable_time(at, now):
            first_seen[sid] = now
            stamped = True
    for sid in [k for k in first_seen if k not in found_ids]:
        del first_seen[sid]
        stamped = True
    if stamped and not args.dry_run:
        try:
            _save_state(state_path, state)
        except OSError as exc:
            say(f"{WHO}: state {state_path} not written: {type(exc).__name__}: {exc.strerror}; stopping", err=True)
            return 1
    todo.sort(key=lambda t: _last_asked(checks_state, t[0].name, now, first_seen[t[0].name]))
    say(f"{WHO}: {len(todo)} to check (cap {args.max} posts, {args.max_checks} drawer checks)"
        f"{' [dry run]' if args.dry_run else ''}")

    posts = checks = 0
    # every session still backed off keeps the run failed, counted from the check records before the loop: the post
    # cap or the check cap can end the loop before it reaches a candidate (CodeRabbit on pd#437), and a session
    # whose file went unsettled or away is no candidate at all (xreview r1 #4 on pd#437). It stops counting when its
    # backoff ends.
    if have_key:
        deferred = sum(1 for seen in checks_state.values() if isinstance(seen, dict) and _backed_off(seen, now))
    for f, wing, st in todo:
        if posts >= max(args.max, 0):
            break
        label = _label(f, wing, st)
        if not have_key:  # a dry run with no key cannot ask; it says so instead of guessing
            posts += 1
            say(f"  would mine {label} (drawers not checked: no key)")
            continue
        sid = f.name
        seen = checks_state.get(sid) if isinstance(checks_state.get(sid), dict) else {}
        if type(seen.get("held")) is int and _age(now, seen.get("asked")) < HELD_RECHECK_S:
            skipped += 1
            say(f"  skipped {label}: the palace held {seen['held']} drawers from this session when last asked")
            continue
        if _backed_off(seen, now):  # counted in deferred before the loop
            say(f"  deferred {label}: its drawer check failed in the last {FAIL_BACKOFF_S / 3600:.0f} h")
            continue
        if checks >= max(args.max_checks, 0):
            say(f"{WHO}: drawer-check cap ({args.max_checks}) reached; the rest wait for the next run")
            break
        checks += 1
        status, held, own = _held_drawers(f)
        asked = _now()  # not the run's start: posts before this check may have taken hours (CodeRabbit)
        if status == REFUSED:
            # refused before sending (the env changed after the preflight): no check, nothing recorded, and every
            # later request would be refused the same way (xreview r2 #1 on pd#437)
            return 1
        if status == 503:
            # the daemon has no postgres backend: true of every session, so no session is recorded or backed off and
            # the run stops failed (CodeRabbit on b8cf2af6); a per-session answer such as 422 goes on below
            say(f"{WHO}: the daemon has no postgres backend (503 from /status/source); nothing checked", err=True)
            return 1
        if status == 0:
            # sent and no answer (refused connection, timeout): recorded, so this session backs off and the next run
            # asks another (xreview r1 #2 on pd#437); then stop, as every later check would fail the same way
            failed += 1
            checks_state[sid] = {"asked": asked, "failed": True}
            if not args.dry_run:
                try:
                    _save_state(state_path, state)
                except OSError as exc:
                    say(f"{WHO}: state {state_path} not written: {type(exc).__name__}: {exc.strerror}; stopping",
                        err=True)
                    return 1
            break
        # every check is recorded with its time, whatever it found (xreview r4 on #435: an empty check followed by a
        # failed mine left no time, so those sessions stayed first and took the checks every run)
        if held is None:
            failed += 1
            checks_state[sid] = {"asked": asked, "failed": True}
            say(f"{WHO}: {label}: the daemon could not say how many drawers {own} has; not mined", err=True)
        elif held:
            skipped += 1
            checks_state[sid] = {"asked": asked, "held": held}
            say(f"  skipped {label}: the palace holds {held} drawers from {own}")
        else:
            checks_state[sid] = {"asked": asked}
        if not args.dry_run:
            try:
                _save_state(state_path, state)
            except OSError as exc:
                say(f"{WHO}: state {state_path} not written: {type(exc).__name__}: {exc.strerror}; stopping", err=True)
                return 1
        if held is None or held:
            continue
        posts += 1
        if args.dry_run:
            say(f"  would mine {label}")
            continue
        status, doc = post_body({"dir": str(f), "mode": "convos", "wing": wing}, timeout=TIMEOUT_S, who=WHO)
        if status == REFUSED:
            return 1  # not sent: as on the check
        if status == 0:
            failed += 1
            break  # the daemon cannot be asked: the rest would fail the same way
        if status == 202 and doc is not None and doc.get("queued") is True:
            # The daemon took an oversized transcript into its drain, which mines it in pieces. Recorded as queued,
            # not mined: left alone for QUEUED_RECHECK_S so it does not take this run's --max budget every run
            # (xreview r2 on #436), then posted again (a dropped drain entry is retried; a finished one skips).
            skipped += 1
            state[str(f)] = {"queued": [st.st_size, st.st_mtime_ns], "at": _now()}
            try:
                _save_state(state_path, state)
            except OSError as exc:
                say(f"{WHO}: state {state_path} not written: {type(exc).__name__}: {exc.strerror}; stopping", err=True)
                return 1
            say(f"  queued {label}: {shown(doc.get('reason', ''), head=200)}")
            continue
        if status != 200 or doc is None:
            failed += 1
            say(f"{WHO}: {label}: daemon answered {status} {shown((doc or {}).get('detail', ''), head=200)}", err=True)
            continue
        if doc.get("skipped"):
            skipped += 1
            say(f"  skipped {label}: {shown(doc.get('reason', ''), head=200)}")
            continue
        rc = doc.get("returncode")
        if type(rc) is int and rc == 0:  # JSON false and 0.0 also == 0: neither is a mine's exit code (xreview r1)
            mined += 1
            state[str(f)] = [st.st_size, st.st_mtime_ns]  # its check record ({"asked": t}) stays: xreview r5
            receipts[str(f)] = _now()  # a receipt, confirmed by the mine itself (Flow 58796d03)
            try:
                _save_state(state_path, state)
            except OSError as exc:  # xreview r7: a state path that cannot be written (a directory, a full disk)
                say(f"{WHO}: state {state_path} not written: {type(exc).__name__}: {exc.strerror}; stopping", err=True)
                return 1
            say(f"  mined {label}: {shown(doc.get('stdout') or '', tail=TAIL)}")
        else:
            failed += 1
            say(f"{WHO}: {label}: mine rc {shown(rc, head=40)}: {shown(doc.get('stderr') or '', tail=TAIL)}", err=True)
    # counted again now: a backoff that ended during the run no longer keeps it failed (xreview r2 #3 on pd#437)
    if have_key:
        end = _now()
        deferred = sum(1 for seen in checks_state.values() if isinstance(seen, dict) and _backed_off(seen, end))
    if not args.dry_run:
        say(f"{WHO}: mined {mined} skipped {skipped} failed {failed}"
            + (f" deferred {deferred} (a drawer check failed in the last {FAIL_BACKOFF_S / 3600:.0f} h)" if deferred else ""))
    # a session still deferred on a failed check keeps the run failed, so the unit's retry cannot clear that
    # signal while the checks still cannot be made (CodeRabbit on 2a0aa18e)
    return 1 if failed or deferred else 0


if __name__ == "__main__":
    sys.exit(guarded(main, sys.argv, WHO))
