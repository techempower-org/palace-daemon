"""The pinned-memory watchdog trigger (Flow 970b2e72).

On Sun 2026-11-22 the daemon sat at MemoryHigh with swap at MemorySwapMax from 03:54 to 05:46. /health
still answered now and then, so the keepalive kept systemd's watchdog fed for ~2 h. The loop now reads
the unit's cgroup each tick, and once memory.high events have kept rising with swap at the cap for
PINNED_HOLD_S, it sends WATCHDOG=trigger (a watchdog restart now) and records why for the CHECK.

No live daemon, cgroup or systemd socket is needed: the cgroup reader, the clock and ``_sd_notify`` are
stubbed. Run with::

    python -m unittest tests.test_watchdog_pinned -v
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
import sd_watchdog  # noqa: E402

GIB = 1 << 30
SWAP_MAX = 3 * GIB


class Cgroup:
    """A fake cgroup: each read returns the next (high events, swap.current, swap.max)."""

    def __init__(self, samples):
        self.samples = list(samples)

    def __call__(self):
        return self.samples.pop(0) if len(self.samples) > 1 else self.samples[0]


def pinned_samples(n, start=100):
    return [(start + 50 * k, SWAP_MAX, SWAP_MAX) for k in range(n)]


class PinnedMemoryUnit(unittest.TestCase):
    def _run(self, samples, step=60.0):
        clock = {"t": 1000.0}

        def tick():
            return clock["t"]

        pm = sd_watchdog.PinnedMemory(read=Cgroup(samples), clock=tick)
        out = []
        for _ in samples:
            out.append(pm.observe())
            clock["t"] += step
        return out

    def test_rising_high_events_with_swap_at_the_cap_count_up(self):
        out = self._run(pinned_samples(7))
        self.assertIsNone(out[0])  # the first sample has nothing to rise from
        self.assertEqual(out[1:], [0.0, 60.0, 120.0, 180.0, 240.0, 300.0])

    def test_swap_below_the_cap_is_not_pinned(self):
        samples = [(100 + 50 * k, int(0.9 * SWAP_MAX), SWAP_MAX) for k in range(7)]
        self.assertEqual(self._run(samples), [None] * 7)

    def test_flat_high_events_are_not_pinned(self):
        samples = [(100, SWAP_MAX, SWAP_MAX)] * 7  # at the swap cap, but reclaim is not being forced
        self.assertEqual(self._run(samples), [None] * 7)

    def test_one_calm_tick_keeps_the_stretch(self):
        samples = pinned_samples(4) + [(250, SWAP_MAX, SWAP_MAX)] + pinned_samples(3, start=300)
        out = self._run(samples)
        self.assertEqual(out[3], 120.0)
        self.assertEqual(out[4], 180.0)  # high did not rise: the one tolerated calm tick
        self.assertEqual(out[5:], [240.0, 300.0, 360.0])

    def test_two_calm_ticks_in_a_row_end_the_stretch(self):
        calm = [(250, SWAP_MAX, SWAP_MAX)] * 2
        out = self._run(pinned_samples(4) + calm + pinned_samples(3, start=300))
        self.assertEqual(out[4], 180.0)
        self.assertIsNone(out[5])
        self.assertEqual(out[6:], [0.0, 60.0, 120.0])  # a new stretch

    def test_the_calm_flag_marks_only_the_tolerated_tick(self):
        clock = {"t": 0.0}
        pm = sd_watchdog.PinnedMemory(read=Cgroup(pinned_samples(3) + [(200, SWAP_MAX, SWAP_MAX)]
                                                  + pinned_samples(2, start=300)),
                                      clock=lambda: clock["t"])
        flags = []
        for _ in range(6):
            pm.observe()
            flags.append(pm.calm)
            clock["t"] += 60
        self.assertEqual(flags, [False, False, False, True, False, False])

    def test_the_effective_swap_cap_is_the_smallest_on_the_way_up(self):
        with tempfile.TemporaryDirectory() as root:
            unit = os.path.join(root, "system.slice", "palace-daemon.service")
            os.makedirs(unit)
            for name, body in (("memory.events", "high 7\n"), ("memory.swap.current", "100\n"),
                               ("memory.swap.max", "max\n")):
                with open(os.path.join(unit, name), "w") as f:
                    f.write(body)
            self.assertEqual(sd_watchdog.read_memory(unit, root=root), (7, 100, None))
            with open(os.path.join(root, "system.slice", "memory.swap.max"), "w") as f:
                f.write(f"{GIB}\n")
            self.assertEqual(sd_watchdog.read_memory(unit, root=root), (7, 100, GIB))
            with open(os.path.join(unit, "memory.swap.max"), "w") as f:
                f.write(f"{3 * GIB}\n")
            self.assertEqual(sd_watchdog.read_memory(unit, root=root), (7, 100, GIB))
            with open(os.path.join(root, "memory.swap.max"), "w") as f:
                f.write("512\n")  # the root itself is not read: no cgroup above the hierarchy's top
            self.assertEqual(sd_watchdog.read_memory(unit, root=root), (7, 100, GIB))
            slice_cap = os.path.join(root, "system.slice", "memory.swap.max")
            with open(slice_cap, "w") as f:
                f.write("lots\n")  # malformed: the cap is unknown, not absent
            self.assertIsNone(sd_watchdog.read_memory(unit, root=root))
            with open(slice_cap, "w") as f:
                f.write(f"{GIB}\n")
            os.chmod(slice_cap, 0)  # unreadable: unknown too
            try:
                if os.access(slice_cap, os.R_OK):
                    self.skipTest("running as root: a 000 file stays readable")
                self.assertIsNone(sd_watchdog.read_memory(unit, root=root))
            finally:
                os.chmod(slice_cap, 0o644)
            os.remove(slice_cap)  # absent: that level adds no cap
            self.assertEqual(sd_watchdog.read_memory(unit, root=root), (7, 100, 3 * GIB))

    def test_an_unreadable_ancestor_cap_is_unknown_even_as_root(self):
        """The 000-file case above skips under root; this one raises PermissionError the way a non-root
        daemon sees it (review #356 r3), so privileged CI runs the unreadable branch too."""
        import builtins

        with tempfile.TemporaryDirectory() as root:
            unit = os.path.join(root, "system.slice", "palace-daemon.service")
            os.makedirs(unit)
            for name, body in (("memory.events", "high 7\n"), ("memory.swap.current", "100\n"),
                               ("memory.swap.max", "max\n")):
                with open(os.path.join(unit, name), "w") as f:
                    f.write(body)
            slice_cap = os.path.join(root, "system.slice", "memory.swap.max")
            with open(slice_cap, "w") as f:
                f.write(f"{GIB}\n")
            real_open = builtins.open

            def guarded(path, *a, **k):
                if os.fspath(path) == slice_cap:
                    raise PermissionError(13, "Permission denied", path)
                return real_open(path, *a, **k)

            with patch("builtins.open", side_effect=guarded):
                self.assertIsNone(sd_watchdog.read_memory(unit, root=root))
            self.assertEqual(sd_watchdog.read_memory(unit, root=root), (7, 100, GIB))

    def test_no_swap_cap_or_no_cgroup_never_fires(self):
        self.assertEqual(self._run([(100 + k, GIB, None) for k in range(7)]), [None] * 7)
        self.assertEqual(self._run([None] * 7), [None] * 7)

    def test_read_memory_parses_a_cgroup_dir(self):
        with tempfile.TemporaryDirectory() as d:
            for name, body in (("memory.events", "low 0\nhigh 4711\nmax 0\noom 0\n"),
                               ("memory.swap.current", "3221225472\n"), ("memory.swap.max", "3221225472\n")):
                with open(os.path.join(d, name), "w") as f:
                    f.write(body)
            self.assertEqual(sd_watchdog.read_memory(d), (4711, SWAP_MAX, SWAP_MAX))
            with open(os.path.join(d, "memory.swap.max"), "w") as f:
                f.write("max\n")
            self.assertEqual(sd_watchdog.read_memory(d), (4711, SWAP_MAX, None))
            os.remove(os.path.join(d, "memory.events"))
            self.assertIsNone(sd_watchdog.read_memory(d))

    def test_cgroup_dir_reads_the_v2_line(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("0::/system.slice/palace-daemon.service\n")
        try:
            self.assertEqual(sd_watchdog.cgroup_dir(f.name, root="/sys/fs/cgroup"),
                             "/sys/fs/cgroup/system.slice/palace-daemon.service")
        finally:
            os.remove(f.name)


def _n_iterations(n):
    calls = {"k": 0}

    async def _sleep(_secs):
        calls["k"] += 1
        if calls["k"] <= n:
            return None
        raise asyncio.CancelledError()

    return _sleep


class PinnedMemoryLoop(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_repair = dict(main._repair_state)
        main._repair_state.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.trigger_path = os.path.join(self.tmp.name, "watchdog-triggers.jsonl")

    async def asyncTearDown(self):
        main._repair_state.clear()
        main._repair_state.update(self._orig_repair)
        self.tmp.cleanup()

    async def _loop(self, samples, ticks, health=(200, 1.0), work=None):
        """``ticks`` loop iterations; the clock moves 60 s per pinned observation (one read each).

        ``health``: one (status, latency_s) for every tick, or a list with one per tick. ``work``: a list of
        (submitted, finished) counts, one per tick, or None for no bounded work at all."""
        fake = Cgroup(samples)
        clock = iter(1000.0 + 60.0 * k for k in range(1000))
        probes = list(health) if isinstance(health, list) else [health] * ticks
        latencies = iter(lat for _status, lat in probes)
        probe_t = {"t": 0.0, "start": True}

        def probe_clock():
            # two reads per probe: its start, then its end one latency later
            if probe_t["start"]:
                probe_t["start"] = False
                return probe_t["t"]
            probe_t["start"] = True
            probe_t["t"] += next(latencies)
            return probe_t["t"]

        counts = iter(work) if work is not None else None
        with patch("asyncio.sleep", side_effect=_n_iterations(ticks)), \
             patch.object(sd_watchdog, "read_memory", side_effect=lambda _cg: fake()), \
             patch.object(sd_watchdog, "_clock", side_effect=lambda: next(clock)), \
             patch.object(sd_watchdog, "_probe_clock", side_effect=probe_clock), \
             patch.object(sd_watchdog, "TRIGGER_PATH", self.trigger_path), \
             patch.object(main, "work_counts", side_effect=(lambda: next(counts)) if counts else (lambda: (0, 0))), \
             patch.object(main, "_sd_notify") as notify, \
             patch.object(sd_watchdog, "self_health", side_effect=[s for s, _lat in probes]):
            await main._watchdog_loop(180)
        return [c.args[0] for c in notify.call_args_list]

    def _record(self):
        with open(self.trigger_path) as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 1, "one trigger, one record")
        return json.loads(lines[-1])

    async def test_pinned_but_serving_never_restarts(self):
        """Wed 11-26: swap at its cap for hours, /health 200 in 1.1 s, work finishing: pressure, not a hang."""
        work = [(10 * k, 10 * k) for k in range(12)]  # every call finishes within its tick
        sent = await self._loop(pinned_samples(12), ticks=12, health=(200, 1.1), work=work)
        self.assertEqual(sent, ["WATCHDOG=1\n"] * 12)
        self.assertFalse(os.path.exists(self.trigger_path))

    async def test_pinned_with_slow_health_restarts_at_the_hold(self):
        """Sun 11-22: /health still answered now and then, slowly, so the keepalive kept the watchdog fed."""
        sent = await self._loop(pinned_samples(8), ticks=8, health=(200, 12.0))
        self.assertEqual(sent.index("WATCHDOG=trigger\n"), 6)  # tick 7: 300 s after the first pinned tick
        self.assertEqual(sent[:6], ["WATCHDOG=1\n"] * 6)  # a slow answer still feeds until the trigger
        rec = self._record()
        self.assertEqual(rec["trigger"], "pinned-memory")
        self.assertGreaterEqual(rec["pinned_s"], sd_watchdog.PINNED_HOLD_S)
        self.assertEqual(rec["swap_max"], SWAP_MAX)
        self.assertEqual((rec["stalled_ticks"], rec["good_ticks"]), (6, 0))

    async def test_a_health_answer_at_the_bound_is_stalled(self):
        sent = await self._loop(pinned_samples(8), ticks=8, health=(200, sd_watchdog.SLOW_HEALTH_S))
        self.assertEqual(sent.index("WATCHDOG=trigger\n"), 6)

    async def test_never_on_the_tolerated_calm_tick(self):
        """The hold is reached on a calm tick: the trigger waits for the next pinned one."""
        samples = pinned_samples(6) + [(350, SWAP_MAX, SWAP_MAX)] + pinned_samples(2, start=400)
        sent = await self._loop(samples, ticks=9, health=(200, 12.0))
        self.assertEqual(sent.index("WATCHDOG=trigger\n"), 7)

    async def test_good_ticks_from_an_earlier_stretch_do_not_count(self):
        """A healthy pinned stretch ends (two calm ticks); a new, stalled one restarts at its own hold."""
        samples = pinned_samples(4) + [(250, SWAP_MAX, SWAP_MAX)] * 2 + pinned_samples(8, start=400)
        health = [(200, 1.0)] * 6 + [(200, 12.0)] * 8
        sent = await self._loop(samples, ticks=14, health=health)
        self.assertEqual(sent.index("WATCHDOG=trigger\n"), 11)

    async def test_a_health_answer_just_under_the_bound_is_progress(self):
        sent = await self._loop(pinned_samples(8), ticks=8, health=(200, sd_watchdog.SLOW_HEALTH_S - 0.5))
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_pinned_with_stuck_work_restarts_even_when_health_is_fast(self):
        """Bounded tool calls outstanding and none finishing for a whole tick, tick after tick."""
        work = [(5, 2)] * 9  # 3 outstanding, nothing finishes
        sent = await self._loop(pinned_samples(9), ticks=9, health=(200, 1.0), work=work)
        self.assertIn("WATCHDOG=trigger\n", sent)

    async def test_work_that_finishes_is_progress(self):
        work = [(5 + k, 2 + k) for k in range(9)]  # outstanding, but one finishes every tick
        sent = await self._loop(pinned_samples(9), ticks=9, health=(200, 1.0), work=work)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_never_on_a_good_tick_even_at_the_hold(self):
        """Review #356 (CodeRabbit): the tick that reaches the hold must itself be stalled. Slow for six ticks,
        fast at the 7th (where the hold is reached): no trigger there; the slow 8th triggers."""
        slow, fast = (200, 12.0), (200, 1.0)
        sent = await self._loop(pinned_samples(8), ticks=8, health=[slow] * 6 + [fast, slow])
        self.assertEqual(sent[6], "WATCHDOG=1\n")
        self.assertEqual(sent.index("WATCHDOG=trigger\n"), 7)

    async def test_slow_health_while_work_finishes_is_progress(self):
        """Review #356 (CodeRabbit): bounded work finishing every tick is a daemon doing work, however slow its
        /health answer."""
        work = [(5 + k, 2 + k) for k in range(9)]
        sent = await self._loop(pinned_samples(9), ticks=9, health=(200, 12.0), work=work)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_a_missed_probe_stays_stalled_even_while_work_finishes(self):
        work = [(5 + k, 2 + k) for k in range(9)]
        sent = await self._loop(pinned_samples(9), ticks=9, health=(None, 1.0), work=work)
        self.assertIn("WATCHDOG=trigger\n", sent)

    async def test_one_good_tick_in_the_hold_still_restarts_two_do_not(self):
        slow, fast = (200, 12.0), (200, 1.0)
        one = [slow, slow, fast, slow, slow, slow, slow, slow]
        sent = await self._loop(pinned_samples(8), ticks=8, health=one)
        self.assertIn("WATCHDOG=trigger\n", sent)
        os.remove(self.trigger_path)
        two = [slow, slow, fast, slow, fast, slow, slow, slow]
        sent = await self._loop(pinned_samples(8), ticks=8, health=two)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_pinned_for_less_than_the_hold_keeps_feeding(self):
        sent = await self._loop(pinned_samples(5), ticks=5, health=(200, 12.0))
        self.assertEqual(sent, ["WATCHDOG=1\n"] * 5)
        self.assertFalse(os.path.exists(self.trigger_path))

    async def test_never_during_a_rebuild(self):
        import time

        main._repair_state.update(in_progress=True, mode="rebuild",
                                  progress={"beat": 1, "beat_at": time.monotonic(),
                                            "started_at_monotonic": time.monotonic()})
        with patch.object(sd_watchdog, "rebuild_quiet_s", return_value=5.0):
            sent = await self._loop(pinned_samples(8), ticks=8, health=(200, 12.0))
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def _rebuild_between(self, start_after, end_after, ticks=8, between_ticks=False, blip=False):
        """Pinned and slow every tick; a rebuild runs on the ticks after probe ``start_after`` up to probe
        ``end_after`` (each tick makes one probe: /health, or /repair/status during the rebuild). It begins
        inside that probe, or with ``between_ticks`` in the sleep before the next tick. With ``blip`` it
        begins (through main._begin_repair, as /repair does) and ends at that same point, so no state check
        of the loop ever sees it running (review #356 r3)."""
        import time

        calls = {"k": 0}
        state = main._repair_state

        def begin():
            if blip:
                main._begin_repair("rebuild")
                state.update(in_progress=False, mode=None, started_at=None)
                return
            state["rebuilds"] = state.get("rebuilds", 0) + 1
            state.update(in_progress=True, mode="rebuild",
                         progress={"beat": 1, "beat_at": time.monotonic(), "started_at_monotonic": time.monotonic()})

        base_sleep = _n_iterations(ticks)
        sleeps = {"k": 0}

        async def sleep(secs):
            sleeps["k"] += 1
            if between_ticks and sleeps["k"] == start_after + 1:
                begin()
            if between_ticks and not blip and sleeps["k"] == end_after + 1:
                state.update(in_progress=False, mode=None, progress=None)
            return await base_sleep(secs)

        def status():
            calls["k"] += 1
            if between_ticks:
                return 200
            if calls["k"] == start_after:
                begin()
            if calls["k"] == end_after and not blip:
                state.update(in_progress=False, mode=None, progress=None)
            return 200

        with patch.object(sd_watchdog, "rebuild_quiet_s", return_value=5.0):
            fake = Cgroup(pinned_samples(12))
            clock = iter(1000.0 + 60.0 * k for k in range(1000))
            with patch("asyncio.sleep", side_effect=sleep), \
                 patch.object(sd_watchdog, "read_memory", side_effect=lambda _cg: fake()), \
                 patch.object(sd_watchdog, "_clock", side_effect=lambda: next(clock)), \
                 patch.object(sd_watchdog, "_probe_clock", side_effect=iter([0.0, 12.0] * 20)), \
                 patch.object(sd_watchdog, "TRIGGER_PATH", self.trigger_path), \
                 patch.object(main, "_sd_notify") as notify, \
                 patch.object(sd_watchdog, "self_health", side_effect=lambda **_k: status()):
                await main._watchdog_loop(180)
        return [c.args[0] for c in notify.call_args_list]

    async def test_a_rebuild_restarts_the_hold(self):
        """Three pinned ticks, a two-tick rebuild, three pinned ones: the stretch before the rebuild does not
        count, so 120 s pinned after it is under the hold (it would be 300 s if the clock ran on)."""
        sent = await self._rebuild_between(start_after=3, end_after=5)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_a_rebuild_begun_between_ticks_restarts_the_hold(self):
        sent = await self._rebuild_between(start_after=3, end_after=5, between_ticks=True)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_a_rebuild_begun_during_the_triggering_probe_is_never_killed(self):
        """The 7th probe is the one after which the hold is reached; a rebuild starts while it is awaited."""
        sent = await self._rebuild_between(start_after=7, end_after=99)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_a_rebuild_begun_and_ended_during_the_triggering_probe_is_never_killed(self):
        sent = await self._rebuild_between(start_after=7, end_after=7, blip=True)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_a_rebuild_begun_and_ended_between_ticks_restarts_the_hold(self):
        """It runs wholly in the sleep before tick 4: ticks 4-8 are 240 s pinned, under the hold (without the
        count the stretch from tick 1 would reach it at tick 6)."""
        sent = await self._rebuild_between(start_after=3, end_after=3, between_ticks=True, blip=True)
        self.assertNotIn("WATCHDOG=trigger\n", sent)

    async def test_a_rebuild_long_past_does_not_block_a_later_restart(self):
        """One blip before tick 1, then pinned and slow for the whole hold: the count is read once per change,
        so the later stretch still restarts."""
        sent = await self._rebuild_between(start_after=0, end_after=0, between_ticks=True, blip=True)
        self.assertIn("WATCHDOG=trigger\n", sent)

    def test_begin_repair_counts_rebuilds_only(self):
        before = main._repair_state.get("rebuilds", 0)
        try:
            main._begin_repair("light")
            self.assertEqual(main._repair_state.get("rebuilds", 0), before)
            main._begin_repair("rebuild")
            self.assertEqual(main._repair_state["rebuilds"], before + 1)
            self.assertEqual((main._repair_state["in_progress"], main._repair_state["mode"]), (True, "rebuild"))
        finally:
            main._repair_state.update(in_progress=False, mode=None, started_at=None)

    async def test_the_same_ticks_with_no_rebuild_do_restart(self):
        sent = await self._rebuild_between(start_after=99, end_after=99)
        self.assertIn("WATCHDOG=trigger\n", sent)

    async def test_an_unreadable_cgroup_is_logged_once_and_never_fires(self):
        with patch.object(main._log, "warning") as warn:
            sent = await self._loop([None] * 8, ticks=8, health=(200, 12.0))
        self.assertNotIn("WATCHDOG=trigger\n", sent)
        msgs = [c.args[0] for c in warn.call_args_list if "cgroup memory files" in c.args[0]]
        self.assertEqual(len(msgs), 1)

class WorkCounts(unittest.IsolatedAsyncioTestCase):
    """main.work_counts: bounded tool calls submitted and finished, the watchdog's work signal."""

    def _req(self, tool):
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": {"query": "q"}}}

    async def _drain(self):
        for _ in range(20):
            await asyncio.sleep(0.01)

    async def test_a_bounded_call_counts_submitted_then_finished(self):
        before = main.work_counts()
        with patch.object(main._mp, "handle_request", return_value={"jsonrpc": "2.0", "id": 1, "result": {}}), \
             patch.object(main, "_tool_inflight", 0):
            await main._call(self._req("mempalace_search"))
            await self._drain()
        after = main.work_counts()
        self.assertEqual((after[0] - before[0], after[1] - before[1]), (1, 1))

    async def test_a_failing_worker_still_counts_finished(self):
        before = main.work_counts()

        def boom(_req):
            raise RuntimeError("handler failed")

        with patch.object(main._mp, "handle_request", side_effect=boom), patch.object(main, "_tool_inflight", 0):
            await main._call(self._req("mempalace_search"))
            await self._drain()
        after = main.work_counts()
        self.assertEqual((after[0] - before[0], after[1] - before[1]), (1, 1))

    async def test_a_shared_box_keeps_each_submissions_own_count(self):
        """Review #356 r5: a caller may pass one box to overlapping calls. An exempt call made with it while a
        bounded one runs must not change how the bounded one's finish is counted."""
        import threading

        gate = threading.Event()

        def handler(req):
            if req["params"]["name"] == "mempalace_search":
                gate.wait(5)
            return {"jsonrpc": "2.0", "id": 1, "result": {}}

        before = main.work_counts()
        box = {}
        with patch.object(main._mp, "handle_request", side_effect=handler), patch.object(main, "_tool_inflight", 0):
            a = asyncio.create_task(main._call(self._req("mempalace_search"), box=box))
            for _ in range(200):
                if main.work_counts()[0] > before[0]:
                    break
                await asyncio.sleep(0.01)
            await main._call(self._req("mempalace_mine"), box=box)
            gate.set()
            await a
            await self._drain()
        after = main.work_counts()
        self.assertEqual((after[0] - before[0], after[1] - before[1]), (1, 1))

    async def test_a_bounded_call_cancelled_while_queued_counts_finished(self):
        """Review #356 r5: cancelled before a worker took it, _run_tracked never runs; without a finish the
        watchdog would read work outstanding forever (a false 'no progress'). Checked before the queue moves."""
        import concurrent.futures
        import threading

        gate = threading.Event()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        pool.submit(gate.wait, 5)  # holds the only worker: the call below queues
        before = main.work_counts()
        try:
            with patch.object(main._mp, "handle_request", return_value={"jsonrpc": "2.0", "id": 1, "result": {}}), \
                 patch.object(main, "_tool_inflight", 0), patch.object(main, "_TOOL_EXECUTOR", pool):
                t = asyncio.create_task(main._call(self._req("mempalace_search")))
                for _ in range(200):
                    if main.work_counts()[0] > before[0]:
                        break
                    await asyncio.sleep(0.01)
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
                await self._drain()
                after = main.work_counts()
        finally:
            gate.set()
            pool.shutdown(wait=True)
        self.assertEqual((after[0] - before[0], after[1] - before[1]), (1, 1))

    async def test_the_exempt_long_mine_is_not_counted(self):
        before = main.work_counts()
        with patch.object(main._mp, "handle_request", return_value={"jsonrpc": "2.0", "id": 1, "result": {}}), \
             patch.object(main, "_tool_inflight", 0):
            await main._call(self._req("mempalace_mine"))
            await self._drain()
        self.assertEqual(main.work_counts(), before)

    def test_work_stalled_needs_work_outstanding_a_whole_tick(self):
        seq = iter([(0, 0), (1, 0), (1, 0), (1, 1), (2, 1), (2, 1)])
        p = sd_watchdog.Progress(counts=lambda: next(seq))
        got = [p.work_stalled() for _ in range(6)]
        # tick 2: one call submitted just now, nothing outstanding at tick 1: not stalled yet
        self.assertEqual(got, [False, False, True, False, False, True])

    def test_a_counter_that_raises_is_no_work_signal(self):
        def broken():
            raise RuntimeError("x")

        p = sd_watchdog.Progress(counts=broken)
        self.assertFalse(p.work_stalled())
        self.assertFalse(sd_watchdog.Progress(counts=None).work_stalled())


if __name__ == "__main__":
    unittest.main()
