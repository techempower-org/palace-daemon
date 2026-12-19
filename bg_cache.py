"""Single-flight reads in worker threads, and the small caches built on them.

`/backfill-age/status` and `/window` keep their blocking database reads off the event loop and cache
what they read. The rules they share live here, in one place:

- **One read per key at a time.** A caller joins the read already in flight, so a burst of requests
  holds one thread per key, never one per request.
- **A read outlives a caller that goes away** (a dropped client), and its failure is always consumed
  here and logged through the owner's redactor, at most once per key per TTL (30 s at least). It is never
  left to asyncio, which would print the raw exception: as "Task exception was never retrieved", or, on
  Python 3.14, as "exception in shielded future" when a shielded caller was cancelled. That is why
  callers join through :func:`join` and not ``asyncio.shield``.
- **Freshness.** A value is fresh for its TTL. From one TTL to ``STALE_FACTOR`` TTLs it is served at
  once while one refresh runs behind it. Past that a caller waits for a fresh read and gets its failure
  if it fails, so a value that keeps failing to refresh is not served forever. A caller that must never
  wait uses :meth:`TtlCache.peek` instead: it gets what is held, or nothing, and the refresh runs behind
  it; a failed refresh is then cached for its own ``failure_ttl`` so it is not started on every call.
- **Bounds.** A TTL of 0 means no cache. Kept values are bounded at ``MAX_KEYS`` (least recently used
  goes first), and a finished read's task is dropped at once. Reads in flight are bounded too: at most
  ``MAX_ACTIVE`` distinct keys at a time. A read for one more key is refused with :class:`Busy`, not
  queued, and a running read is never evicted (that would let a second read of its key start). A caller
  holding a value inside ``STALE_FACTOR`` TTLs gets that value instead of the refusal.
- **Failure logs** are kept per key for the same ``MAX_KEYS`` keys, so "once per key per TTL" holds while
  a key is among the last ``MAX_KEYS`` that failed; a key pushed out logs again at its next failure, still
  through the redactor.
- **Configuration.** ``PALACE_*`` numbers go through :func:`env_seconds` and :func:`env_int`.
  :func:`env_seconds` turns anything non-numeric, NaN, infinite or negative into the default, so bad input
  can neither crash an import nor make a cache permanent. :func:`env_int` turns anything non-numeric,
  NaN, infinite or fractional into the default and clamps the rest, negatives included, into its range
  (``-3`` workers is the minimum, 1).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Hashable, Optional

_log = logging.getLogger("palace-daemon")

STALE_FACTOR = 3.0
MAX_KEYS = 64
MAX_ACTIVE = 8
MIN_LOG_INTERVAL_S = 30.0


def _now() -> float:
    # One clock for every freshness and log-interval decision, so a test can drive it. Not asyncio's: a
    # test that moved that one would stall its own event loop.
    return time.monotonic()


class Busy(Exception):
    """Refused: ``MAX_ACTIVE`` reads are already in flight. Retry shortly."""


def env_seconds(name: str, default: float) -> float:
    """A duration from the environment: finite and >= 0, else ``default``."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        return float(default)
    if not math.isfinite(value) or value < 0:
        return float(default)
    return value


def env_int(name: str, default: int, lo: int, hi: int) -> int:
    """A whole number from the environment, clamped to ``lo..hi`` (a negative one too, to ``lo``);
    anything non-numeric, NaN, infinite or fractional is ``default``."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value != int(value):
        return default
    return max(lo, min(hi, int(value)))


def class_only(_key: Hashable, exc: BaseException) -> str:
    """The default redactor: the exception's class, never its text (which can quote a DSN)."""
    return type(exc).__name__


async def join(task: "asyncio.Future") -> Any:
    """Wait for ``task`` without owning it: cancelling the caller leaves the task running.

    ``asyncio.shield`` does the same, but on Python 3.14 a shielded task that fails after its caller
    was cancelled is handed to the loop's exception handler with the raw exception.
    """
    waiter = asyncio.get_running_loop().create_future()

    def relay(done: "asyncio.Future") -> None:
        if waiter.done():
            return
        if done.cancelled():
            waiter.cancel()
            return
        exc = done.exception()
        if exc is not None:
            waiter.set_exception(exc)
        else:
            waiter.set_result(done.result())

    task.add_done_callback(relay)
    try:
        return await waiter
    finally:
        task.remove_done_callback(relay)


