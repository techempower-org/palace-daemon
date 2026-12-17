"""POST /backfill-age hands the Postgres DSN to its child in the environment, never in argv.

argv is readable by every local user through /proc/<pid>/cmdline and ps, and a DSN carries the database
password. A real child is started through the real route handler; a stand-in executable takes the
interpreter's place and prints its argv, the names in its environment and a SHA-256 of the DSN it got
(never the value). The DSN is a fake built at run time and reaches the route through the config, not the
daemon's environment, so a child that merely inherited the daemon's environment would get none.

The capability probe is tested against a real interpreter from a throwaway virtualenv whose site-packages
holds a fake ``mempalace``, so what the probe reports and what the child runs come from a real import.
"""

import asyncio
import glob
import hashlib
import logging
import os
import pathlib
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

import backfill_routes
import main
from search_models import BackfillAgeBody

STANDIN = """#!/bin/sh
for a in "$0" "$@"; do echo "arg=$a"; printf 'arghex=%s\\n' "$(printf %s "$a" | od -An -v -tx1 | tr -d ' \\n')"; done
env | cut -d= -f1 | sed 's/^/envname=/'
env | grep -E '^PG[A-Z]*=' | sed 's/^/pgvalue=/'
printf 'dsn_sha=%s\\n' "$(printf %s "${MEMPALACE_POSTGRES_DSN:-}" | sha256sum | cut -d' ' -f1)"
"""

# A child that prints the DSN and then hangs until it is killed.
HANGING = """#!/bin/sh
echo "still connecting to $MEMPALACE_POSTGRES_DSN"
exec sleep 30
"""


async def _wait_done():
    for _ in range(200):
        if not backfill_routes._backfill_state.get("in_progress"):
            return
        await asyncio.sleep(0.05)


def _broken_driver(message):
    driver = MagicMock(OperationalError=type("OperationalError", (Exception,), {}))
    driver.connect.side_effect = ValueError(message)
    return driver


class _RouteCase(unittest.IsolatedAsyncioTestCase):
    """The real route handler with the interpreter replaced by a stand-in script."""

    SCRIPT = STANDIN
    DSN_PASSWORD_SUFFIX = ""

    async def asyncSetUp(self):
        self.password = "FAKE-" + secrets.token_hex(12) + self.DSN_PASSWORD_SUFFIX
        self.dsn = f"postgresql://u:{self.password}@h/db"
        self.tmp = tempfile.TemporaryDirectory()
        self.standin = os.path.join(self.tmp.name, "standin.sh")
        self._write_script(self.SCRIPT)
        mp = MagicMock()
        mp._config.backend = "postgres"
        mp.MempalaceConfig.return_value.postgres_dsn = self.dsn
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN" and not k.startswith("PG")}
        env["PALACE_MINE_LOW_PRIORITY"] = "0"  # this test is about argv and env, not priority
        self._patches = [
            patch.dict(os.environ, env, clear=True),
            patch.object(main, "_check_auth", return_value=None),
            patch.object(main, "_check_viz_auth", return_value=None),
            patch.object(main, "_mp", mp),
            patch.object(backfill_routes.sys, "executable", self.standin),
            patch.object(backfill_routes, "_backfill_takes_env_dsn", new=AsyncMock(return_value=True)),
        ]
        for p in self._patches:
            p.start()
        backfill_routes._backfill_state.clear()
        backfill_routes._backfill_state["in_progress"] = False
        self.active = set()

    def _write_script(self, text):
        pathlib.Path(self.standin).write_text(text)
        os.chmod(self.standin, stat.S_IRWXU)

    async def asyncTearDown(self):
        # A backfill a test started must end while the stand-in is still patched in: otherwise it would
        # start the real mempalace.backfill_age against the fake DSN after teardown.
        for proc in list(self.active):
            if proc.returncode is None:
                proc.kill()
        await _wait_done()
        for p in reversed(self._patches):
            p.stop()
        backfill_routes._backfill_state.clear()
        backfill_routes._backfill_state["in_progress"] = False
        self.tmp.cleanup()

    async def _start(self, wing=None):
        request = MagicMock()
        request.app.state.active_mines = self.active
        out = await backfill_routes.backfill_age(request, BackfillAgeBody(wing=wing) if wing else BackfillAgeBody(), None)
        self.assertEqual(out["status"], "started")
        self._assert_secret_absent(repr(out))
        return out

    def _assert_secret_absent(self, text):
        self.assertNotIn(self.password, text)
        self.assertNotIn(self.dsn, text)


