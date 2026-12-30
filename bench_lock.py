"""Bench-active lock helpers (#104) — pulled out of main.py per #101 refactor.

External bench runs (SME LongMemEval, candidate-strategy ablation, etc.) hit
the daemon hard. The auto-mine spawned by the WatcherService can concurrently
push the postgres container into OOM territory (#102) and cascade into the
connection-closed pattern (#97). A simple file-lock contract gives bench
runners a way to pause auto-mine without restarting the daemon (which would
be catastrophic mid-bench).

The contract (two compatible shapes — see #196 refcount):

1. **Legacy single-bench mutex** (#104): the lock *path* is a plain file.
   Bench runner ``touch``es ``<palace_data_dir>/.bench-active.lock`` before
   launching and ``rm``s it after. The daemon treats a fresh file as active.
   The footgun this had: bench A finishing ``rm``s the file while bench B is
   still ingesting, un-pausing auto-mine mid-bench.

2. **Refcounted** (#196): the lock *path* is a **directory** holding one
   PID-named marker file per concurrent bench (``<pid>.marker``).
   ``bench_lock_active()`` is true while *any* non-stale marker is present;
   auto-mine resumes only when the **last** bench deregisters. Dead-PID
   markers are reaped so a crashed bench can't wedge auto-mine forever.

3. **Holds**: a ``<lane>-<why>.hold`` file in the refcount directory pauses mining until its owner removes it.
   A hold that names wings (a ``wings: money, other`` line) also keeps every writer out of them (``held_wings``,
   ``refuse_if_held``; Sen 2026-12-26 09:04, row b67aa239).
   A hold is not a bench: it is never aged and never reaped (a mining hold for unredacted transcripts written as a
   ``.marker`` was reaped at 6 h on 2026-12-24, and the drain mined what it held for 17 minutes). Write one with
   the reason inside; remove it when the reason is gone. Benches keep their aged ``.marker`` files.

Both shapes share the same ``PALACE_BENCH_LOCK_PATH`` / stale-age contract.
``bench_lock_active()`` auto-detects which shape is present, so old plain-file
callers and new refcounted callers interoperate against the same daemon.

This module is the daemon-side half. The operator/bench-runner CLI is
``scripts/bench-lock.sh``.
"""
from __future__ import annotations

import logging
import os
import re
import stat


def automine_disabled() -> tuple[bool, str]:
    """Hard kill-switch for watcher auto-mine (palace-daemon#190).

    Distinct from :func:`bench_lock_active`. The bench lock is an
    *advisory*, time-limited file that gates *newly-spawned* mines — but a
    mine already in flight when the lock appears runs to completion, and
    there's a window between "mine finishes" and "the next tick sees the
    lock" where a fresh mine can slip through. For heavy sustained-ingest
    benches (SME #91 = ~24K /memory POSTs) that window is unacceptable:
    #190 documents a daemon SIGTERM'd mid-mine despite the lock.

    This is the absolute gate. When ``PALACE_DISABLE_AUTOMINE`` is truthy
    (1/true/yes/on, case-insensitive) the watcher spawns NO auto-mine for
    the lifetime of the process — set it in the daemon env, restart, run
    the bench, revert. The drain, ``POST /mine`` and the MCP
    ``mempalace_mine`` tool honour it too.

    Returns ``(is_disabled, reason_string)`` — same shape as
    :func:`bench_lock_active` so the watcher can log either gate uniformly.
    """
    val = os.environ.get("PALACE_DISABLE_AUTOMINE", "").strip().lower()
    if val in ("1", "true", "yes", "on"):
        return (True, f"PALACE_DISABLE_AUTOMINE={val}")
    return (False, "")