class _FailureLog:
    """Logs a key's failures through the redactor, at most once per ``every_s`` per key."""

    def __init__(self, what: str, redact: Callable[[Hashable, BaseException], str], max_keys: int):
        self.what, self.redact, self.max_keys = what, redact, max_keys
        self._last: "OrderedDict[Hashable, float]" = OrderedDict()

    def __call__(self, key: Hashable, exc: BaseException, every_s: float) -> None:
        now = _now()
        last = self._last.get(key)
        if last is not None and now - last < max(every_s, MIN_LOG_INTERVAL_S):
            return
        self._last[key] = now
        self._last.move_to_end(key)
        while len(self._last) > self.max_keys:
            self._last.popitem(last=False)
        try:
            text = self.redact(key, exc)
        except Exception:  # a redactor that fails must not let the raw text through
            text = type(exc).__name__
        _log.warning("%s failed: %s", self.what, text)

    def clear(self) -> None:
        self._last.clear()


class ReportOnce:
    """Callers that join one failed read all get the same exception object: report it once, not once per
    caller. The last ``keep`` reported exceptions are held, so an id cannot be reused while it is here."""

    def __init__(self, keep: int = 16):
        self.keep = keep
        self._seen: "OrderedDict[int, BaseException]" = OrderedDict()

    def first(self, exc: BaseException) -> bool:
        if self._seen.get(id(exc)) is exc:
            return False
        self._seen[id(exc)] = exc
        while len(self._seen) > self.keep:
            self._seen.popitem(last=False)
        return True

    def clear(self) -> None:
        self._seen.clear()


class Admission:
    """A thread-safe count of admitted jobs, refused past ``limit``. ``leave`` may run in any thread."""

    def __init__(self, limit: int):
        self.limit = limit
        self._n = 0
        self._lock = threading.Lock()

    def try_enter(self) -> bool:
        with self._lock:
            if self._n >= self.limit:
                return False
            self._n += 1
            return True

    def leave(self) -> None:
        with self._lock:
            self._n = max(0, self._n - 1)

    def admitted(self) -> int:
        return self._n


class SingleFlight:
    """``fn(*args)`` in a worker thread, at most one run per key; callers join the run in flight.

    At most ``max_active`` keys run at once; :meth:`start` for one more raises :class:`Busy`."""

    def __init__(self, what: str, redact: Optional[Callable[[Hashable, BaseException], str]] = None,
                 max_keys: int = MAX_KEYS, max_active: int = MAX_ACTIVE):
        self._tasks: dict = {}
        self.max_active = max_active
        self._fail = _FailureLog(what, redact or class_only, max_keys)

    def _running(self, loop) -> int:
        return sum(1 for t in self._tasks.values() if not t.done() and t.get_loop() is loop)

    def start(self, key: Hashable, make: Callable[[], Awaitable], log_every_s: float = 0.0) -> "asyncio.Task":
        loop = asyncio.get_running_loop()
        task = self._tasks.get(key)
        # A task from another event loop (a test's, now closed) can never finish here.
        if task is None or task.done() or task.get_loop() is not loop:
            if self._running(loop) >= self.max_active:
                raise Busy(f"{self.max_active} reads in flight")
            task = loop.create_task(make())
            self._tasks[key] = task
            task.add_done_callback(lambda t, k=key, e=log_every_s: self._settle(k, t, e))
        return task

    async def run(self, key: Hashable, fn: Callable, *args) -> Any:
        return await join(self.start(key, lambda: asyncio.to_thread(fn, *args)))

    def _settle(self, key: Hashable, task: "asyncio.Task", log_every_s: float) -> None:
        if self._tasks.get(key) is task:
            del self._tasks[key]
        if task.cancelled():
            return
        exc = task.exception()  # consumed here, so asyncio never reports it
        if exc is not None:
            self._fail(key, exc, log_every_s)

    def in_flight(self) -> int:
        return len(self._tasks)

    def running(self, key: Hashable) -> bool:
        """True while a run for ``key`` is in flight (started and not yet done)."""
        task = self._tasks.get(key)
        return task is not None and not task.done()

    def clear(self) -> None:
        self._tasks.clear()
        self._fail.clear()