class TestBackfillDsnNotInArgv(_RouteCase):
    # Percent-encoded, so the decoded spelling differs from the raw one and is checked on its own.
    DSN_PASSWORD_SUFFIX = "%2Fq%40"

    async def _run(self):
        await self._start()
        await _wait_done()
        state = backfill_routes._backfill_state
        self.assertEqual(state.get("returncode"), 0, "stand-in child failed")
        lines = state.get("output_lines", [])
        # Read from the hex lines: relay replacement cannot touch a secret that is hex-encoded, so this
        # is the argv the child received, not what survived redaction.
        argv = [bytes.fromhex(line[7:]).decode() for line in lines if line.startswith("arghex=")]
        names = {line[8:] for line in lines if line.startswith("envname=")}
        sha = next(line[8:] for line in lines if line.startswith("dsn_sha="))
        return argv, names, sha

    async def test_no_argv_element_holds_the_dsn_or_its_password(self):
        argv, _names, _sha = await self._run()
        self.assertTrue(argv, "the stand-in printed no argv")
        echoed = [line[4:] for line in backfill_routes._backfill_state["output_lines"] if line.startswith("arg=")]
        self.assertEqual(argv, echoed, "the hex decoding is right (nothing secret here, so nothing was replaced)")
        decoded = urllib.parse.unquote(self.password)
        self.assertNotEqual(decoded, self.password)
        for a in argv:
            for secret in (self.dsn, self.password, decoded):
                self.assertNotIn(secret, a)
        self.assertFalse([a for a in argv if a.startswith("--dsn")])

    async def test_the_child_runs_in_isolated_mode(self):
        argv, _names, _sha = await self._run()
        self.assertEqual(argv[1:4], ["-I", "-m", "mempalace.backfill_age"])

    async def test_the_child_gets_the_dsn_in_its_environment(self):
        _argv, _names, sha = await self._run()
        self.assertEqual(sha, hashlib.sha256(self.dsn.encode()).hexdigest())

    async def test_an_unrelated_secret_and_import_controls_do_not_reach_the_child(self):
        os.environ["FAKE_SERVICE_TOKEN"] = "FAKE-" + secrets.token_hex(8)
        os.environ["PYTHONPATH"] = self.tmp.name
        os.environ["PYTHONSTARTUP"] = os.path.join(self.tmp.name, "x.py")
        before = dict(os.environ)

        _argv, names, _sha = await self._run()

        self.assertIn("MEMPALACE_POSTGRES_DSN", names)
        self.assertIn("PATH", names, "the allowlist still passes what a child needs")
        for name in ("FAKE_SERVICE_TOKEN", "PYTHONPATH", "PYTHONSTARTUP"):
            self.assertNotIn(name, names)
        self.assertEqual(dict(os.environ), before, "the daemon's own environment is unchanged")
        self.assertNotIn("MEMPALACE_POSTGRES_DSN", os.environ)

    async def test_libpq_security_settings_reach_the_child_but_no_password_setting_does(self):
        """Review: the allowlist dropped PGSSLMODE and friends, a TLS downgrade for a deployment that
        enforces TLS through them. Every approved setting passes with its value unchanged; password
        settings and unrelated credentials do not."""
        approved = (
            "PGSSLMODE",
            "PGREQUIRESSL",
            "PGSSLROOTCERT",
            "PGSSLCERT",
            "PGSSLKEY",
            "PGSSLCRL",
            "PGSSLCRLDIR",
            "PGSSLMINPROTOCOLVERSION",
            "PGSSLMAXPROTOCOLVERSION",
            "PGSSLNEGOTIATION",
            "PGSSLSNI",
            "PGGSSENCMODE",
            "PGREQUIREAUTH",
            "PGCHANNELBINDING",
        )
        wanted = {name: f"fake-{name.lower()}-{secrets.token_hex(4)}" for name in approved}
        refused = {
            "PGPASSWORD": "FAKE-" + secrets.token_hex(8),
            "PGPASSFILE": os.path.join(self.tmp.name, "pgpass"),
            "PGSSLPASSWORD": "FAKE-" + secrets.token_hex(8),
            "FAKE_SERVICE_TOKEN": "FAKE-" + secrets.token_hex(8),
        }
        os.environ.update(wanted)
        os.environ.update(refused)

        _argv, names, _sha = await self._run()

        values = dict(
            line[len("pgvalue=") :].split("=", 1)
            for line in backfill_routes._backfill_state["output_lines"]
            if line.startswith("pgvalue=")
        )
        self.assertEqual(values, wanted)
        for name in refused:
            self.assertNotIn(name, names)
        self.assertNotIn("PGSSLMODE", main._mine_child_env({}), "the mine children's allowlist is unchanged")

    async def test_the_probe_gets_the_childs_environment_without_the_dsn(self):
        os.environ["MEMPALACE_POSTGRES_DSN"] = self.dsn  # the daemon's own copy must not reach the probe either
        probe = AsyncMock(return_value=True)
        with patch.object(backfill_routes, "_backfill_takes_env_dsn", new=probe):
            await self._run()
        (env,), _kw = probe.call_args
        self.assertNotIn("MEMPALACE_POSTGRES_DSN", env)
        self.assertNotIn(self.dsn, "".join(env.values()))
        self.assertIn("PATH", env)

    async def test_an_old_mempalace_gets_a_refusal_not_the_argv_form(self):
        request = MagicMock()
        request.app.state.active_mines = set()
        raised = None
        with (
            patch.object(backfill_routes, "_backfill_takes_env_dsn", new=AsyncMock(return_value=False)),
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
        self._assert_secret_absent(str(raised.detail))


class TestALibpqServiceIsRefused(_RouteCase):
    """Review round 4: a libpq service can carry TLS settings (and a password). It is not passed on, and
    dropping it would downgrade TLS, so the route refuses it before starting any process."""

    async def _assert_refused(self):
        spawned = []

        async def spawn(*args, **kw):
            spawned.append(args)
            raise RuntimeError("must not start any process")

        request = MagicMock()
        request.app.state.active_mines = self.active
        with (
            patch("asyncio.create_subprocess_exec", side_effect=spawn),
            self.assertLogs("palace-daemon", level="WARNING") as logs,
        ):
            with self.assertRaises(backfill_routes.HTTPException) as raised:
                await backfill_routes.backfill_age(request, BackfillAgeBody(), None)
            for _ in range(5):
                await asyncio.sleep(0)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(
            raised.exception.detail,
            "libpq service configuration is not supported for /backfill-age; put TLS options in the DSN",
        )
        self.assertEqual(spawned, [], "no probe and no backfill")
        self.assertFalse(backfill_routes._backfill_state["in_progress"])
        for shown in (str(raised.exception.detail), "\n".join(logs.output)):
            self._assert_secret_absent(shown)
        return "\n".join(logs.output)

    async def test_a_service_in_the_daemons_environment_is_refused(self):
        for name, value in (("PGSERVICE", "fake-service"), ("PGSERVICEFILE", os.path.join(self.tmp.name, "svc"))):
            with self.subTest(name), patch.dict(os.environ, {name: value}):
                self.assertIn("service is configured in the environment", await self._assert_refused())

    async def test_a_service_in_the_dsn_is_refused(self):
        p = self.password
        for dsn in (
            f"host=h user=u password={p} service=fake",
            f"host=h password='{p}'service=fake",
            f"service = fake password={p}",
            f"host=h password={p} servicefile=/f",
            f"postgresql://u:{p}@h/db?service=fake",
            f"postgresql://u:{p}@h/db?sslmode=disable&%73ervice=fake",
            f"postgres://u:{p}@h/db?servicefile=/f",
            f"host=h password='{p}",  # libpq cannot parse it: refused, fail closed
        ):
            with self.subTest(dsn=dsn.replace(p, "<password>")):
                main._mp.MempalaceConfig.return_value.postgres_dsn = dsn
                self.dsn = dsn
                self.assertIn("service is configured in the DSN", await self._assert_refused())

    def test_service_detection_follows_libpq(self):
        """libpq is the oracle where it can parse the DSN; where it cannot, the route refuses."""
        try:
            from psycopg.conninfo import conninfo_to_dict
        except ImportError:
            self.skipTest("psycopg not installed")
        p = "FAKE-" + secrets.token_hex(4)
        dsns = [
            f"host=h password={p}",
            f"host=h service=s password={p}",
            f"host=h password='{p}'service=s",
            f"host=h password={p}\\ service=s",
            f"host=h password='{p} service=s'",
            f"host=h\tservice=s",
            f"host=h\u00a0service=s",
            f"postgresql://u:{p}@h/db",
            f"postgresql://u:{p}@h/db?service=s",
            f"postgresql://u:{p}@h/db?%73ervice=s",
            f"postgresql://u:{p}?service=s@h/db",
            f"postgresql://u@h/db?application_name=service",
        ]
        for dsn in dsns:
            with self.subTest(case=dsns.index(dsn)):
                oracle = "service" in conninfo_to_dict(dsn)
                self.assertEqual(backfill_routes._dsn_may_name_a_service(dsn), oracle)
        for dsn in (f"host=h password='{p}", "host", f"host=h servicefile=/f", "postgresql://h/db?servicefile=/f"):
            with self.subTest(dsn=dsn.replace(p, "<password>")):
                self.assertTrue(backfill_routes._dsn_may_name_a_service(dsn))


class TestChildOutputIsRedacted(_RouteCase):
    """The child's output reaches /backfill-age/status. A driver error in it can quote the DSN."""

    DSN_PASSWORD_SUFFIX = "%41z"  # percent-decodes to "Az"

    async def test_stdout_stderr_and_a_failed_exit_are_redacted_in_state_status_and_logs(self):
        decoded = self.password.replace("%41", "A")
        self._write_script(
            "#!/bin/sh\n"
            'echo "connecting to $MEMPALACE_POSTGRES_DSN"\n'
            f"echo {shlex.quote('invalid connection string near ' + self.password)} >&2\n"
            f"echo {shlex.quote('auth failed for ' + decoded)} >&2\n"
            "exit 3\n"
        )
        await self._start()
        await _wait_done()

        state = backfill_routes._backfill_state
        self.assertEqual(state["returncode"], 3)
        lines = "\n".join(state["output_lines"])
        self.assertIn("connecting to [REDACTED]", lines)
        self.assertIn("near [REDACTED]", lines)
        self.assertIn("auth failed for [REDACTED]", lines)
        self._assert_secret_absent(lines)
        self.assertNotIn(decoded, lines)

        driver = _broken_driver(f"invalid connection string near {self.password}")
        with self.assertLogs("palace-daemon", level="WARNING") as logs, patch.dict(sys.modules, {"psycopg2": driver}):
            status = await backfill_routes.backfill_age_status(None, None)
        self.assertEqual(status["returncode"], 3)
        self._assert_secret_absent(repr(status))
        self.assertIn("[REDACTED]", "\n".join(status["recent_output"]))
        self._assert_secret_absent("\n".join(logs.output))
        self.assertIn("[REDACTED]", "\n".join(logs.output))

    async def test_a_spawn_failure_that_quotes_the_dsn_is_redacted(self):
        with patch("asyncio.create_subprocess_exec", side_effect=OSError(f"exec failed with {self.dsn}")):
            await self._start()
            await _wait_done()
        error = backfill_routes._backfill_state["error"]
        self.assertIn("OSError", error)
        self.assertIn("[REDACTED]", error)
        self._assert_secret_absent(error)


class TestPasswordSpellingsFollowLibpq(_RouteCase):
    """Relayed output is cleaned by exact replacement only (best-effort defense in depth). The password
    is found by libpq's own rules, and libpq itself is the oracle where it can parse the DSN."""

    def _assert_no_piece(self, password, text):
        pieces = {password[i : i + 4] for i in range(len(password) - 3)}
        leaked = [p for p in pieces if p in text]
        self.assertFalse(leaked, f"{len(leaked)} four-character pieces of the password are in the output")

    async def test_a_query_string_password_is_replaced_in_the_status_warning(self):
        password = "FAKE-" + secrets.token_hex(8) + "%zz" + secrets.token_hex(3)
        main._mp.MempalaceConfig.return_value.postgres_dsn = f"postgresql://u@h/db?password={password}&sslmode=x"
        driver = _broken_driver(f'invalid percent-encoded token: "{password}"')
        with self.assertLogs("palace-daemon", level="WARNING") as logs, patch.dict(sys.modules, {"psycopg2": driver}):
            await backfill_routes.backfill_age_status(None, None)
        text = "\n".join(logs.output)
        self.assertIn("[REDACTED]", text)
        self._assert_no_piece(password, text)

    async def test_a_config_lookup_that_quotes_a_password_logs_only_its_class(self):
        main._mp.MempalaceConfig.side_effect = RuntimeError(f"cannot read the config: password {self.password}")
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            await backfill_routes.backfill_age_status(None, None)
        text = "\n".join(logs.output)
        self.assertIn("enrichment failed: RuntimeError", text)
        self._assert_secret_absent(text)

    def test_query_passwords_are_found_every_time_they_appear(self):
        first, second = secrets.token_hex(6), secrets.token_hex(6)
        found = backfill_routes._dsn_secrets(f"postgresql://u@h/db?password=FAKE-{first}&x=1&password=FAKE%2D{second}")
        self.assertIn(f"FAKE-{first}", found)
        self.assertIn(f"FAKE%2D{second}", found)
        self.assertIn(f"FAKE-{second}", found)

    def test_a_percent_encoded_query_key_is_recognised(self):
        secret = "FAKE-" + secrets.token_hex(6)
        self.assertIn(secret, backfill_routes._dsn_secrets(f"postgresql://u@h/db?%70assword={secret}"))

    def test_the_userinfo_ends_at_the_first_at_and_never_crosses_a_slash(self):
        secret = "FAKE-" + secrets.token_hex(4)
        self.assertIn(secret, backfill_routes._dsn_secrets(f"postgresql://u:{secret}@h/db?application_name=x@y"))
        self.assertIn(secret, backfill_routes._dsn_secrets(f"postgresql://u:{secret}@other@h/db"))

    def test_a_key_value_password_with_an_escaped_space_is_found_whole(self):
        a, b = "FAKE-" + secrets.token_hex(4), secrets.token_hex(4)
        self.assertIn(f"{a} {b}", backfill_routes._dsn_secrets(f"host=h password={a}\\ {b} dbname=d"))

    def test_libpq_agrees_wherever_it_can_parse_the_dsn(self):
        try:
            from psycopg.conninfo import conninfo_to_dict
        except ImportError:
            self.skipTest("psycopg not installed")
        a, b = "FAKE-" + secrets.token_hex(4), secrets.token_hex(4)
        dsns = [
            f"postgresql://u:{a}@h/db",
            f"postgresql://u:{a}%2F{b}@h/db",
            f"postgresql://u:{a}@h/db?application_name=x@y",
            f"postgresql://u:{a}@{b}@h/db",
            f"postgresql://u@h/db?password={a}",
            f"postgresql://u@h/db?%70assword={a}%20{b}",
            f"host=h password={a}\\ {b}",
            f"host=h password='{a} \\' {b}'",
        ]
        for dsn in dsns:
            with self.subTest(case=dsns.index(dsn)):
                password = conninfo_to_dict(dsn).get("password")
                self.assertTrue(password, "the oracle found a password")
                self.assertIn(password, backfill_routes._dsn_secrets(dsn))

    def test_a_fragment_of_the_password_is_not_matched(self):
        """Exact replacement only: no partial matching, so ordinary diagnostics survive intact."""
        text = "could not connect to postgresql server at host h"
        self.assertEqual(backfill_routes._redact(text, backfill_routes._dsn_secrets(self.dsn)), text)
        self.assertEqual(backfill_routes._redact(self.password[2:9], [self.dsn, self.password]), self.password[2:9])


class TestAHangingChildIsRedactedWhileItRuns(_RouteCase):
    SCRIPT = HANGING

    async def test_status_while_running_and_after_the_kill(self):
        driver = _broken_driver("no database here")
        with patch.dict(sys.modules, {"psycopg2": driver}), self.assertLogs("palace-daemon", level="WARNING"):
            await self._start()
            for _ in range(100):
                if backfill_routes._backfill_state.get("output_lines"):
                    break
                await asyncio.sleep(0.05)
            status = await backfill_routes.backfill_age_status(None, None)
            self.assertTrue(status["in_progress"])
            self.assertIn("still connecting to [REDACTED]", status["recent_output"])
            self._assert_secret_absent(repr(status))

            for proc in list(self.active):
                proc.kill()  # what the daemon's shutdown does to a running backfill
            await _wait_done()
            status = await backfill_routes.backfill_age_status(None, None)
        self.assertFalse(status["in_progress"])
        self.assertNotEqual(status["returncode"], 0)
        self._assert_secret_absent(repr(status))


# ---------------------------------------------------------------------------
# The capability probe, against a real interpreter and a real import
# ---------------------------------------------------------------------------


def _make_venv(root: str) -> tuple[str, str]:
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", root], check=True)
    python = os.path.join(root, "bin", "python")
    (site,) = glob.glob(os.path.join(root, "lib", "python*", "site-packages"))
    return python, site


def _write_package(base: str, backfill_age_source: str) -> None:
    pkg = pathlib.Path(base, "mempalace")
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "backfill_age.py").write_text(backfill_age_source)
    shutil.rmtree(pkg / "__pycache__", ignore_errors=True)


