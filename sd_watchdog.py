"""systemd watchdog + sd_notify helpers — extracted from main.py per #101.

Named ``sd_watchdog`` (not ``watchdog``) deliberately: the repo's
``watcher.py`` imports the pip ``watchdog`` package (filesystem observers),
and a module named ``watchdog.py`` on the daemon's ``sys.path`` would shadow
it and break the file watcher.

The three helpers here drive the systemd integration:

- ``sd_notify`` — fire a datagram to the ``NOTIFY_SOCKET`` (READY=1,
  WATCHDOG=1, …) with no external dependency. No-op off systemd.
- ``watchdog_interval`` — translate ``WATCHDOG_USEC`` (set by systemd when
  ``WatchdogSec=`` is configured) into a seconds budget, 0 if unset.
- ``watchdog_loop`` — the keepalive coroutine. Pings the watchdog every
  ``watchdog_tick`` seconds when this process's own loopback ``/health``
  answers. During a ``mode=rebuild`` repair (which nulls the caches for hours,
  #135) it probes ``/repair/status`` instead, and pings only while the rebuild
  keeps printing within ``rebuild_stall_s()`` (review #345 r2).

**Why the lazy ``import main`` in ``watchdog_loop``**

``watchdog_loop`` reads mutable module state that lives in ``main`` —
``_repair_state`` (mutated by the /repair handler) and ``_mp`` (the mempalace
module whose ``_get_collection`` is the health probe) — and emits via
``_sd_notify``. ``tests/test_watchdog_rebuild.py`` exercises the loop by
mutating ``main._repair_state`` and patching ``main._sd_notify`` /
``main._mp._get_collection``. Resolving those names through ``main`` *at call
time* (function-local ``import main``) keeps the patches and mutations
visible without touching the tests. Same pattern as
``fast_intercept.fast_status_payload`` (#133) and
``daemon_tools.invalidate_rooms_cache`` (#131).

main.py re-exports all three under their original ``_``-prefixed names so the
lifespan startup, the loop's own callers, and existing tests keep working
unchanged.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time


def sd_notify(msg: str) -> None:
    """Send a message to systemd notify socket without external dependencies."""
    sock_path = os.environ.get("NOTIFY_SOCKET", "")
    if not sock_path:
        return
    try:
        import socket as _sock
        with _sock.socket(_sock.AF_UNIX, _sock.SOCK_DGRAM) as s:
            # Abstract namespace sockets use NUL prefix; systemd uses @ prefix.
            addr = chr(0) + sock_path[1:] if sock_path.startswith("@") else sock_path
            s.sendto(msg.encode(), addr)
    except Exception:
        pass


def watchdog_interval() -> int:
    """Return WatchdogSec in seconds from WATCHDOG_USEC (set by systemd), or 0."""
    try:
        return int(os.environ.get("WATCHDOG_USEC", "0")) // 1_000_000
    except ValueError:
        return 0


def watchdog_tick(interval_secs: int) -> int:
    """Seconds between keepalives: a third of WatchdogSec, at most 60 s (review #345 r1: half left no margin)."""
    return max(10, min(60, interval_secs // 3))


# A served /health answer, either way: 200, or 503 when the collection cannot open (postgres down). Both prove
# the request path (accept, routing, the fast executor, the handler) is alive; a restart cannot fix the database,
# and killing on 503 would turn a postgres outage into a restart loop that StartLimitBurst then ends with the
# unit failed. A hung request path answers nothing, or not within the timeout.
SERVED = (200, 503)


async def self_health(port: int | None = None, timeout: float = 20.0, path: str = "/health",
                      api_key: str | None = None) -> int | None:
    """GET ``path`` from this process over loopback; the HTTP status, or None when nothing came back in time.

    The request goes through the same listener, event loop and handler as a client's, so a ping that depends on
    it proves the path that hung on 2026-11-19, not just that a side thread is alive (review #345 r1)."""
    port = port or int(os.environ.get("PALACE_PORT", "8085"))
    writer = None
    key = f"X-Api-Key: {api_key}\r\n" if api_key else ""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout)
        writer.write(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{key}Connection: close\r\n\r\n".encode())
        await asyncio.wait_for(writer.drain(), timeout)
        status = await asyncio.wait_for(reader.readline(), timeout)
        parts = status.split()
        return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
    except (OSError, asyncio.TimeoutError, ValueError):
        return None
    finally:
        if writer is not None:
            writer.close()


# How long the startup thread feeds the watchdog. A cold start measures 3-8 s; a start past 600 s is itself a
# defect worth a failed unit. palace-daemon.service's start-limit window is sized against it (review #345 r3).
STARTUP_FEED_MAX_S = 600


def startup_keepalive(interval_secs: int, max_secs: int = STARTUP_FEED_MAX_S,
                      tick: float | None = None) -> threading.Event:
    """Feed the watchdog from a plain thread while the lifespan startup runs; set the returned event to stop.

    Review #345 r1: Type=simple arms the watchdog at exec, and a long cold start is not a hang. Review r2: an
    asyncio task cannot do this, because a synchronous lifespan step (a blocking call on the event loop) starves
    it; a thread keeps feeding through one. Bounded: a startup that runs past ``max_secs`` stops being fed and
    the watchdog ends it."""
    import main
    tick = tick or watchdog_tick(interval_secs)
    stop = threading.Event()

    def feed():
        deadline = time.monotonic() + max_secs
        while not stop.is_set() and time.monotonic() < deadline:
            main._sd_notify("WATCHDOG=1\n")
            stop.wait(tick)

    threading.Thread(target=feed, name="watchdog-startup", daemon=True).start()
    return stop


# How long a rebuild may print nothing and still be fed. palace-daemon.service's start-limit window is sized
# against it (review #345 r4); PALACE_REBUILD_STALL_S can only tighten it.
REBUILD_STALL_MAX_S = 1800

# Every bound for which this module feeds the watchdog without the request path's /health. One activation can
# spend them in sequence (a slow start, then a rebuild that goes silent), so the longest abort cycle is their
# SUM + one tick of detection lag + WatchdogSec + RestartSec, and the unit's start-limit window must hold
# StartLimitBurst of it (review #345 r5). tests/test_service_unit.py asserts that, and fails on a *_MAX_S
# constant missing from this dict, so a new feed bound cannot land without its window.
FEED_BOUNDS_S = {"running": 0, "startup": STARTUP_FEED_MAX_S, "rebuild": REBUILD_STALL_MAX_S}


def rebuild_stall_s() -> int:
    """How long a rebuild may print nothing before the watchdog stops feeding it (review #345 r2).

    Not two ticks: rebuild_index prints one line per 5000-drawer batch (minutes apart at its measured
    ~11 drawers/s) and nothing at all while it extracts, so a short window would kill a healthy rebuild.
    ``PALACE_REBUILD_STALL_S`` may lower it, never raise it past ``REBUILD_STALL_MAX_S`` (review #345 r4)."""
    try:
        return max(60, min(REBUILD_STALL_MAX_S, int(os.environ.get("PALACE_REBUILD_STALL_S", REBUILD_STALL_MAX_S))))
    except ValueError:
        return REBUILD_STALL_MAX_S


# The watchdog's clock (a seam for tests: patching time.monotonic itself would stop the event loop's clock).
_clock = time.monotonic
# The /health probe's latency clock: a separate seam, so a test can make a probe slow without moving _clock.
_probe_clock = time.monotonic


# Pinned memory (Flow 970b2e72). On Sun 2026-11-22 the daemon sat at MemoryHigh with swap at MemorySwapMax
# from 03:54 to 05:46: reclaim throttled every allocation, /health still answered now and then, so the
# keepalive kept the watchdog fed for ~2 h before a probe finally missed. A process pinned like that does
# no useful work and will not recover by itself. When the unit's memory.high events keep rising AND its
# swap is at the cap for PINNED_HOLD_S, the loop asks systemd for a watchdog restart (WATCHDOG=trigger)
# instead of waiting for a probe to miss.
PINNED_HOLD_S = 300
SWAP_FULL_FRACTION = 0.98
CGROUP_ROOT = "/sys/fs/cgroup"
TRIGGER_PATH = os.path.join(os.path.expanduser("~"), ".cache", "palace-daemon", "watchdog-triggers.jsonl")


def cgroup_dir(proc_cgroup: str = "/proc/self/cgroup", root: str = CGROUP_ROOT) -> str | None:
    """This process's cgroup v2 directory, or None (cgroup v1, or not readable)."""
    try:
        with open(proc_cgroup) as f:
            for line in f:
                if line.startswith("0::"):
                    return root + line[3:].strip()
    except OSError:
        return None
    return None


def read_memory(cg: str | None, root: str = CGROUP_ROOT) -> tuple[int, int, int | None] | None:
    """(memory.events "high" count, memory.swap.current, the effective swap cap or None for none), or None
    when the unit's own files are missing or unreadable: the trigger then never fires (it fails open to the
    old watchdog, and the loop logs that once)."""
    if not cg:
        return None
    try:
        with open(os.path.join(cg, "memory.events")) as f:
            high = next(int(v) for k, v in (ln.split() for ln in f if ln.strip()) if k == "high")
        with open(os.path.join(cg, "memory.swap.current")) as f:
            swap = int(f.read().strip())
        with open(os.path.join(cg, "memory.swap.max")) as f:
            raw = f.read().strip()
        cap = None if raw == "max" else int(raw)
    except (OSError, ValueError, StopIteration):
        return None
    # The effective cap is the smallest one on the way to the root: a slice above the unit can cap swap
    # lower than the unit's own MemorySwapMax (or cap it when the unit says "max").
    parent = os.path.dirname(cg.rstrip("/"))
    while parent.startswith(root) and len(parent) > len(root.rstrip("/")):
        try:
            with open(os.path.join(parent, "memory.swap.max")) as f:
                raw = f.read().strip()
        except FileNotFoundError:
            raw = "max"  # no memory controller delegated at this level: it adds no cap
        except OSError:
            return None  # unreadable: the effective cap is unknown, so the trigger fails open (review #356 r2)
        if raw != "max":
            try:
                cap = int(raw) if cap is None else min(cap, int(raw))
            except ValueError:
                return None  # malformed: unknown, as above
        parent = os.path.dirname(parent)
    return high, swap, cap


class PinnedMemory:
    """Seconds the unit has been pinned: a tick is pinned when memory.high events rose since the last tick
    and swap is at SWAP_FULL_FRACTION of a finite effective cap. The stretch survives one calm tick between
    pinned ones (review #356 r1: reclaim can pause for a tick); a second calm tick in a row, an unreadable
    cgroup or reset() ends it. ``calm`` says the last tick was the tolerated calm one."""

    def __init__(self, read=None, clock=None):
        cg = cgroup_dir()
        self._read = read or (lambda: read_memory(cg))
        self._clock = clock or (lambda: _clock())
        self._last_high = None
        self._since = None
        self.calm = False
        self.last = None  # the last sample, for the log line

    def reset(self) -> None:
        self._since = None
        self.calm = False

    def observe(self) -> float | None:
        sample = self._read()
        self.last = sample
        if sample is None:
            self._last_high = None
            self.reset()
            return None
        high, swap, swap_max = sample
        rising = self._last_high is not None and high > self._last_high
        self._last_high = high
        full = bool(swap_max) and swap >= SWAP_FULL_FRACTION * swap_max
        now = self._clock()
        if not (rising and full):
            if self._since is None or self.calm:
                self.reset()
                return None
            self.calm = True
            return now - self._since
        self.calm = False
        if self._since is None:
            self._since = now
        return now - self._since


# Progress (review #356 r1): pressure is not a hang. On Wed 2026-11-26 swap sat at its 3 GiB cap for hours
# while /health answered 200 in 1.1 s and the daemon served; a pressure-only trigger would have killed it. A
# pinned tick is STALLED when this loop's own /health probe missed or took SLOW_HEALTH_S or longer (healthy:
# 1.02 s median, 1.95 s max over 300 samples of the 02:15 backup window, 2026-12-11), or when bounded tool
# work was outstanding a whole tick earlier and none of it finished since (a bounded call outlives its
# 60 s timeout only when stuck). A slow probe does not stall a tick in which bounded work finished: the
# daemon is still doing work (review #356, CodeRabbit); a missed probe still does. The trigger needs the
# whole hold pinned AND every tick in it stalled but at most one, the triggering tick itself stalled.
SLOW_HEALTH_S = 10.0
GOOD_TICKS_ALLOWED = 1


class Progress:
    """Counts stalled and good ticks over the current pinned stretch."""

    def __init__(self, counts=None):
        self._counts = counts  # () -> (submitted, finished); None = no work signal
        self._prev = None
        self.stalled = self.good = 0
        self.work_done = False  # bounded work finished since the previous tick (set by work_stalled)

    def reset(self) -> None:
        self.stalled = self.good = 0

    def forget(self) -> None:
        """Drop the work snapshot (a rebuild): the next tick has nothing to compare with."""
        self._prev = None
        self.work_done = False

    def work_stalled(self) -> bool:
        """Bounded work was outstanding at the previous tick and nothing finished since. Also sets
        ``work_done``: something finished since the previous tick."""
        self.work_done = False
        if self._counts is None:
            return False
        try:
            cur = self._counts()
        except Exception:  # noqa: BLE001 -- an instrument must never stop the watchdog; no signal, not a stall
            return False
        prev, self._prev = self._prev, cur
        if prev is None:
            return False
        self.work_done = cur[1] > prev[1]
        outstanding_then = prev[0] - prev[1]
        return outstanding_then > 0 and cur[1] == prev[1]

    def observe(self, status: int | None, latency_s: float, work_stalled: bool, work_done: bool = False) -> bool:
        slow = latency_s >= SLOW_HEALTH_S and not work_done
        stalled = status not in SERVED or slow or work_stalled
        if stalled:
            self.stalled += 1
        else:
            self.good += 1
        return stalled


def record_trigger(reason: str, detail: dict, path: str | None = None) -> None:
    """Append why this process asked for a watchdog restart, one JSON line per trigger, for the CHECK to
    name each restart (review #356 r1: one overwritten file lost all but the last). The log is private
    (0600, never through a link) and kept to its last TRIGGER_KEEP lines. Best effort: a write that fails
    must not stop the restart. json is imported with the module: a first import inside a pinned cgroup took
    22.5 s in the live test (review #356 r3). If the record is still lost, the CHECK names the restart
    "watchdog: requested" from systemd's own line."""
    path = path or TRIGGER_PATH
    rec = json.dumps({"trigger": reason, "at": time.time(), "pid": os.getpid(), **detail})
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(rec + "\n")
        _trim_triggers(path)
    except OSError:
        pass


TRIGGER_KEEP = 200


def _trim_triggers(path: str) -> None:
    """Keep the last TRIGGER_KEEP lines (a restart loop must not grow the file without bound)."""
    with open(path, errors="replace") as f:
        lines = f.readlines()
    if len(lines) <= TRIGGER_KEEP:
        return
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.writelines(lines[-TRIGGER_KEEP:])
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _stamp(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def rebuild_quiet_s(progress, now: float | None = None, since: float | None = None) -> float:
    """Seconds since the rebuild last printed: its last line, else its own start, else ``since`` (when the
    watchdog first saw mode=rebuild). Fails closed (review #345 r5): progress that is missing or malformed
    counts as quiet since the rebuild began, so the stall budget still applies; with no time at all, infinite."""
    now = _clock() if now is None else now
    last = None
    if isinstance(progress, dict):
        last = _stamp(progress.get("beat_at"))
        if last is None:
            last = _stamp(progress.get("started_at_monotonic"))
    if last is None:
        last = since
    if last is None:
        return float("inf")
    return max(0.0, now - last)


def _rebuilding(main) -> bool:
    return bool(main._repair_state.get("in_progress")) and main._repair_state.get("mode") == "rebuild"


def _rebuilds(main) -> int:
    """How many rebuilds this process has begun (main._begin_repair): a change means one ran, even if it
    began and ended inside a probe or between ticks (review #356 r3)."""
    return main._repair_state.get("rebuilds", 0)


async def watchdog_loop(interval_secs: int) -> None:
    """Ping systemd's watchdog every ``watchdog_tick`` seconds, only after this process served its own /health.

    Honor CancelledError so the lifespan shutdown can stop us cleanly —
    otherwise uvicorn hangs on "Waiting for background tasks to complete"
    until systemd SIGKILLs at TimeoutStopSec.
    """
    import main  # lazy — preserves patch.object(main, "_sd_notify") and live mutation
    #              of main._repair_state in tests/test_watchdog_rebuild.py.
    tick = watchdog_tick(interval_secs)
    rebuild_seen_at = None  # when this loop first saw the current rebuild: the fail-closed start (review r5)
    pinned = PinnedMemory()
    progress = Progress(counts=getattr(main, "work_counts", None))
    unreadable_logged = False
    rebuilds_seen = _rebuilds(main)
    while True:
        try:
            await asyncio.sleep(tick)
        except asyncio.CancelledError:
            return
        # Pinned memory (2e275663): the hold clock never runs during a rebuild, which has its own stall
        # bound and is the most destructive thing to kill (#135), nor across one that began and ended while
        # this loop slept (review #356 r3).
        rebuilds_now = _rebuilds(main)
        if _rebuilding(main) or rebuilds_now != rebuilds_seen:
            pinned.reset()
            progress.reset()
            progress.forget()
        rebuilds_seen = rebuilds_now
        # During mode=rebuild, /health is the wrong probe: a rebuild holds _exclusive_palace() with the
        # client/collection caches nulled (see the /repair handler), so _get_collection() can return None or
        # block for the whole operation, and a kill mid-rebuild is the most destructive kind (#135). Review
        # #345 r2: an unconditional ping let a daemon hung mid-rebuild live forever. So during a rebuild the
        # ping needs both (a) the rebuild printed within rebuild_stall_s(), and (b) the request path answers
        # /repair/status, which reads _repair_state only and never touches the collection.
        if main._repair_state.get("in_progress") and main._repair_state.get("mode") == "rebuild":
            if rebuild_seen_at is None:
                rebuild_seen_at = _clock()
            quiet = rebuild_quiet_s(main._repair_state.get("progress"), since=rebuild_seen_at)
            if quiet > rebuild_stall_s():
                main._log.warning("Watchdog: the rebuild printed nothing for %ds: skipping WATCHDOG=1", int(quiet))
                continue
            status = await self_health(timeout=max(5.0, tick / 3), path="/repair/status",
                                       api_key=os.environ.get("PALACE_API_KEY"))
            if status is not None:
                main._sd_notify("WATCHDOG=1\n")
            else:
                main._log.warning("Watchdog: /repair/status did not answer during the rebuild: skipping WATCHDOG=1")
            continue
        rebuild_seen_at = None
        pinned_s = pinned.observe()
        if pinned.last is None and not unreadable_logged:
            unreadable_logged = True
            main._log.warning("Watchdog: this unit's cgroup memory files cannot be read: the pinned-memory"
                              " trigger is off (the /health watchdog still runs)")
        work_stalled = progress.work_stalled()
        try:
            # /health runs its probes on the FAST pool (#286), so a default pool starved by MCP tool execution does
            # not stop WATCHDOG=1; a stuck loop, listener or fast pool does.
            t0 = _probe_clock()
            status = await self_health(timeout=max(5.0, tick / 3))
            latency = _probe_clock() - t0
        except Exception as e:
            main._log.warning("Watchdog check failed: %s", e)
            status, latency = None, float("inf")
        if pinned_s is None:
            progress.reset()
        else:
            stalled_now = progress.observe(status, latency, work_stalled, progress.work_done)
            # Re-read after the probe: a rebuild can begin (review #356 r2), or begin and end (r3), while the
            # probe is awaited, and the hold clock must not run, nor the trigger fire, across one.
            if _rebuilding(main) or _rebuilds(main) != rebuilds_seen:
                pinned.reset()
                progress.reset()
                progress.forget()
            elif (stalled_now and pinned_s >= PINNED_HOLD_S and not pinned.calm
                  and progress.good <= GOOD_TICKS_ALLOWED):
                high, swap, swap_max = pinned.last
                main._log.critical(
                    "Watchdog: pinned-memory trigger: memory.high events rising, swap at %d of %d MiB, and no"
                    " progress on %d of %d ticks for %ds: WATCHDOG=trigger",
                    swap >> 20, swap_max >> 20, progress.stalled, progress.stalled + progress.good, int(pinned_s))
                record_trigger("pinned-memory", {"pinned_s": int(pinned_s), "swap": swap, "swap_max": swap_max,
                                                 "high_events": high, "stalled_ticks": progress.stalled,
                                                 "good_ticks": progress.good})
                main._sd_notify("WATCHDOG=trigger\n")
                pinned.reset()
                progress.reset()
                continue
        if status in SERVED:
            main._sd_notify("WATCHDOG=1\n")
        else:
            main._log.warning("Watchdog: /health did not answer (%s): skipping WATCHDOG=1", status)
