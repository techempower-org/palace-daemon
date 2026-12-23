"""The shipped systemd unit arms the hang watchdog.

2026-11-19 the daemon hung for 7 h (every endpoint timing out, memory at its
MemoryHigh) while systemd still called it active: sd_watchdog.watchdog_loop
existed but the unit had no WatchdogSec, so systemd never armed a watchdog (with WatchdogSec set, an unset
NotifyAccess defaults to main). These read palace-daemon.service as shipped.
"""
import configparser
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
UNIT = ROOT / "palace-daemon.service"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import sd_watchdog  # noqa: E402  (stdlib-only: the startup feed's bound)


def _service():
    cp = configparser.ConfigParser(strict=False, interpolation=None, delimiters=("=",))
    cp.optionxform = str  # systemd keys are case-sensitive
    cp.read_string(UNIT.read_text())
    return cp["Service"]


def _seconds(value: str) -> int:
    v = value.strip()
    for suffix, mult in (("min", 60), ("s", 1)):
        if v.endswith(suffix):
            return int(v[: -len(suffix)]) * mult
    return int(v)


class ServiceUnit(unittest.TestCase):
    def test_watchdog_is_armed(self):
        svc = _service()
        self.assertIn("WatchdogSec", svc, "no WatchdogSec: watchdog_loop never pings and a hang is never killed")
        secs = _seconds(svc["WatchdogSec"])
        # Startup measured at 3-8 s; the loop's first ping lands at WatchdogSec/2 after startup.
        self.assertGreaterEqual(secs, 60)
        self.assertLessEqual(secs, 600, "a watchdog slower than 10 min leaves the palace down too long")

    def test_notifications_reach_systemd(self):
        svc = _service()
        if svc.get("Type", "simple") != "notify":
            # explicit, not left to the WatchdogSec default: the sender must be the main process
            # (tests/test_watchdog_rebuild.py TestNotifySender), and "none" would drop WATCHDOG=1
            self.assertIn(svc.get("NotifyAccess", "main"), ("main", "all"))

    def test_restarts_are_spaced_and_limited(self):
        # review #345 r1: a daemon aborted again and again stops (failed) instead of a restart storm
        cp = configparser.ConfigParser(strict=False, interpolation=None, delimiters=("=",))
        cp.optionxform = str
        cp.read_string(UNIT.read_text())
        self.assertGreaterEqual(_seconds(_service().get("RestartSec", "0")), 5)
        self.assertGreater(int(cp["Unit"].get("StartLimitBurst", "0")), 1)
        self.assertGreaterEqual(_seconds(cp["Unit"].get("StartLimitIntervalSec", "0")),
                                5 * _seconds(_service()["WatchdogSec"]))

    def test_the_start_limit_window_holds_every_watchdog_storm(self):
        # review #345 r3-r5: Burst of the longest abort cycle must fit inside the window, or the counter never
        # reaches the burst and that storm never ends. One activation can spend every feed bound in sequence
        # (a slow start, then a silent rebuild), so the longest cycle is their SUM, plus one tick of detection
        # lag, plus WatchdogSec + RestartSec: 600 + 1800 + 60 + 180 + 10 = 2650 s.
        cp = configparser.ConfigParser(strict=False, interpolation=None, delimiters=("=",))
        cp.optionxform = str
        cp.read_string(UNIT.read_text())
        svc = _service()
        burst = int(cp["Unit"]["StartLimitBurst"])
        window = _seconds(cp["Unit"]["StartLimitIntervalSec"])
        wdog = _seconds(svc["WatchdogSec"])
        base = wdog + _seconds(svc["RestartSec"])
        self.assertEqual(set(sd_watchdog.FEED_BOUNDS_S), {"running", "startup", "rebuild"})
        longest = sum(sd_watchdog.FEED_BOUNDS_S.values()) + sd_watchdog.watchdog_tick(wdog) + base
        self.assertLess(burst * longest, window, {"longest_cycle_s": longest, "burst": burst})
        # the weaker per-bound check, kept as a second guard
        self.assertLess(burst * (max(sd_watchdog.FEED_BOUNDS_S.values()) + base), window)

    def test_every_feed_bound_in_the_module_is_counted(self):
        # a *_MAX_S bound added to sd_watchdog without an entry in FEED_BOUNDS_S would escape the window test
        bounds = {v for k, v in vars(sd_watchdog).items() if k.endswith("_MAX_S") and isinstance(v, int)}
        self.assertTrue(bounds)
        self.assertLessEqual(bounds, set(sd_watchdog.FEED_BOUNDS_S.values()))

    def test_the_rebuild_stall_budget_can_only_tighten(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"PALACE_REBUILD_STALL_S": "99999"}):
            self.assertEqual(sd_watchdog.rebuild_stall_s(), sd_watchdog.REBUILD_STALL_MAX_S)
        with mock.patch.dict(os.environ, {"PALACE_REBUILD_STALL_S": "600"}):
            self.assertEqual(sd_watchdog.rebuild_stall_s(), 600)

    def test_the_startup_feed_defaults_to_its_bound(self):
        import inspect
        default = inspect.signature(sd_watchdog.startup_keepalive).parameters["max_secs"].default
        self.assertEqual(default, sd_watchdog.STARTUP_FEED_MAX_S)
        self.assertLessEqual(sd_watchdog.STARTUP_FEED_MAX_S, 600)

    def test_restart_follows_a_watchdog_abort(self):
        self.assertIn(_service().get("Restart"), ("always", "on-failure", "on-watchdog", "on-abnormal"))


