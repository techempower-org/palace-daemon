"""A stale-while-revalidate snapshot for /status/fast.

``fast_status_payload`` counts the drawer table three ways (total, per wing,
per room); measured 2026-11-04 at 1.33M drawers, each count is 370-500 ms,
so /status/fast took 1.0-1.4 s, and every SessionStart across the fleet calls
it. The counts only need to be roughly current for a status line, so:

- a request is answered from the snapshot whenever one exists that is younger
  than ``max_age_s``; if it is older than ``ttl_s`` or was invalidated (a mine
  finished), the same request starts ONE background refresh and still returns
  at once;
- only a request with no snapshot at all (the first call) waits for the
  computation, and concurrent such requests share one; it raises if that fails;
- past ``max_age_s`` a request makes ONE synchronous attempt (3 s) if no other
  computation is running; if one is, or the attempt fails, it is answered at
  once with the last good snapshot and its true age (the route marks it
  ``snapshot_stale``) and a background refresh starts: a status endpoint never
  answers 500, and never queues, because a query is slow while it holds an answer;
- the background refresh may use its own ``refresh_compute`` (main.py gives
  it a 30 s statement timeout; the synchronous path keeps 3 s), since no
  request waits on it.
- ``warm()`` starts the first computation at daemon startup, so even the
  first session after a restart is served from memory.

2026-11-17 20:00-22:0x in production: under I/O load every refresh hit the 3 s
statement timeout; after max_age_s every /status/fast recomputed, timed out
and answered 500 to every host's SessionStart line.
"""

from __future__ import annotations

import logging
import threading
import time

_log = logging.getLogger("palace-daemon")


class SnapshotUnavailable(RuntimeError):
    """No snapshot exists, and the computation this request waited for failed."""


def _class_text(e: BaseException) -> str:
    """The class name only (``class_only_errors.class_name``: total, a plain identifier or ``Exception``).

    Every failure this module records or logs goes through it: a driver error's message can quote the DSN.
    Total: whatever the exception (or its class, or its metaclass) does when read, this returns a str and
    never raises, so neither recording a failure nor a fallback's warning can turn a last good snapshot
    into a 500."""
    import class_only_errors

    return class_only_errors.class_name(e)


def _quiet_warning(msg: str, *args) -> None:
    """Log on a fallback path without letting a failing log handler turn the fallback into a 500."""
    try:
        _log.warning(msg, *args)
    except Exception:  # noqa: BLE001 - a broken handler must not break the answer
        pass