def bench_lock_path(_config_provider=None) -> str:
    """Resolve the lock file path.

    ``PALACE_BENCH_LOCK_PATH`` env override wins; otherwise defaults to
    ``<palace_data_dir>/.bench-active.lock`` (matching #104's suggestion).

    ``_config_provider`` is a callable returning an object with a
    ``palace_path`` attribute — typically ``lambda: mempalace.mcp_server._config``.
    Injected so tests can substitute without monkey-patching the mempalace
    module. The default (``None``) does the lazy lookup that production uses.
    """
    override = os.environ.get("PALACE_BENCH_LOCK_PATH")
    if override:
        return override
    try:
        if _config_provider is not None:
            cfg = _config_provider()
        else:
            # Lazy import so test environments that haven't initialized
            # mempalace can still import this module.
            import mempalace.mcp_server as _mp
            cfg = _mp._config
        return os.path.join(cfg.palace_path, ".bench-active.lock")
    except Exception:
        # _mp._config may not be initialized in unusual contexts (tests
        # importing the module before lifespan runs). Fall back to a sensible
        # default so the daemon doesn't crash trying to compute the path.
        return os.path.join(os.path.expanduser("~"), ".palace-bench-active.lock")


def _max_age_seconds() -> float:
    """Resolve the stale-lock threshold (default 6 h)."""
    try:
        return float(os.environ.get("PALACE_BENCH_LOCK_MAX_AGE_SECONDS") or "21600")
    except (TypeError, ValueError):
        return 21600.0


def _refcount_active(dir_path: str, max_age: float, reap: bool = True) -> tuple[bool, str]:
    """Refcount mode: the lock path is a directory of ``<pid>.marker`` files.

    Active while ≥1 non-stale marker or any hold (``<name>.hold``) exists. A
    marker is stale purely by **age** (mtime older than ``max_age``); a hold
    never is, and is never reaped. Stale markers are reaped
    (best-effort) so a crashed bench can't wedge auto-mine forever.

    We deliberately do **not** reap on PID-liveness. SME benches run on
    katana and SSH into the daemon host, recording their *katana* PID in the
    marker name — that PID is meaningless in the daemon host's process table,
    so a ``kill -0`` check there would wrongly reap a live remote bench. The
    age guard (default 6 h, refreshed by the bench via a heartbeat ``touch``
    if it runs longer) is the correct, transport-agnostic backstop.
    """
    import time as _time
    now = _time.time()
    try:
        entries = os.listdir(dir_path)
    except FileNotFoundError as e:  # removed since the caller's stat: nothing is held
        return (False, f"listdir failed: {e}")
    except OSError as e:  # what it holds cannot be known: paused, as for an unreadable hold
        return (True, f"listdir failed: {e}")

    live = 0
    reaped = 0
    newest_age = None
    holds, unreadable = _scan_holds(dir_path, entries)  # a hold removed since the listing holds nothing
    for name in entries:
        if not name.endswith(".marker"):
            continue
        marker = os.path.join(dir_path, name)
        try:
            age = now - os.stat(marker).st_mtime
        except OSError:
            continue
        if age > max_age:
            if reap:
                try:
                    os.unlink(marker)
                    reaped += 1
                except OSError:
                    pass
            continue
        live += 1
        if newest_age is None or age < newest_age:
            newest_age = age

    held = f" holds={','.join(holds)}" if holds else ""
    if unreadable:  # every wing write is refused while one stands (Sen 2026-12-26 10:51): say which, by path
        held += f" unreadable={','.join(unreadable)}"
    if live > 0:
        return (
            True,
            f"refcount dir={dir_path} active={live} reaped={reaped} "
            f"newest_age={int(newest_age) if newest_age is not None else '?'}s{held}",
        )
    if holds:
        # A hold is never aged: it stands until its owner removes the file.
        return (True, f"refcount dir={dir_path} active=0 reaped={reaped}{held}")
    return (False, f"refcount dir={dir_path} no live markers (reaped={reaped})")