def _bytes(value: str) -> int:
    v = value.strip()
    for suffix, mult in (("G", 1 << 30), ("M", 1 << 20), ("K", 1 << 10)):
        if v.endswith(suffix):
            return int(v[: -len(suffix)]) * mult
    return int(v)


def _unit_section():
    cp = configparser.ConfigParser(strict=False, interpolation=None, delimiters=("=",))
    cp.optionxform = str
    cp.read_string(UNIT.read_text())
    return cp["Unit"]


class FoldedDropIns(unittest.TestCase):
    """2026-11-21: the settings that lived only in host drop-ins are in the shipped unit (row 34831d29)."""

    def test_memory_is_capped_with_reclaim_before_the_oom_line(self):
        s = _service()
        high, top = _bytes(s["MemoryHigh"]), _bytes(s["MemoryMax"])
        self.assertLess(high, top, "MemoryHigh must sit below MemoryMax, or reclaim never starts before the OOM")
        self.assertGreaterEqual(top, 6 << 30, "4 G OOMed on a real drain burst (2026-10-24)")
        self.assertIn("MemorySwapMax", s)

    def test_an_oom_kill_of_a_mine_child_does_not_stop_the_daemon(self):
        self.assertEqual(_service().get("OOMPolicy"), "continue")

    def test_it_waits_for_the_projects_mount(self):
        self.assertIn("/home/jp/Projects", _unit_section().get("RequiresMountsFor", "").split())

    def test_no_comment_describes_a_cap_that_is_not_set(self):
        self.assertNotIn("MemoryMax=2G drop-in", UNIT.read_text())

    def test_malloc_arenas_are_capped_in_the_unit(self):
        """2026-12-10 (row d1a7cc71): MALLOC_ARENA_MAX=8 lived only in a host drop-in since 11-23."""
        self.assertEqual(_effective_environment().get("MALLOC_ARENA_MAX"), "8")

    def test_io_is_best_effort_at_the_lowest_priority(self):
        """2026-12-23 (Sen 12:0x, plan iostall #5748): the daemon was nvme0n1's top reader, 34.9 MB/min, the disk
        70% busy. Best-effort 7 lets a lane's own I/O go first; the idle class could starve a search under load."""
        s = _service()
        self.assertEqual(s.get("IOSchedulingClass"), "best-effort")
        self.assertEqual(s.get("IOSchedulingPriority"), "7")

    def test_onnxruntime_telemetry_is_off_in_the_unit(self):
        """2026-12-16 (row 1a2944a5): ONNX Runtime 1.29+ sends 1DS telemetry unless this is 1 when it loads."""
        self.assertEqual(_effective_environment().get("ORT_DISABLE_TELEMETRY"), "1")

    def test_the_environment_reader_sees_resets_overrides_and_unsets(self):
        """The reader above must fail where systemd would not apply the cap."""
        base = "[Service]\nEnvironment=MALLOC_ARENA_MAX=8\n"
        self.assertEqual(_effective_environment(base).get("MALLOC_ARENA_MAX"), "8")
        self.assertNotIn("MALLOC_ARENA_MAX", _effective_environment(base + "Environment=\n"))
        self.assertEqual(
            _effective_environment(base + 'Environment="A=1" MALLOC_ARENA_MAX=16\n')["MALLOC_ARENA_MAX"], "16")
        self.assertNotIn("MALLOC_ARENA_MAX", _effective_environment(base + "UnsetEnvironment=MALLOC_ARENA_MAX\n"))
        # systemd removes after every Environment= is in, wherever the UnsetEnvironment= line sits
        self.assertNotIn("MALLOC_ARENA_MAX", _effective_environment(
            "[Service]\nUnsetEnvironment=MALLOC_ARENA_MAX\nEnvironment=MALLOC_ARENA_MAX=8\n"))
        # NAME=VALUE removes only that exact assignment; an empty UnsetEnvironment= clears the removal list
        self.assertEqual(_effective_environment(base + "UnsetEnvironment=MALLOC_ARENA_MAX=16\n")["MALLOC_ARENA_MAX"], "8")
        self.assertNotIn("MALLOC_ARENA_MAX", _effective_environment(base + "UnsetEnvironment=MALLOC_ARENA_MAX=8\n"))
        self.assertEqual(_effective_environment(
            base + "UnsetEnvironment=MALLOC_ARENA_MAX\nUnsetEnvironment=\n")["MALLOC_ARENA_MAX"], "8")
        self.assertNotIn("MALLOC_ARENA_MAX", _effective_environment(base.replace("[Service]", "[Unit]")))
        self.assertEqual(_effective_environment(base + "#Environment=MALLOC_ARENA_MAX=1\n")["MALLOC_ARENA_MAX"], "8")
        with self.assertRaises(ValueError):
            _effective_environment(base + "Environment=A=1 \\\n  MALLOC_ARENA_MAX=2\n")


