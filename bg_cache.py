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
  if it fails, so a value that keeps failing to refresh is not served forever.
- **Bounds.** A TTL of 0 means no cache. The number of keys is bounded (least recently used goes
  first), and a finished read's task is dropped at once.
- **Configuration.** ``PALACE_*`` numbers go through :func:`env_seconds` and :func:`env_int`. Anything
  non-numeric, NaN, infinite or negative falls back to the default, so bad input can neither crash an
  import nor make a cache permanent.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Hashable, Optional

_log = logging.getLogger("palace-daemon")

STALE_FACTOR = 3.0
MAX_KEYS = 64
MIN_LOG_INTERVAL_S = 30.0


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
    """A whole number from the environment, clamped to ``lo..hi``; anything unreadable is ``default``."""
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
        now = time.monotonic()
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


class SingleFlight:
    """``fn(*args)`` in a worker thread, at most one run per key; callers join the run in flight."""

    def __init__(self, what: str, redact: Optional[Callable[[Hashable, BaseException], str]] = None,
                 max_keys: int = MAX_KEYS):
        self._tasks: dict = {}
        self._fail = _FailureLog(what, redact or class_only, max_keys)

    def start(self, key: Hashable, make: Callable[[], Awaitable], log_every_s: float = 0.0) -> "asyncio.Task":
        loop = asyncio.get_running_loop()
        task = self._tasks.get(key)
        # A task from another event loop (a test's, now closed) can never finish here.
        if task is None or task.done() or task.get_loop() is not loop:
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

    def clear(self) -> None:
        self._tasks.clear()
        self._fail.clear()


class TtlCache:
    """A per-key value read by a single-flight refresh; see the module docstring for the rules."""

    def __init__(self, what: str, redact: Optional[Callable[[Hashable, BaseException], str]] = None,
                 max_keys: int = MAX_KEYS):
        self.max_keys = max_keys
        self._entries: "OrderedDict[Hashable, tuple[float, Any]]" = OrderedDict()
        self._flight = SingleFlight(what, redact, max_keys)

    async def get(self, key: Hashable, read: Callable[[], Awaitable], ttl: float) -> "tuple[Any, float]":
        """``(value, age_s)`` for ``key``. ``read()`` makes the awaitable that reads it afresh."""
        now = time.monotonic()
        entry = self._entries.get(key)
        age = None if entry is None else now - entry[0]
        if entry is not None and ttl > 0 and age < ttl:
            self._entries.move_to_end(key)
            return entry[1], age
        task = self._flight.start(key, lambda: self._refresh(key, read), log_every_s=ttl)
        if entry is not None and ttl > 0 and age < STALE_FACTOR * ttl:
            return entry[1], age  # stale: served at once; the refresh lands for the next call
        value = await join(task)
        return value, time.monotonic() - self._entries[key][0] if key in self._entries else 0.0

    async def _refresh(self, key: Hashable, read: Callable[[], Awaitable]) -> Any:
        value = await read()
        self._entries[key] = (time.monotonic(), value)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_keys:
            self._entries.popitem(last=False)
        return value

    def __len__(self) -> int:
        return len(self._entries)

    def in_flight(self) -> int:
        return self._flight.in_flight()

    def clear(self) -> None:
        self._entries.clear()
        self._flight.clear()