def bench_lock_active(_config_provider=None) -> tuple[bool, str]:
    """Return ``(is_active, reason_string)`` for the bench-active lock.

    Auto-detects the lock shape:
    - **directory** → refcount mode (#196): active while ≥1 non-stale
      PID-marker is present; stale/dead markers are reaped.
    - **plain file** → legacy mutex (#104): active while the file is fresh.

    A lock older than ``PALACE_BENCH_LOCK_MAX_AGE_SECONDS`` (default 6 h)
    is treated as stale and ignored — protects against bench runners that
    crashed without cleaning up. The reason string is plain text suitable
    for logging.
    """
    import time as _time
    path = bench_lock_path(_config_provider=_config_provider)
    max_age = _max_age_seconds()
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return (False, "no lock file")
    except OSError as e:
        # Any other failure (permissions, I/O): a hold may stand there, so mining pauses, as it does for a hold
        # that cannot be read (fail closed, Sen 2026-12-26 10:51). The reason says why.
        return (True, f"stat failed: {e}")

    # Refcount mode: directory of per-bench PID markers. Judged from the stat above: a second one can fail.
    if stat.S_ISDIR(st.st_mode):
        return _refcount_active(path, max_age)

    # Legacy single-file mutex: a fresh file means active.
    age = _time.time() - st.st_mtime
    if age > max_age:
        return (False, f"stale (age {int(age)}s > max {int(max_age)}s)")
    return (True, f"path={path} age={int(age)}s")


# A hold names the wings it keeps the diary out of with one line, ``wings: money, sdp_spending`` (``=`` works
# too, any case, comma or space separated). Sen 2026-12-26 04:53, ruling (a) on row da26f153: the money hold
# paused mining while 9355 diary drawers kept landing in the held wing.
_HOLD_WINGS = re.compile(r"(?im)^[ \t]*wings[ \t]*[:=][ \t]*(.*)$")
_HOLD_READ_MAX = 65536


_log = logging.getLogger("bench_lock")
_WARNED_UNREADABLE: set[str] = set()


def _read_hold(full: str) -> tuple[str, "str | None"]:
    """``("ok", text)`` for a hold read, ``("gone", None)`` for one removed since it was listed (ENOENT, and the name
    itself no longer exists), else ``(<error class>, None)``: unreadable. A dangling symlink is still there (the
    refcount counts it and mining stays paused), so it is unreadable, never gone (Oracle r2 on #464). Only a regular
    file is read, or a link to one: a pipe would make every caller wait for its writer (CodeRabbit on #499)."""
    try:
        fd = os.open(full, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)  # non-blocking: opening a pipe never waits
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return "not a regular file", None
            with open(fd, encoding="utf-8", errors="replace", closefd=False) as f:
                return "ok", f.read(_HOLD_READ_MAX)
        finally:
            os.close(fd)
    except FileNotFoundError as exc:
        if not os.path.lexists(full):
            return "gone", None
        return type(exc).__name__, None
    except OSError as exc:
        return type(exc).__name__, None


def _scan_holds(dir_path: str, entries) -> tuple[list[str], list[str]]:
    """``(names, unreadable paths)`` of the holds among ``entries`` that are still there (never their contents)."""
    names, unreadable = [], []
    for name in sorted(entries):
        if name.endswith(".hold") and len(name) > len(".hold"):
            full = os.path.join(dir_path, name)
            state, _text = _read_hold(full)
            if state == "gone":
                continue
            names.append(name[: -len(".hold")])
            if state != "ok":
                unreadable.append(full)
    return names, unreadable


def unreadable_holds(_config_provider=None) -> list[str]:
    """The paths of every hold in the refcount directory that cannot be read (``/mine/status``; ``/health`` counts them):
    while one stands every wing write is refused (Sen 2026-12-26 10:51). [] when none, or no directory. Any other
    failure to list the directory is raised: it is not "none" (CodeRabbit on #499)."""
    path = bench_lock_path(_config_provider=_config_provider)
    try:
        entries = os.listdir(path)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return _scan_holds(path, entries)[1]


