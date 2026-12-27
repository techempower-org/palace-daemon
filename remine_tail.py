"""Re-mine a transcript's tail after its session ends (Flow b459078a).

A session on another host mines its transcript on every Stop hook, but the daemon mines the copy that
Syncthing has delivered *so far*. Bytes that arrive after the last Stop (the folder's watcher delay is
minutes) reach the palace only if something queues the file again, and no later hook comes. Measured on
the production palace host 2026-12-16: 53 of 564 transcripts the daemon had mined had grown since their
last mine and been quiet for 15 min or more, 7.5 MB in all (a median of 690 bytes each: the last turn).

This module is the pure half of a periodic pass that closes that gap. It reads only the daemon's own
witness map (``palace-daemon-mined-state.json``: what each mine read, captured before it spawned) and
``os.lstat`` of the files it names; there is no tree walk. It picks the transcripts whose file no longer
matches its witness, has been quiet long enough, and passes the same gates a hook mine would. ``main``
appends them to the pending-mines queue at the lowest priority, so the drain, and only the drain, mines
them, under every rule it already has (one mine at a time, the re-mine cooldown, the miner's cap, the
pause switches, the witness update).

Off unless ``PALACE_REMINE_TAIL=1``.
"""

from __future__ import annotations

import bisect
import math
import os
import stat as _stat
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

TRANSCRIPT_MODES = ("convos", "session")

# Why a stale transcript was not queued this pass. Every reason is a counter in the pass status.
SKIP_REASONS = (
    "quiet",  # written less than PALACE_REMINE_QUIET_S ago: its own hooks still cover it
    "backoff",  # queued recently and the file has not changed since: the mine is pending or failed
    "excluded",  # a gate a hook mine would apply refuses it (path shape, suffix, symlink, size, mode)
    "over_cap",  # larger than the miner's own size cap: the miner would read nothing
    "no_wing",  # no wing recorded and no drawer of this file to take one from
    "wing_ambiguous",  # its drawers sit in more than one wing: never guessed
    "missing",  # the file is gone
)