class TtlCache:
    """A per-key value read by a single-flight refresh; see the module docstring for the rules."""

    def __init__(self, what: str, redact: Optional[Callable[[Hashable, BaseException], str]] = None,
                 max_keys: int = MAX_KEYS, max_active: int = MAX_ACTIVE):
        self.max_keys = max_keys
        self._entries: "OrderedDict[Hashable, tuple[float, Any]]" = OrderedDict()
        self._failed: "OrderedDict[Hashable, float]" = OrderedDict()  # when each key's last refresh failed
        self._flight = SingleFlight(what, redact, max_keys, max_active)

    async def get(self, key: Hashable, read: Callable[[], Awaitable], ttl: float) -> "tuple[Any, float]":
        """``(value, age_s)`` for ``key``. ``read()`` makes the awaitable that reads it afresh.

        Raises :class:`Busy` when a fresh read is needed and ``MAX_ACTIVE`` reads are in flight."""
        now = _now()
        entry = self._entries.get(key)
        age = None if entry is None else now - entry[0]
        if entry is not None and ttl > 0 and age < ttl:
            self._entries.move_to_end(key)
            return entry[1], age
        servable = entry is not None and ttl > 0 and age < STALE_FACTOR * ttl
        try:
            task = self._flight.start(key, lambda: self._refresh(key, read), log_every_s=ttl)
        except Busy:
            if servable:
                return entry[1], age  # stale, and no room to refresh it now: the next call tries again
            raise
        if servable:
            return entry[1], age  # stale: served at once; the refresh lands for the next call
        value = await join(task)
        return value, _now() - self._entries[key][0] if key in self._entries else 0.0

    def peek(self, key: Hashable, read: Callable[[], Awaitable], ttl: float,
             failure_ttl: float) -> "Optional[tuple[Any, float]]":
        """Never waits: ``(value, age_s)`` while a value younger than ``STALE_FACTOR`` TTLs is held, else
        None (nothing read yet, or the last value is too old to serve).

        When the value is missing or past its TTL, one refresh starts behind the caller (single-flight),
        unless the last refresh of ``key`` failed less than ``failure_ttl`` ago: a failure is cached for
        that long, so a read that keeps failing is not started again on every call. Its failure is logged
        through the redactor at most once per ``failure_ttl`` (30 s at least). A refresh refused with
        :class:`Busy` is simply not started; the next call tries again."""
        now = _now()
        entry = self._entries.get(key)
        age = None if entry is None else now - entry[0]
        if entry is None or age >= ttl:
            failed = self._failed.get(key)
            if failed is None or now - failed >= failure_ttl:
                try:
                    self._flight.start(key, lambda: self._refresh(key, read), log_every_s=failure_ttl)
                except Busy:
                    pass
        if entry is not None and age < STALE_FACTOR * ttl:
            self._entries.move_to_end(key)
            return entry[1], age
        return None

    async def _refresh(self, key: Hashable, read: Callable[[], Awaitable]) -> Any:
        try:
            value = await read()
        except Exception:
            self._failed[key] = _now()
            self._failed.move_to_end(key)
            while len(self._failed) > self.max_keys:
                self._failed.popitem(last=False)
            raise
        self._failed.pop(key, None)
        self._entries[key] = (_now(), value)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_keys:
            self._entries.popitem(last=False)
        return value

    def __len__(self) -> int:
        return len(self._entries)

    def in_flight(self) -> int:
        return self._flight.in_flight()

    def refreshing(self, key: Hashable) -> bool:
        """True while a refresh of ``key`` is in flight: a value served now may be replaced shortly."""
        return self._flight.running(key)

    def clear(self) -> None:
        self._entries.clear()
        self._failed.clear()
        self._flight.clear()