def held_wings(_config_provider=None) -> dict[str, list[str]]:
    """``{wing: [hold names]}`` for every hold in the refcount directory that names wings, the wing in lower case
    as written (the daemon normalizes both sides). A hold with no wings line pauses mining only and is not here;
    a ``.marker`` never is; a plain-file lock names no wings. A ``wings: *`` line holds every wing (``ANY_WING``).
    An unreadable hold is listed under ``UNREADABLE``: its wings cannot be known, and it pauses mining
    (``bench_lock_active`` counts it by name), so every wing write is refused while it stands (fail closed, Sen
    2026-12-26 10:51, Oracle r1 M2 on #464). It is logged once per name until it is read or gone. A hold removed
    between the listing and the read is gone (``_read_hold``). No directory at all holds nothing; one that cannot
    be listed is ``UNREADABLE`` too, logged once until it is listed."""
    path = bench_lock_path(_config_provider=_config_provider)
    try:
        entries = sorted(os.listdir(path))
    except (FileNotFoundError, NotADirectoryError):  # no directory, or a plain-file lock
        _WARNED_UNREADABLE.clear()
        return {}
    except OSError as exc:
        if path not in _WARNED_UNREADABLE:  # a path has a slash: never the name of a hold in it
            _WARNED_UNREADABLE.add(path)
            _log.warning("hold directory %s unreadable (%s): every wing write is refused until it can be listed",
                         path, type(exc).__name__)
        return {UNREADABLE: [HOLD_DIR]}
    _WARNED_UNREADABLE.intersection_update(entries)  # a hold that is gone is forgotten (Oracle r1 L3 on #464)
    out: dict[str, list[str]] = {}
    for name in entries:
        if not name.endswith(".hold") or len(name) == len(".hold"):
            continue
        full = os.path.join(path, name)
        state, text = _read_hold(full)
        if state == "gone":  # removed since the listing (Oracle r2 on #464): nothing to hold
            _WARNED_UNREADABLE.discard(name)
            continue
        if state != "ok":
            if name not in _WARNED_UNREADABLE:  # once per name: this runs on every diary write
                _WARNED_UNREADABLE.add(name)
                _log.warning("hold %s unreadable (%s): every wing write is refused until it is readable or removed",
                             full, state)
            out.setdefault(UNREADABLE, []).append(name[: -len(".hold")])
            continue
        _WARNED_UNREADABLE.discard(name)  # a good read: the next time it is unreadable is warned (Oracle on #461)
        hold = name[: -len(".hold")]
        for m in _HOLD_WINGS.finditer(text):
            for wing in re.split(r"[\s,]+", m.group(1)):
                wing = wing.strip().lower()
                if wing and hold not in out.setdefault(wing, []):
                    out[wing].append(hold)
    return out


# ── One hold helper for every writer (Sen 2026-12-26 09:04, ruling on row b67aa239) ────────────────────────────
# "a wing hold binds EVERY writer: POST /memory, add_drawer, the diary path and any upsert refuse a held wing with
# one named error, via bench_lock in ONE shared helper, not per endpoint". main.py names the wings each write
# tool files into or upserts in (``_write_hold``); whether a hold refuses it is decided here, once. The lead-run
# ``scripts/checks/palace_secrets.py --refile`` is the one flagged exception: it writes through its own database
# connection to remove secrets, never through the daemon, so it never reaches this helper.

WING_HELD = "wing_held"  # the one named error every refused writer answers with
ANY_WING = "*"  # a target whose wing cannot be known: any wing hold refuses it; a "wings: *" line holds all wings
UNREADABLE = "* unreadable"  # held_wings' key for unreadable holds (a space: no wings-line token can spell it)
HOLD_DIR = "the hold directory"  # what a refusal names when the directory itself cannot be listed (never its path)
HOLD_CHECK = "the hold check failed"  # and when the check raised


class WingHeld(Exception):
    """A write refused because a hold names a wing it files into. The message names the wing and the holds,
    never any text of the write."""

    def __init__(self, wing: str, holds: list[str], unreadable: bool = False, all_wings: bool = False):
        self.wing = wing
        self.holds = list(holds)
        self.unreadable = unreadable
        self.all_wings = all_wings
        super().__init__(self.message)

    @property
    def message(self) -> str:
        names = ", ".join(self.holds)
        if self.unreadable:
            return f"a hold is unreadable ({names}): no wing is written until it is readable or removed"
        if self.all_wings:
            return f"all wings are held ({names}): not written"
        if self.wing == ANY_WING:
            return f"a held wing may be written ({names}): not written"
        return f"wing {self.wing} is held ({names}): not written"

    def payload(self) -> dict:
        # warnings + errors: every write response carries both lists (CodeRabbit 5062323992 on #464)
        out = {
            "success": False,
            "held": True,
            "error_code": WING_HELD,
            "error": self.message,
            "warnings": [],
            "errors": [self.message],
        }
        if self.unreadable:
            # the refusal is not about this wing: a hold file nobody could read refuses every wing, so a queued
            # save it refused is still owed (CodeRabbit 5062884878 on #464)
            out["unreadable"] = True
        return out