def _env_float(env, name: str, default: float, minimum: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return max(minimum, value)


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    interval_s: float = 600.0
    quiet_s: float = 1800.0
    max_files: int = 5
    max_bytes: int = 256 * 1024 * 1024
    scan_s: float = 2.0

    @property
    def backoff_s(self) -> float:
        """How long a queued file is left alone while it stays unchanged."""
        return max(3 * self.interval_s, 3600.0)


def config_from_env(env=None) -> Config:
    """The pass's settings; a bad value falls back to its default, never to "unbounded"."""
    env = os.environ if env is None else env
    return Config(
        enabled=(env.get("PALACE_REMINE_TAIL") or "").strip() == "1",
        interval_s=_env_float(env, "PALACE_REMINE_INTERVAL_S", 600.0, 60.0),
        quiet_s=_env_float(env, "PALACE_REMINE_QUIET_S", 1800.0, 0.0),
        max_files=int(_env_float(env, "PALACE_REMINE_MAX_FILES", 5, 1)),
        max_bytes=int(_env_float(env, "PALACE_REMINE_MAX_BYTES", 256 * 1024 * 1024, 1)),
        scan_s=_env_float(env, "PALACE_REMINE_SCAN_S", 2.0, 0.05),
    )


def file_signature(st) -> tuple:
    return (st.st_size, st.st_mtime, st.st_ino)


def witness_differs(rec: dict, st) -> bool:
    """True when the file is not the one the last mine read.

    The inverse of the drain's unchanged check, so the pass never queues what the drain would skip:
    size and mtime, plus the inode when the witness recorded one (a rename into place).
    """
    if rec.get("size") != st.st_size or rec.get("mtime") != st.st_mtime:
        return True
    ino = rec.get("ino")
    return isinstance(ino, int) and ino != st.st_ino


@dataclass
class Target:
    path: str
    mode: str
    wing: str
    record: dict
    size: int
    signature: tuple


@dataclass
class PassState:
    """What survives between passes (in memory only; a restart starts over, which costs nothing)."""

    resume_at: Optional[str] = None  # the key a budget-stopped pass reached; the next pass starts there
    backoff: dict = field(default_factory=dict)  # key -> (file signature when queued, monotonic deadline)
    # No wing-lookup cache (CodeRabbit on pd#403): a cached failure kept a tail out until a restart, and a cached
    # wing could outlive a move of the file's drawers. The lookup runs for at most the files a pass can queue.


def _ordered_keys(state: dict, resume_at: Optional[str]) -> list:
    keys = sorted(k for k in state if isinstance(k, str))
    if not resume_at:
        return keys
    i = bisect.bisect_left(keys, resume_at)
    return keys[i:] + keys[:i]


def select(
    state: dict,
    cfg: Config,
    ps: PassState,
    *,
    problem: Callable[[str, str], Optional[str]],
    over_cap: Callable[[str], bool],
    wing_lookup: Callable[[str], tuple],
    now: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple:
    """Choose this pass's targets. Returns ``(targets, counters)``; updates ``ps.resume_at``.

    ``problem(path, mode)`` is the hook-and-daemon gate (``None`` = may be mined), checked at queue time
    because rules can change after a file was mined. ``wing_lookup(path)`` returns ``(wing, None)`` or
    ``(None, reason)`` for a witness that recorded no wing.
    """
    now = time.time() if now is None else now
    t0 = clock()
    counters = {"scanned": 0, "stale": 0, "queued": 0, "skipped": {r: 0 for r in SKIP_REASONS}}
    targets: list = []
    total_bytes = 0
    stopped_at = None
    for key in _ordered_keys(state, ps.resume_at):
        path, sep, mode = key.rpartition("::")
        rec = state.get(key)
        if not sep or mode not in TRANSCRIPT_MODES or not isinstance(rec, dict):
            continue
        if clock() - t0 > cfg.scan_s:
            stopped_at = key
            break
        counters["scanned"] += 1
        try:
            st = os.lstat(path)
        except OSError:
            counters["skipped"]["missing"] += 1
            continue
        if not witness_differs(rec, st):
            continue
        counters["stale"] += 1
        if not _stat.S_ISREG(st.st_mode):  # a symlink, a directory, anything but one regular file: never a target
            counters["skipped"]["excluded"] += 1
            continue
        if now - st.st_mtime < cfg.quiet_s:
            counters["skipped"]["quiet"] += 1
            continue
        sig = file_signature(st)
        held = ps.backoff.get(key)
        if held is not None:
            if held[0] == sig and clock() < held[1]:
                counters["skipped"]["backoff"] += 1
                continue
            ps.backoff.pop(key, None)
        if problem(path, mode) is not None:
            counters["skipped"]["excluded"] += 1
            continue
        if over_cap(path):
            counters["skipped"]["over_cap"] += 1
            continue
        if len(targets) >= cfg.max_files or (targets and total_bytes + st.st_size > cfg.max_bytes):
            stopped_at = key
            break
        wing = rec.get("wing")
        if not isinstance(wing, str) or not wing:
            wing, reason = wing_lookup(path)  # asked each time: the drawers as they are now
            if wing is None:
                counters["skipped"][reason if reason in SKIP_REASONS else "no_wing"] += 1
                continue
        targets.append(Target(path, mode, wing, rec, st.st_size, sig))
        total_bytes += st.st_size
        if total_bytes > cfg.max_bytes:  # a single file over the budget goes alone (it can exceed the budget)
            stopped_at = key  # and the next pass goes on from here: its backoff skips it (CodeRabbit on pd#403)
            break
    ps.resume_at = stopped_at
    counters["queued"] = len(targets)
    counters["scan_ms"] = round((clock() - t0) * 1000, 1)
    return targets, counters


def hold(ps: PassState, targets: list, cfg: Config, clock: Callable[[], float] = time.monotonic) -> None:
    """Back off each queued key until its file changes or ``cfg.backoff_s`` passes."""
    deadline = clock() + cfg.backoff_s
    for t in targets:
        ps.backoff[f"{t.path}::{t.mode}"] = (t.signature, deadline)


def hold_failed(
    ps: PassState, path: str, mode: str, cfg: Config, clock: Callable[[], float] = time.monotonic
) -> None:
    """A queued mine of ``path`` failed: back it off for ``cfg.backoff_s`` from NOW, the failure, not from when
    it was queued (a long queue wait could spend the whole backoff first: CodeRabbit on pd#403). The file's current
    signature is held, so a change to it still releases the hold at once."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    ps.backoff[f"{path}::{mode}"] = (file_signature(st), clock() + cfg.backoff_s)