class SnapshotCache:
    def __init__(self, compute, ttl_s: float = 60.0, max_age_s: float = 900.0, on_failure=None,
                 refresh_compute=None):
        self._compute = compute
        # the background refresh's computation; no request waits on it, so it may run longer
        self._refresh_compute = refresh_compute if refresh_compute is not None else compute
        self._on_failure = on_failure  # called with the exception of a failed refresh
        # Completion sequence: every computation, request or background, bumps _done when it
        # finishes; _last_error is the latest outcome's error text (None after a success). A cold
        # caller compares _done with its value at entry, never a clock, and raises a fresh
        # exception from the text, never a stored exception object.
        self._done = 0
        self._last_error = None
        self.ttl_s = ttl_s
        self.max_age_s = max_age_s
        self._lock = threading.Lock()  # guards the fields below
        self._value = None
        self._at = 0.0  # monotonic time the value was computed
        self._stale = False
        self._refreshing = False
        self._gen = 0  # bumped by invalidate(); a refresh begun before it stays stale
        self._sync = threading.Lock()  # one synchronous computation at a time

    def invalidate(self) -> None:
        """Mark the snapshot stale; the next request refreshes it in the background."""
        with self._lock:
            self._stale = True
            self._gen += 1

    def warm(self) -> None:
        """Compute the first snapshot in the background (daemon startup)."""
        self._start_refresh()

    def get(self) -> "tuple[dict, float]":
        """``(payload, age_s)``. Blocks only when no snapshot exists yet.

        Past ``max_age_s`` a failed recomputation answers with the last good snapshot and its
        age (``age_s >= max_age_s`` tells the caller it is stale); it raises only when there is none.
        """
        now = time.monotonic()
        with self._lock:
            value, at, stale, entry_done = self._value, self._at, self._stale, self._done
        if value is not None and now - at < self.max_age_s:
            if stale or now - at >= self.ttl_s:
                self._start_refresh()
            return value, now - at
        if value is not None:
            return self._get_expired()
        # No snapshot yet: wait, and share the computation this caller waited for, its failure
        # included: if one finished (a request's or warm()'s) and failed, raise instead of
        # running another one.
        with self._sync:
            with self._lock:
                if self._value is not None:  # another caller filled it while this one waited
                    return self._value, time.monotonic() - self._at
                shared = self._last_error if self._done > entry_done else None
            if shared is not None:
                raise SnapshotUnavailable(f"status snapshot unavailable: the computation this request waited for failed ({shared})")
            gen = self._generation()
            try:
                value = self._compute()
            except Exception as e:
                self._record_failure(e)
                raise
            self._store(value, gen)
            return value, 0.0

    def _record_failure(self, e: Exception) -> None:
        # The class only: this text goes into the SnapshotUnavailable a cold caller raises, which can reach
        # a response, and a driver error's message can quote the DSN. The warnings log the class too.
        text = _class_text(e)  # never raises
        with self._lock:
            self._done += 1
            self._last_error = text

    def _last(self) -> "tuple[dict, float]":
        with self._lock:
            return self._value, time.monotonic() - self._at

    def _get_expired(self) -> "tuple[dict, float]":
        """Past ``max_age_s`` with a last good snapshot: one synchronous attempt, never a wait.

        If any computation (a background refresh, or another request's attempt) holds the slot,
        answer at once with the last good snapshot instead of queueing behind it: a background
        refresh may run up to 2 x 30 s. A failed attempt answers the same way. Either way a
        background refresh is (re)started, outside the slot."""
        if not self._sync.acquire(blocking=False):
            self._start_refresh()
            return self._last()
        try:
            with self._lock:
                if time.monotonic() - self._at < self.max_age_s:  # refreshed since we looked
                    return self._value, time.monotonic() - self._at
            gen = self._generation()
            try:
                value = self._compute()
            except Exception as e:
                failed = e
                self._record_failure(e)
            else:
                self._store(value, gen)
                return value, 0.0
        finally:
            self._sync.release()
        last, age = self._last()
        _quiet_warning("status snapshot recompute failed (%s); serving the last good one, %.0f s old",
                       _class_text(failed), age)
        self._notify_failure(failed)
        self._start_refresh()
        return last, age

    def _notify_failure(self, e: Exception) -> None:
        if self._on_failure is not None:
            try:
                self._on_failure(e)
            except Exception:
                pass

    def _generation(self) -> int:
        with self._lock:
            return self._gen

    def _store(self, value, gen: int) -> None:
        with self._lock:
            self._value = value
            self._at = time.monotonic()
            self._done += 1
            self._last_error = None
            # An invalidate() during the computation means a mine finished
            # after it began: keep the flag so the next request refreshes.
            self._stale = gen != self._gen

    def _start_refresh(self) -> None:
        """Best effort: never raises. A thread that cannot start (``can't start new thread``)
        clears the flag again, so a later request retries instead of refreshes stopping for good."""
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        try:
            threading.Thread(target=self._refresh, name="status-snapshot", daemon=True).start()
        except Exception as e:
            with self._lock:
                self._refreshing = False
            _quiet_warning("status snapshot refresh could not start (%s)", _class_text(e))

    def _refresh(self) -> None:
        try:
            with self._sync:
                gen = self._generation()
                try:
                    value = self._refresh_compute()
                except BaseException as e:
                    # recorded while still holding the slot, so a cold caller queued behind this
                    # refresh (warm() at startup) sees the failure before it can start another
                    self._record_failure(e)
                    raise
                self._store(value, gen)
        except BaseException as e:  # noqa: BLE001 - see below
            # BaseException too: in this thread anything uncaught goes to threading.excepthook, which
            # prints the traceback, message included (xreview r4).
            # Keep serving the last good snapshot (marked stale past max_age_s).
            failed = e
        else:
            failed = None
        try:
            if failed is not None:
                # Out of the except block (xreview r2 on #428): a log handler that fails here, even with a
                # BaseException, carries no driver error as its context. The class only: a traceback's text
                # quotes the message.
                try:
                    _log.error("status snapshot refresh failed (%s); serving the previous one", _class_text(failed))
                except BaseException:  # noqa: BLE001 - logging is best-effort in this thread
                    pass
                failure, failed = failed, None
                self._notify_failure(failure)
                failure = None
        finally:
            with self._lock:
                self._refreshing = False