def _effective_environment(text: str | None = None) -> dict:
    """[Service] Environment= as systemd applies it within this one file: assignments in order, the last one
    wins, an empty Environment= resets the list. UnsetEnvironment= entries are collected (an empty one clears
    them) and applied after every assignment, as systemd does: NAME drops the variable, NAME=VALUE drops it only
    when that is its value. Words are split as systemd does for these keys (quotes group, whitespace
    separates). A continued line raises: this reader does not model it, so the unit must not use one. Drop-ins
    and EnvironmentFile= are host state, checked at deploy."""
    import shlex

    env: dict = {}
    unset: list = []
    section = None
    for raw in (UNIT.read_text() if text is None else text).splitlines():
        ln = raw.strip()
        if not ln or ln[0] in "#;":
            continue
        if ln.startswith("[") and ln.endswith("]"):
            section = ln[1:-1]
            continue
        if ln.endswith("\\"):
            raise ValueError(f"continued line not modelled: {raw!r}")
        if section != "Service" or "=" not in ln:
            continue
        key, value = (p.strip() for p in ln.split("=", 1))
        if key == "Environment":
            if not value:
                env.clear()
                continue
            for word in shlex.split(value):
                name, _, val = word.partition("=")
                env[name] = val
        elif key == "UnsetEnvironment":
            if not value:
                unset.clear()
                continue
            unset.extend(shlex.split(value))
    for word in unset:
        name, eq, val = word.partition("=")
        if not eq or env.get(name) == val:
            env.pop(name, None)
    return env


if __name__ == "__main__":
    unittest.main()
