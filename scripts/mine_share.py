#!/usr/bin/env python3
"""Mine the fleet share's Claude Code transcripts that reach this host no other way (row ebd7f627).

    mine_share.py [--share DIR] [--local DIR] [--state FILE] [--settle-min N] [--max N] [--dry-run]

    exit: 0 every posted file mined, skipped by the daemon, or nothing to do
          1 at least one mine failed, or the daemon could not be asked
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
import os
import sys
import tempfile
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "clients"))

import hook  # noqa: E402
from mine_source import guarded, load_key, post_body, say, shown  # noqa: E402

WHO = "mine_share"
_CONFLICT = ".sync-conflict-"  # Syncthing's conflict-copy infix
QUEUED_RECHECK_S = 6 * 3600.0  # a file the daemon queued for its drain is posted again after this (or on a change)
TIMEOUT_S = 3600.0  # urllib socket timeout: per blocking read, not a whole-request deadline (the unit has that)
TAIL = 300


def _default_state() -> Path:
    base = os.environ.get("STATE_DIRECTORY") or str(Path.home() / ".local" / "state" / "palace-share-mine")
    return Path(base) / "mined.json"


def _now() -> float:
    return time.time()


def _queued_recently(entry, st: os.stat_result, now: float) -> bool:
    """A queued record ({"queued": [size, mtime_ns], "at": t}) for this very file, inside QUEUED_RECHECK_S. A
    time that is not a number, or in the future, does not count (a clock that went back must not hold it)."""
    if not isinstance(entry, dict) or entry.get("queued") != [st.st_size, st.st_mtime_ns]:
        return False
    at = entry.get("at")
    return type(at) in (int, float) and 0 <= now - at < QUEUED_RECHECK_S


def _load_state(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        say(f"{WHO}: state {path} unreadable ({type(exc).__name__}); starting empty", err=True)
        return {}
    return doc if isinstance(doc, dict) else {}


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


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="mine_share.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--share", default="/srv/fleet/transcripts")
    ap.add_argument("--local", default=str(Path.home() / ".claude" / "projects"))
    ap.add_argument("--state", default=None)
    ap.add_argument("--settle-min", type=float, default=60.0)
    ap.add_argument("--max", type=int, default=10, help="posts per run (default 10)")
    ap.add_argument("--dry-run", action="store_true")
    try:
        args = ap.parse_args(argv[1:])
    except SystemExit as exc:
        return 2 if exc.code else 0
    # The key is read and registered for redaction before any line with variable text (xreview r6 on #382). A dry
    # run sends nothing, so it goes on without one; a real run stops here.
    if load_key(WHO) is None and not args.dry_run:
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

    try:
        found = candidates(share, local, args.settle_min * 60, _now())
    except OSError as exc:  # a soft NFS mount whose server is away; retried by the unit, nothing recorded
        say(f"{WHO}: the share or the local projects dir could not be read: {type(exc).__name__}: {exc.strerror}",
            err=True)
        return 1
    now = _now()
    todo = []
    for mtime, f, wing, st in found:
        if state.get(str(f)) == [st.st_size, st.st_mtime_ns]:
            continue
        if _queued_recently(state.get(str(f)), st, now):
            continue  # left to the daemon's drain for now (xreview r2 on #436)
        todo.append((f, wing, st))
    say(f"{WHO}: {len(todo)} to mine (cap {args.max}){' [dry run]' if args.dry_run else ''}")

    mined = failed = skipped = 0
    for f, wing, st in todo[: max(args.max, 0)]:
        label = f"{f.parent.parent.name}/{f.parent.name}/{f.name} wing={wing} {st.st_size / 1048576:.1f} MB"
        if args.dry_run:
            say(f"  would mine {label}")
            continue
        status, doc = post_body({"dir": str(f), "mode": "convos", "wing": wing}, timeout=TIMEOUT_S, who=WHO)
        if status == 0:
            failed += 1
            break  # the daemon cannot be asked: the rest would fail the same way
        if status == 202 and doc is not None and doc.get("queued") is True:
            # The daemon took an oversized transcript into its drain, which mines it in pieces. Recorded as queued,
            # not mined: left alone for QUEUED_RECHECK_S so it does not take this run's --max budget every run
            # (xreview r2 on #436), then posted again (a dropped drain entry is retried; a finished one skips).
            skipped += 1
            state[str(f)] = {"queued": [st.st_size, st.st_mtime_ns], "at": now}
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
            state[str(f)] = [st.st_size, st.st_mtime_ns]
            try:
                _save_state(state_path, state)
            except OSError as exc:  # xreview r7: a state path that cannot be written (a directory, a full disk)
                say(f"{WHO}: state {state_path} not written: {type(exc).__name__}: {exc.strerror}; stopping", err=True)
                return 1
            say(f"  mined {label}: {shown(doc.get('stdout') or '', tail=TAIL)}")
        else:
            failed += 1
            say(f"{WHO}: {label}: mine rc {shown(rc, head=40)}: {shown(doc.get('stderr') or '', tail=TAIL)}", err=True)
    if not args.dry_run:
        say(f"{WHO}: mined {mined} skipped {skipped} failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(guarded(main, sys.argv, WHO))
