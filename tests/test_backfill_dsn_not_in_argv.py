"""POST /backfill-age hands the Postgres DSN to its child in the environment, never in argv.

argv is readable by every local user through /proc/<pid>/cmdline and ps, and a DSN carries the database
password. A real child is started through the real route handler; a stand-in executable takes the
interpreter's place and prints its argv and a SHA-256 of the DSN it got in its environment (never the
value). The DSN is a fake built at run time and reaches the route through the config, not the daemon's
environment, so a child that merely inherited the daemon's environment would get none.
"""

import asyncio
import hashlib
import os
import pathlib
import secrets
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import backfill_routes
import main
from search_models import BackfillAgeBody

STANDIN = """#!/bin/sh
for a in "$0" "$@"; do echo "arg=$a"; done
printf 'dsn_sha=%s\\n' "$(printf %s "${MEMPALACE_POSTGRES_DSN:-}" | sha256sum | cut -d' ' -f1)"
"""


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("sha256sum"), "Linux with sha256sum only")
class TestBackfillDsnNotInArgv(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.password = "FAKE-" + secrets.token_hex(12)
        self.dsn = f"postgresql://u:{self.password}@h/db"
        self.tmp = tempfile.TemporaryDirectory()
        self.standin = os.path.join(self.tmp.name, "standin.sh")
        pathlib.Path(self.standin).write_text(STANDIN)
        os.chmod(self.standin, stat.S_IRWXU)
        mp = MagicMock()
        mp._config.backend = "postgres"
        mp.MempalaceConfig.return_value.postgres_dsn = self.dsn
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN"}
        env["PALACE_MINE_LOW_PRIORITY"] = "0"  # this test is about argv and env, not priority
        self._patches = [
            patch.dict(os.environ, env, clear=True),
            patch.object(main, "_check_auth", return_value=None),
            patch.object(main, "_mp", mp),
            patch.object(backfill_routes.sys, "executable", self.standin),
            patch.object(backfill_routes, "_backfill_takes_env_dsn", return_value=True, create=True),
        ]
        for p in self._patches:
            p.start()
        backfill_routes._backfill_state.clear()
        backfill_routes._backfill_state["in_progress"] = False

    async def asyncTearDown(self):
        # A backfill a test started must end while the stand-in is still patched in: otherwise it would
        # start the real mempalace.backfill_age against the fake DSN after teardown.
        for _ in range(200):
            if not backfill_routes._backfill_state.get("in_progress"):
                break
            await asyncio.sleep(0.05)
        for p in reversed(self._patches):
            p.stop()
        backfill_routes._backfill_state.clear()
        backfill_routes._backfill_state["in_progress"] = False
        self.tmp.cleanup()

    async def _run(self, wing=None):
        request = MagicMock()
        request.app.state.active_mines = set()
        out = await backfill_routes.backfill_age(request, BackfillAgeBody(wing=wing) if wing else BackfillAgeBody(), None)
        self.assertEqual(out["status"], "started")
        self.assertNotIn(self.password, repr(out))
        for _ in range(200):
            if not backfill_routes._backfill_state.get("in_progress"):
                break
            await asyncio.sleep(0.05)
        state = backfill_routes._backfill_state
        self.assertEqual(state.get("returncode"), 0, "stand-in child failed")
        lines = state.get("output_lines", [])
        return [line[4:] for line in lines if line.startswith("arg=")], next(
            line[8:] for line in lines if line.startswith("dsn_sha=")
        )

    async def test_no_argv_element_holds_the_dsn_or_its_password(self):
        argv, _sha = await self._run()
        self.assertTrue(argv, "the stand-in printed no argv")
        for a in argv:
            self.assertNotIn(self.password, a)
            self.assertNotIn(self.dsn, a)
        self.assertNotIn("--dsn", argv)

    async def test_the_child_gets_the_dsn_in_its_environment(self):
        _argv, sha = await self._run()
        self.assertEqual(sha, hashlib.sha256(self.dsn.encode()).hexdigest())

    async def test_an_old_mempalace_gets_a_refusal_not_the_argv_form(self):
        request = MagicMock()
        request.app.state.active_mines = set()
        raised = None
        with (
            patch.object(backfill_routes, "_backfill_takes_env_dsn", return_value=False, create=True),
            patch("asyncio.create_subprocess_exec", side_effect=RuntimeError("must not spawn")) as spawn,
        ):
            try:
                await backfill_routes.backfill_age(request, BackfillAgeBody(), None)
            except backfill_routes.HTTPException as e:
                raised = e
            await asyncio.sleep(0.2)  # a background task the route started runs while the spawn is still mocked
        spawn.assert_not_called()
        self.assertIsNotNone(raised, "the route started a backfill instead of refusing")
        self.assertEqual(raised.status_code, 503)
        self.assertNotIn(self.password, str(raised.detail))


class TestTakesEnvDsnProbe(unittest.TestCase):
    def test_it_reads_the_installed_backfill_age(self):
        fake = MagicMock(DSN_ENV="MEMPALACE_POSTGRES_DSN")
        with patch.dict(sys.modules, {"mempalace.backfill_age": fake}), patch("mempalace.backfill_age", fake, create=True):
            self.assertTrue(backfill_routes._backfill_takes_env_dsn())
        old = MagicMock(spec=[])  # no DSN_ENV: a mempalace from before the env fallback
        with patch.dict(sys.modules, {"mempalace.backfill_age": old}), patch("mempalace.backfill_age", old, create=True):
            self.assertFalse(backfill_routes._backfill_takes_env_dsn())


if __name__ == "__main__":
    unittest.main()