def wing_spellings(name, *, agent: bool = False) -> list[str]:
    """Every normalized spelling a write given ``name`` can be filed under, first the one the store files to: the
    name with control characters stripped as mempalace's ``sanitize_write_name`` strips them, after cutting the
    unstripped name at its length cap, as the store does (Oracle r1-r2 on #459), then the raw name's slug, which
    the slugging endpoints file to. ``agent``: the name is an agent's, which tool_diary_write files in
    ``wing_<agent>``: it is slugged with that prefix, so agent "Wing Ops" is wing_wing_ops, normalized wing_ops
    (the slug turns spaces into underscores). [] for no name. The one copy of this rule (#459 had it in main.py)."""
    from rooms import normalize_wing_slug

    given = "" if name is None else str(name)
    raw = given.strip()
    if not raw:
        return []
    prefix = "wing_" if agent else ""
    names: list[str] = []
    try:
        from mempalace.write_sanitizer import sanitize_write_name

        clean = sanitize_write_name(given, "wing")
        if not clean["error"]:
            cut = clean["cleaned"].strip()
            names.append(normalize_wing_slug(prefix + cut))
    except Exception as exc:  # noqa: BLE001
        _log.warning("wing sanitize failed (%s): the raw name alone is checked", type(exc).__name__)
    raw_slug = normalize_wing_slug(prefix + raw)
    if raw_slug not in names:
        names.append(raw_slug)
    return [n for n in names if n]


def refuse_if_held(targets, held: dict | None = None) -> WingHeld | None:
    """The refusal for a write, or None when no hold names a wing it touches. ``targets`` holds one list of
    spellings (``wing_spellings``) per wing the write files into or upserts in; ``[ANY_WING]`` is a wing that
    cannot be known (a mine with no wing, a drawer whose wing cannot be read), held by any wing hold. ``held`` is
    ``held_wings()`` when the caller has read it already. A hold with no wings line refuses nothing (it pauses
    mining only). A ``wings: *`` hold (``held[ANY_WING]``) refuses every write that names a wing, as does an
    unreadable hold file (``held[UNREADABLE]``): fail closed,
    as it pauses mining (Sen 2026-12-26 10:51). So does a hold directory that cannot be listed, and a hold check
    that fails, which is logged."""
    targets = [list(t) for t in targets if t]
    if not targets:
        return None
    if held is None:
        try:
            held = held_wings()
        except Exception as exc:  # noqa: BLE001
            _log.warning("hold check failed (%s): every wing write is refused", type(exc).__name__)
            held = {UNREADABLE: [HOLD_CHECK]}
    if not held:
        return None
    unreadable = held.get(UNREADABLE)
    every = held.get(ANY_WING)
    from rooms import normalize_wing_slug

    by_wing: dict[str, set[str]] = {}
    for named, holds in held.items():
        if named not in (ANY_WING, UNREADABLE):
            by_wing.setdefault(normalize_wing_slug(named), set()).update(holds)
    if unreadable or every:
        # every write that names a wing is refused; but one a readable hold also names is refused AS named, so a
        # queued save is dropped (the transcript is the source to re-mine), not requeued as text on disk while
        # that hold stands (CodeRabbit 5063201131 on #464). A wing that cannot be known stays unreadable.
        for spellings in targets:
            if ANY_WING in spellings:
                continue
            hit = sorted({h for s in spellings for h in by_wing.get(s, ())})
            if hit:
                return WingHeld(spellings[0], hit)
        if unreadable:
            return WingHeld(ANY_WING, sorted(set(unreadable)), unreadable=True)
        # a "wings: *" line: all wings, said as such (Oracle r2 on #464), never "unreadable"
        return WingHeld(ANY_WING, sorted(set(every)), all_wings=True)
    for spellings in targets:
        if ANY_WING in spellings:
            return WingHeld(ANY_WING, sorted({h for holds in by_wing.values() for h in holds}))
        hit = sorted({h for s in spellings for h in by_wing.get(s, ())})
        if hit:
            return WingHeld(spellings[0], hit)
    return None
