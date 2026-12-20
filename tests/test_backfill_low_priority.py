"""POST /backfill-age starts its child at mine-child priority (idle I/O class, niceness +10 capped at 19), with its env kept.

A real child is started through the real route handler. A stand-in executable takes the place of the
Python interpreter; it prints its own I/O class (``ionice -p $$``), its niceness and a few chosen names from its
environment, and the test reads them back from the route's output buffer. The parent's own I/O class
must not change, nor its niceness, both read before the spawn: lowering the daemon would slow /search, which keeps
the unit's priority.
"""

import asyncio
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import backfill_routes
import main
from search_models import BackfillAgeBody

STANDIN = """#!/bin/sh
echo "class=$(ionice -p $$)"
echo "nice=$(nice)"
env | cut -d= -f1 | grep -E '^(MEMPALACE_BACKEND|UNLISTED_STANDIN_NAME|MEMPALACE_API_KEY|MEMPALACE_POSTGRES_DSN)$' | sed 's/^/env=/'
"""


def _ioclass(pid: int) -> str:
    return subprocess.run(["ionice", "-p", str(pid)], capture_output=True, text=True, check=True).stdout.strip()


# The test process's own class, read once before any test runs: a test that lowered the parent must not
# make the later tests skip as if the process had started out idle.
# The real interpreter, read at import: the tests patch sys.executable (the backfill's stand-in) while they run
_PYTHON = sys.executable
_START_CLASS = _ioclass(os.getpid()) if sys.platform.startswith("linux") and shutil.which("ionice") else ""


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("ionice") and shutil.which("nice"),
                     "Linux with ionice and nice only")
class TestBackfillChildPriority(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if _START_CLASS.startswith("idle"):
            self.skipTest("the test process started in the idle class, so a lowered child looks the same")
        self.parent_class = _ioclass(os.getpid())
        self.parent_nice = os.nice(0)  # before any spawn, so a spawn that renices the parent cannot move the expectation
        self.assertEqual(self.parent_class, _START_CLASS, "an earlier spawn lowered the test process itself")
        self.tmp = tempfile.TemporaryDirectory()
        self.standin = os.path.join(self.tmp.name, "standin.sh")
        pathlib.Path(self.standin).write_text(STANDIN)
        os.chmod(self.standin, stat.S_IRWXU)
        mp = MagicMock()
        mp._config.backend = "postgres"
        self._patches = [
            patch.dict(os.environ, {
                "PALACE_MINE_LOW_PRIORITY": "1",
                "MEMPALACE_POSTGRES_DSN": "postgresql://stand-in/db",
                "MEMPALACE_BACKEND": "postgres",       # on the mine allowlist
                "UNLISTED_STANDIN_NAME": "x",          # not on the mine allowlist
                "MEMPALACE_API_KEY": "x",              # dropped by the mine allowlist (credential-shaped)
            }),
            patch.object(main, "_check_auth", return_value=None),
            patch.object(main, "_mp", mp),
            patch.object(backfill_routes.sys, "executable", self.standin),
            # The capability probe has its own tests; this file is about priority.
            patch.object(backfill_routes, "_backfill_takes_env_dsn", new=AsyncMock(return_value=True)),
        ]
        for p in self._patches:
            p.start()
        backfill_routes._backfill_state.clear()
        backfill_routes._backfill_state["in_progress"] = False

    async def asyncTearDown(self):
        for p in reversed(self._patches):
            p.stop()
        backfill_routes._backfill_state.clear()
        backfill_routes._backfill_state["in_progress"] = False
        self.tmp.cleanup()

    async def _run(self) -> dict:
        request = MagicMock()
        request.app.state.active_mines = set()
        out = await backfill_routes.backfill_age(request, BackfillAgeBody(), None)
        self.assertEqual(out["status"], "started")
        for _ in range(200):
            if not backfill_routes._backfill_state.get("in_progress"):
                break
            await asyncio.sleep(0.05)
        state = backfill_routes._backfill_state
        self.assertEqual(state.get("returncode"), 0, state.get("error"))
        lines = state.get("output_lines", [])
        self.assertEqual(_ioclass(os.getpid()), self.parent_class, "the spawn lowered the parent")
        self.assertEqual(os.nice(0), self.parent_nice, "the spawn reniced the parent")
        return {
            "class": next(line[6:] for line in lines if line.startswith("class=")),
            "nice": int(next(line[5:] for line in lines if line.startswith("nice="))),
            "env": {line[4:] for line in lines if line.startswith("env=")},
        }

    async def test_the_child_is_idle_and_niced_and_the_parent_is_unchanged(self):
        child = await self._run()
        self.assertEqual(child["class"], "idle")   # the I/O class: checked at any parent niceness
        self.assertEqual(_ioclass(os.getpid()), self.parent_class)
        self.assertEqual(os.nice(0), self.parent_nice)
        # The CPU niceness: at parent nice 19, min(19, nice + 10) is 19 and a child that was never reniced has it too,
        # so the check could not fail there; it is skipped with that reason. Below 19 it is strict.
        with self.subTest("the child is reniced"):
            if self.parent_nice >= 19:
                self.skipTest("the test process already runs at nice 19: min(19, nice + 10) is 19, which a child that only inherits its niceness also has, so this check could not fail (the I/O class was still checked)")
            self.assertEqual(child["nice"], min(19, self.parent_nice + 10))
            self.assertGreater(child["nice"], self.parent_nice)

    def test_at_parent_nice_19_the_cpu_check_is_reported_skipped_not_passed(self):
        """The test above, run in a child interpreter at nice 19: its CPU subtest is reported as skipped, with the
        reason, and the test still runs its I/O-class assertion (it does not pass the CPU check vacuously)."""
        # The package-qualified id: run as `python -m tests.test_backfill_low_priority`, __name__ is "__main__".
        name = f"tests.test_backfill_low_priority.{type(self).__name__}.test_the_child_is_idle_and_niced_and_the_parent_is_unchanged"
        # nice -n adds to the parent's niceness: 19 - parent reaches 19 from any parent, a negative one included.
        r = subprocess.run(["nice", "-n", str(19 - self.parent_nice), _PYTHON, "-m", "unittest", "-v", name],
                           cwd=pathlib.Path(__file__).resolve().parent.parent, capture_output=True, text=True,
                           timeout=120, check=False)   # the returncode is asserted below, with the output
        out = r.stdout + r.stderr
        if "started in the idle class" in out:
            self.skipTest("the child interpreter started in the idle class (the whole test skips there)")
        self.assertEqual(r.returncode, 0, out[-2000:])
        self.assertIn("the test process already runs at nice 19", out)
        self.assertIn("skipped=1", out.replace(" ", ""), out[-2000:])

    async def test_the_child_keeps_the_daemons_environment(self):
        """The mine allowlist is not applied to the backfill child: it drops TLS settings (see #402)."""
        child = await self._run()
        for name in ("MEMPALACE_BACKEND", "UNLISTED_STANDIN_NAME", "MEMPALACE_API_KEY", "MEMPALACE_POSTGRES_DSN"):
            self.assertIn(name, child["env"])

    async def test_the_daemon_switch_turns_it_off_for_backfill_too(self):
        with patch.dict(os.environ, {"PALACE_MINE_LOW_PRIORITY": "0"}):
            child = await self._run()
        self.assertEqual(child["class"], self.parent_class)
        self.assertEqual(child["nice"], self.parent_nice)


if __name__ == "__main__":
    unittest.main()