GOOD = 'DSN_ENV = "MEMPALACE_POSTGRES_DSN"\nif __name__ == "__main__":\n    print("ran=installed")\n'
SHADOW = 'DSN_ENV = "NOT_THE_INSTALLED_ONE"\nif __name__ == "__main__":\n    print("ran=shadow")\n'


class _VenvCase(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.python, cls.site = _make_venv(os.path.join(cls.tmp.name, "venv"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class TestTheProbeAsksTheInterpreterTheChildRuns(_VenvCase):
    def setUp(self):
        self.password = "FAKE-" + secrets.token_hex(12)
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        patcher = patch.object(backfill_routes.sys, "executable", self.python)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _probe(self, source):
        _write_package(self.site, source)
        return await backfill_routes._backfill_takes_env_dsn(self.env)

    async def test_the_marker_present_is_a_yes(self):
        self.assertTrue(await self._probe(GOOD))

    async def test_the_marker_missing_is_a_no(self):
        self.assertFalse(await self._probe("X = 1\n"))

    async def test_a_different_marker_is_a_no(self):
        self.assertFalse(await self._probe('DSN_ENV = "SOME_OTHER_NAME"\n'))

    async def test_a_marker_lookup_that_raises_is_a_no(self):
        self.assertFalse(await self._probe("def __getattr__(name):\n    raise RuntimeError('lookup broke')\n"))

    async def test_an_import_error_quoting_a_secret_is_a_no_and_logs_no_secret(self):
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            self.assertFalse(await self._probe(f"raise ImportError('cannot load with password {self.password}')\n"))
        self.assertNotIn(self.password, "\n".join(logs.output))

    async def test_output_that_is_not_the_expected_json_is_a_no(self):
        source = GOOD + "import atexit\natexit.register(print, 'not json')\n"
        self.assertFalse(await self._probe(source))

    async def test_output_printed_before_the_json_is_a_no(self):
        """The whole stdout must be exactly one JSON object: a module that prints on import fails."""
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            self.assertFalse(await self._probe("print('noise on import')\n" + GOOD))
        self.assertIn("capability probe failed: JSONDecodeError", "\n".join(logs.output))

    async def test_a_package_in_the_working_directory_shadows_neither_probe_nor_child(self):
        """The daemon runs from its checkout; ``python -m`` without -I puts that directory first."""
        _write_package(self.site, GOOD)
        shadow_dir = os.path.join(self.tmp.name, "cwd")
        _write_package(shadow_dir, SHADOW)
        old_cwd = os.getcwd()
        os.chdir(shadow_dir)
        try:
            self.assertTrue(await backfill_routes._backfill_takes_env_dsn(self.env), "the probe read the shadow package")
            ran = await asyncio.to_thread(
                subprocess.run,
                [self.python, *backfill_routes._CHILD_PY_FLAGS, "-m", "mempalace.backfill_age"],
                capture_output=True,
                text=True,
                env=self.env,
                check=True,
            )
            ran = ran.stdout
        finally:
            os.chdir(old_cwd)
        self.assertEqual(ran.strip(), "ran=installed", "the child ran the shadow package")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class TestTheRouteRefusesWithoutSpawningWhenTheProbeFails(_VenvCase):
    """End to end: a failing probe gives 503, starts no backfill and shows no secret."""

    async def test_each_failing_marker_is_a_503_with_no_spawn(self):
        password = "FAKE-" + secrets.token_hex(12)
        dsn = f"postgresql://u:{password}@h/db"
        mp = MagicMock()
        mp._config.backend = "postgres"
        mp.MempalaceConfig.return_value.postgres_dsn = dsn
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN" and not k.startswith("PG")}
        sources = {
            "missing": "X = 1\n",
            "mismatched": 'DSN_ENV = "OTHER"\n',
            "raising": "def __getattr__(name):\n    raise RuntimeError('x')\n",
            "import-error": f"raise ImportError('password {password}')\n",
        }
        real_spawn = asyncio.create_subprocess_exec
        spawned = []

        async def spawn(*args, **kw):
            if "-c" not in args:  # the probe may run; the backfill must not
                spawned.append(args)
                raise RuntimeError("must not spawn the backfill")
            return await real_spawn(*args, **kw)

        for name, source in sources.items():
            with (
                self.subTest(name),
                patch.dict(os.environ, env, clear=True),
                patch.object(main, "_check_auth", return_value=None),
                patch.object(main, "_mp", mp),
                patch.object(backfill_routes.sys, "executable", self.python),
                patch("asyncio.create_subprocess_exec", side_effect=spawn),
            ):
                _write_package(self.site, source)
                backfill_routes._backfill_state.clear()
                backfill_routes._backfill_state["in_progress"] = False
                request = MagicMock()
                request.app.state.active_mines = set()
                with self.assertLogs("palace-daemon", level="WARNING") as logs:
                    with self.assertRaises(backfill_routes.HTTPException) as raised:
                        await backfill_routes.backfill_age(request, BackfillAgeBody(), None)
                await asyncio.sleep(0.1)
                self.assertEqual(raised.exception.status_code, 503)
                self.assertEqual(spawned, [])
                self.assertFalse(backfill_routes._backfill_state["in_progress"])
                self.assertIn("capability probe", "\n".join(logs.output), "the probe logged its own refusal")
                for text in (str(raised.exception.detail), "\n".join(logs.output)):
                    self.assertNotIn(password, text)
                    self.assertNotIn(dsn, text)


HANGING_PROBE = """#!/bin/sh
exec sleep 30
"""


class _FakeProbe:
    """A probe process that never answers until it is killed. Records kill() and an awaited wait()."""

    pid = -1

    def __init__(self):
        self.returncode = None
        self.killed = False
        self.waited = False
        self._dead = asyncio.Event()

    async def communicate(self, *args, **kw):
        await asyncio.sleep(3600)

    def kill(self):
        self.killed = True
        self.returncode = -9
        self._dead.set()

    async def wait(self):
        await self._dead.wait()
        self.waited = True
        return self.returncode


class TestTheProbeFailsClosed(unittest.IsolatedAsyncioTestCase):
    """(Review round 2) A probe that times out, or cannot be launched, gives 503 and no backfill."""

    async def asyncSetUp(self):
        self.password = "FAKE-" + secrets.token_hex(12)
        self.dsn = f"postgresql://u:{self.password}@h/db"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hanging = os.path.join(self.tmp.name, "hanging.sh")
        pathlib.Path(self.hanging).write_text(HANGING_PROBE)
        os.chmod(self.hanging, stat.S_IRWXU)
        mp = MagicMock()
        mp._config.backend = "postgres"
        mp.MempalaceConfig.return_value.postgres_dsn = self.dsn
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN" and not k.startswith("PG")}
        for patcher in (
            patch.dict(os.environ, env, clear=True),
            patch.object(main, "_check_auth", return_value=None),
            patch.object(main, "_mp", mp),
            patch.object(backfill_routes.sys, "executable", self.hanging),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        backfill_routes._backfill_state.clear()
        backfill_routes._backfill_state["in_progress"] = False
        self.backfills, self.probes = [], []

    async def _refused(self, probe_spawn):
        async def spawn(*args, **kw):
            if "-c" not in args:
                self.backfills.append(args)
                raise RuntimeError("must not spawn the backfill")
            return await probe_spawn(*args, **kw)

        request = MagicMock()
        request.app.state.active_mines = set()
        with (
            patch("asyncio.create_subprocess_exec", side_effect=spawn),
            self.assertLogs("palace-daemon", level="WARNING") as logs,
        ):
            with self.assertRaises(backfill_routes.HTTPException) as raised:
                await backfill_routes.backfill_age(request, BackfillAgeBody(), None)
            # A backfill scheduled as a task before the refusal would start here, still under the patch.
            for _ in range(5):
                await asyncio.sleep(0)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(self.backfills, [])
        self.assertFalse(backfill_routes._backfill_state["in_progress"])
        text = "\n".join(logs.output)
        for shown in (str(raised.exception.detail), text):
            self.assertNotIn(self.password, shown)
            self.assertNotIn(self.dsn, shown)
        return text

    async def test_a_hanging_probe_is_killed_awaited_and_refused_within_the_bound(self):
        fake = _FakeProbe()

        async def probe(*args, **kw):
            return fake

        started = time.monotonic()
        with patch.object(backfill_routes, "_PROBE_TIMEOUT_S", 0.3):
            text = await asyncio.wait_for(self._refused(probe), 3.0)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertIn("capability probe timed out", text)
        self.assertTrue(fake.killed, "the probe was not killed")
        self.assertTrue(fake.waited, "the probe was not awaited")

    async def test_a_probe_that_hangs_times_out_is_reaped_and_refused(self):
        real_spawn = asyncio.create_subprocess_exec

        async def probe(*args, **kw):
            proc = await real_spawn(*args, **kw)
            self.probes.append(proc)
            return proc

        started = time.monotonic()
        with patch.object(backfill_routes, "_PROBE_TIMEOUT_S", 0.3):
            text = await asyncio.wait_for(self._refused(probe), 3.0)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertIn("capability probe timed out", text)
        self.assertEqual(len(self.probes), 1)
        self.assertIsNotNone(self.probes[0].returncode, "the timed-out probe was not reaped")
        with self.assertRaises(ProcessLookupError):
            os.kill(self.probes[0].pid, 0)

    async def test_a_probe_that_cannot_be_launched_is_refused(self):
        for error in (OSError, RuntimeError):
            with self.subTest(error.__name__):

                async def probe(*args, error=error, **kw):
                    raise error(f"cannot launch the probe for {self.dsn}")

                text = await self._refused(probe)
                self.assertIn(f"capability probe failed: {error.__name__}", text)

    async def test_cancelling_the_request_mid_probe_kills_and_awaits_the_probe(self):
        fake = _FakeProbe()
        started = asyncio.Event()

        async def spawn(*args, **kw):
            if "-c" not in args:
                self.backfills.append(args)
                raise RuntimeError("must not spawn the backfill")
            started.set()
            return fake

        request = MagicMock()
        request.app.state.active_mines = set()
        with patch("asyncio.create_subprocess_exec", side_effect=spawn):
            task = asyncio.create_task(backfill_routes.backfill_age(request, BackfillAgeBody(), None))
            await asyncio.wait_for(started.wait(), 3.0)
            await asyncio.sleep(0.05)  # into communicate()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3.0)
        self.assertTrue(fake.killed, "the probe was not killed")
        self.assertTrue(fake.waited, "the probe was not awaited")
        self.assertEqual(self.backfills, [])
        self.assertFalse(backfill_routes._backfill_state["in_progress"])
        self.assertFalse(backfill_routes._backfill_lock.locked())


if __name__ == "__main__":
    unittest.main()
