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
import contextlib
import glob
import hashlib
import logging
import os
import pathlib
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

import backfill_routes
import db_errors
import main
from search_models import BackfillAgeBody

# The stand-in writes its argv and its exec-time environment (``/proc/$$/environ``, untouched by the shell) to
# side files, NUL-separated. Nothing the tests read goes through the route's relay, which keeps the last 100
# of every 200 lines, so a large inherited environment cannot push it out.
STANDIN = """#!/bin/sh
d=$(dirname "$0")
printf '%s\\0' "$0" "$@" > "$d/child.argv"
cat /proc/$$/environ > "$d/child.env"
echo "stand-in done"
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


_HAS_PROCFS = sys.platform.startswith("linux") and os.path.isdir("/proc/self")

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
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN"}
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
        raw = pathlib.Path(self.tmp.name, "child.argv").read_bytes()
        argv = raw.decode().split("\0")[:-1]
        env = self._child_env()
        sha = hashlib.sha256(env.get("MEMPALACE_POSTGRES_DSN", "").encode()).hexdigest()
        return argv, set(env), sha

    async def test_no_argv_element_holds_the_dsn_or_its_password(self):
        argv, _names, _sha = await self._run()
        self.assertEqual(argv[0], self.standin, "the side file holds the stand-in's own argv")
        self.assertEqual(argv[1:], ["-I", "-m", "mempalace.backfill_age"], "and every element of it")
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

    async def test_a_large_environment_does_not_hide_the_childs_argv(self):
        """CodeRabbit on #402: with hundreds of inherited variables, a stand-in that relays its argv ahead of
        one line per variable loses it to the route's 200/100-line trim."""
        os.environ.update({f"FAKE_FILLER_{i}": "x" for i in range(400)})
        argv, names, _sha = await self._run()
        self.assertEqual(argv[1:], ["-I", "-m", "mempalace.backfill_age"])
        self.assertIn("FAKE_FILLER_399", names)

    def _child_env(self):
        raw = pathlib.Path(self.tmp.name, "child.env").read_bytes()
        return dict(item.split("=", 1) for item in raw.decode().split("\0") if item)

    async def test_the_childs_environment_is_the_daemons_plus_the_dsn(self):
        """Review round 5: the child inherits the daemon's whole environment, as before this change, plus the
        DSN. Nothing is dropped, so no deployment setting is lost; the daemon's own environment is unchanged."""
        os.environ["FAKE_SERVICE_TOKEN"] = "FAKE-" + secrets.token_hex(8)
        before = dict(os.environ)

        await self._run()

        self.assertEqual(self._child_env(), {**before, "MEMPALACE_POSTGRES_DSN": self.dsn})
        self.assertEqual(dict(os.environ), before, "the daemon's own environment is unchanged")
        self.assertNotIn("MEMPALACE_POSTGRES_DSN", os.environ)

    async def test_tls_and_service_settings_reach_the_child(self):
        """Rounds 3 to 5 found TLS settings an allowlist dropped: libpq's PG* settings, a service, and
        OpenSSL's trust locations for sslrootcert=system. Each arrives with its value."""
        seeded = {
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "system",
            "SSL_CERT_FILE": os.path.join(self.tmp.name, "ca.pem"),
            "SSL_CERT_DIR": os.path.join(self.tmp.name, "certs"),
            "PGSERVICE": "fake-service",
            "PGSERVICEFILE": os.path.join(self.tmp.name, "pg_service.conf"),
        }
        os.environ.update(seeded)

        await self._run()

        child = self._child_env()
        for name, value in seeded.items():
            self.assertEqual(child.get(name), value, name)

    async def test_the_probe_gets_the_daemons_environment_without_the_dsn(self):
        os.environ["MEMPALACE_POSTGRES_DSN"] = self.dsn  # the daemon's own copy must not reach the probe either
        os.environ["SSL_CERT_FILE"] = os.path.join(self.tmp.name, "ca.pem")
        before = dict(os.environ)
        probe = AsyncMock(return_value=True)
        with patch.object(backfill_routes, "_backfill_takes_env_dsn", new=probe):
            await self._run()
        (env,), _kw = probe.call_args
        self.assertEqual(env, {k: v for k, v in before.items() if k != "MEMPALACE_POSTGRES_DSN"})
        self.assertNotIn(self.dsn, "".join(env.values()))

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

    def _assert_no_piece(self, random_parts, text):
        """Pieces come from the password's random parts only. A piece that spans its fixed 'FAKE-' or '%zz' can
        match the log's own words: '-dae' is in 'palace-daemon', so a password whose hex began 'dae' failed 1 run
        in 4096 (Flow 0a5a27f5; CI job 159350518146 on #440). That is sound only while the output has no run of
        four hex characters of its own, so that is asserted too: an id or a hash added to the line fails every run
        by name, not one run in thousands (xreview r1 on #443)."""
        pieces = {part[i : i + 4] for part in random_parts for i in range(len(part) - 3)}
        leaked = [p for p in pieces if p in text]
        self.assertFalse(leaked, f"{len(leaked)} four-character pieces of the password are in the output")
        own_hex = re.findall(r"[0-9a-f]{4,}", text)
        self.assertFalse(own_hex, "the output carries hex of its own: a piece check against it can flake")

    async def test_a_query_string_password_is_replaced_in_the_status_warning(self):
        await self._check_a_query_string_password(secrets.token_hex(8), secrets.token_hex(3))

    async def test_a_password_whose_random_part_begins_like_the_logger_name_is_judged_by_that_part(self):
        """Flow 0a5a27f5: the seeded shape that used to fail, '-dae' across the fixed prefix."""
        await self._check_a_query_string_password("dae" + "0" * 13, "123456")

    def test_the_piece_check_still_sees_a_password_that_leaked(self):
        """the positive control: judged by its random parts, a password left in the output still fails."""
        first, second = "dae" + "0" * 13, "123456"
        text = f'WARNING:palace-daemon:backfill-age/status counts refresh failed: "FAKE-{first}%zz{second}"'
        with self.assertRaises(AssertionError):
            self._assert_no_piece([first, second], text)
        with self.assertRaises(AssertionError):
            self._assert_no_piece([first, second], text.replace(second, "[REDACTED]"))
        with self.assertRaises(AssertionError):  # four characters of one part are enough
            self._assert_no_piece([first, second], f'refresh failed: "{first[5:9]}"')
        with self.assertRaises(AssertionError):  # nothing leaked, but hex of its own makes the check unsound
            self._assert_no_piece([first, second], 'refresh failed (request 9f3e1b): "[REDACTED]"')

    async def _check_a_query_string_password(self, first, second):
        password = "FAKE-" + first + "%zz" + second
        main._mp.MempalaceConfig.return_value.postgres_dsn = f"postgresql://u@h/db?password={password}&sslmode=x"
        driver = _broken_driver(f'invalid percent-encoded token: "{password}"')
        with self.assertLogs("palace-daemon", level="WARNING") as logs, patch.dict(sys.modules, {"psycopg2": driver}):
            await backfill_routes.backfill_age_status(None, None)
        text = "\n".join(logs.output)
        self.assertIn("[REDACTED]", text)
        self._assert_no_piece([first, second], text)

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
            f"host='h'password='{a}'",
            f"postgresql://u:x?y@h/db?password={a}",
        ]
        for dsn in dsns:
            with self.subTest(case=dsns.index(dsn)):
                password = conninfo_to_dict(dsn).get("password")
                self.assertTrue(password, "the oracle found a password")
                self.assertIn(password, backfill_routes._dsn_secrets(dsn))

    def test_a_password_after_a_quoted_value_and_a_query_after_a_question_mark_in_the_userinfo(self):
        """Review round 5: a key/value keyword may follow a quoted value directly, and a URI query starts after
        the userinfo, which may itself hold a '?'."""
        p = "FAKE-" + secrets.token_hex(6)
        for dsn in (f"host='h'password='{p}'", f"postgresql://u:abc?x@h/db?password={p}"):
            with self.subTest(dsn=dsn.replace(p, "<password>")):
                self.assertIn(p, backfill_routes._dsn_secrets(dsn))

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

    async def test_a_probe_that_prints_too_much_is_refused_at_the_cap_not_the_timeout(self):
        # 64 MiB, then it hangs: bounded, so a missing cap costs this test 64 MiB and a timeout, not memory
        # without end.
        source = (
            "import sys, time\n"
            "for _ in range(1024):\n    sys.stdout.write('x' * 65536)\n"
            "sys.stdout.flush()\ntime.sleep(60)\n"
        )
        started = time.monotonic()
        with patch.object(backfill_routes, "_PROBE_TIMEOUT_S", 5.0), self.assertLogs("palace-daemon", level="WARNING") as logs:
            self.assertFalse(await self._probe(source))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertIn("capability probe printed too much", "\n".join(logs.output))

    async def test_output_just_under_the_cap_is_read_whole(self):
        pad = backfill_routes._PROBE_MAX_STDOUT - 200
        source = GOOD + f"import atexit\natexit.register(lambda: print(' ' * {pad}))\n"
        self.assertTrue(await self._probe(source), "whitespace after the JSON, under the cap, is still a yes")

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
class TestPythonVariablesDoNotSteerTheChild(_VenvCase):
    """Review round 5: the child inherits the daemon's environment, so -I is what keeps PYTHON* variables
    from steering its imports. End to end, through the route, with a real interpreter."""

    async def _route(self, **extra_env):
        dsn = "postgresql://u:FAKE-" + secrets.token_hex(8) + "@h/db"
        mp = MagicMock()
        mp._config.backend = "postgres"
        mp.MempalaceConfig.return_value.postgres_dsn = dsn
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN"}
        env.update(PALACE_MINE_LOW_PRIORITY="0", **extra_env)
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(main, "_check_auth", return_value=None),
            patch.object(main, "_mp", mp),
            patch.object(backfill_routes.sys, "executable", self.python),
        ):
            backfill_routes._backfill_state.clear()
            backfill_routes._backfill_state["in_progress"] = False
            request = MagicMock()
            request.app.state.active_mines = set()
            try:
                out = await backfill_routes.backfill_age(request, BackfillAgeBody(), None)
                self.assertEqual(out["status"], "started")
                await _wait_done()
                return list(backfill_routes._backfill_state.get("output_lines", []))
            finally:
                backfill_routes._backfill_state.clear()
                backfill_routes._backfill_state["in_progress"] = False

    async def test_a_pythonpath_shadow_has_no_effect(self):
        _write_package(self.site, GOOD)
        shadow = os.path.join(self.tmp.name, "pythonpath")
        _write_package(shadow, SHADOW)
        lines = await self._route(PYTHONPATH=shadow)  # a shadowed probe would refuse with a 503
        self.assertIn("ran=installed", lines)
        self.assertNotIn("ran=shadow", lines)

    async def test_a_sitecustomize_on_pythonpath_never_runs(self):
        """Python imports sitecustomize from sys.path at startup, PYTHONPATH included, under -m too. -I drops
        PYTHONPATH, so it never runs in the probe or the child. (PYTHONSTARTUP, interactive only, proves
        nothing under -m.)"""
        _write_package(self.site, GOOD)
        hook_dir = os.path.join(self.tmp.name, "hooks")
        os.makedirs(hook_dir, exist_ok=True)
        marker = os.path.join(self.tmp.name, "sitecustomize-ran")
        pathlib.Path(hook_dir, "sitecustomize.py").write_text(f"open({marker!r}, 'a').write('x')\n")
        lines = await self._route(PYTHONPATH=hook_dir)
        self.assertIn("ran=installed", lines)
        self.assertFalse(os.path.exists(marker), "sitecustomize from PYTHONPATH ran")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class TestTheRouteRefusesWithoutSpawningWhenTheProbeFails(_VenvCase):
    """End to end: a failing probe gives 503, starts no backfill and shows no secret."""

    async def test_each_failing_marker_is_a_503_with_no_spawn(self):
        password = "FAKE-" + secrets.token_hex(12)
        dsn = f"postgresql://u:{password}@h/db"
        mp = MagicMock()
        mp._config.backend = "postgres"
        mp.MempalaceConfig.return_value.postgres_dsn = dsn
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN"}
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
                active = set()
                request.app.state.active_mines = active
                try:
                    with self.assertLogs("palace-daemon", level="WARNING") as logs:
                        with self.assertRaises(backfill_routes.HTTPException) as raised:
                            await backfill_routes.backfill_age(request, BackfillAgeBody(), None)
                finally:
                    # A route that spawned anyway must not leave its child running past these patches, even
                    # when the assertion above fails: an older head that did so hung the whole run once the
                    # patches came off.
                    await asyncio.sleep(0.1)
                    for proc in list(active):
                        if proc.returncode is None:
                            proc.kill()
                    await _wait_done()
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


class _HangingStdout:
    """Nothing to read until the fake probe is killed; then EOF, as a real pipe gives once its writer dies."""

    def __init__(self, dead: asyncio.Event):
        self._dead = dead

    async def read(self, n=-1):
        await self._dead.wait()
        return b""


class _FakeProbe:
    """A probe process that never answers until it is killed. Records kill() and an awaited wait(). With
    ``hold_reap``, wait() also blocks until ``release`` is set, to cancel the request during the reap."""

    pid = -1

    def __init__(self, hold_reap=False):
        self.returncode = None
        self.killed = False
        self.waited = False
        self._dead = asyncio.Event()
        self.stdout = _HangingStdout(self._dead)
        self.release = asyncio.Event()
        if not hold_reap:
            self.release.set()

    def kill(self):
        self.killed = True
        self.returncode = -9
        self._dead.set()

    async def wait(self):
        await self._dead.wait()
        await self.release.wait()
        self.waited = True
        return self.returncode


PID_RECORDING_PROBE = """#!/bin/sh
echo $$ >> "$(dirname "$0")/probe.pids"
exec sleep 30
"""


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
        env = {k: v for k, v in os.environ.items() if k != "MEMPALACE_POSTGRES_DSN"}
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
            await asyncio.sleep(0.05)  # into reading its stdout
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3.0)
        self.assertTrue(fake.killed, "the probe was not killed")
        self.assertTrue(fake.waited, "the probe was not awaited")
        self.assertEqual(self.backfills, [])
        self.assertFalse(backfill_routes._backfill_state["in_progress"])
        self.assertFalse(backfill_routes._backfill_lock.locked())

    async def test_a_second_cancel_during_the_reap_still_awaits_the_probe(self):
        fake = _FakeProbe(hold_reap=True)
        started = asyncio.Event()

        async def spawn(*args, **kw):
            started.set()
            return fake

        request = MagicMock()
        request.app.state.active_mines = set()
        with patch("asyncio.create_subprocess_exec", side_effect=spawn):
            task = asyncio.create_task(backfill_routes.backfill_age(request, BackfillAgeBody(), None))
            try:
                await asyncio.wait_for(started.wait(), 3.0)
                await asyncio.sleep(0.05)
                task.cancel()
                await asyncio.sleep(0.05)  # killed; now awaiting its exit
                self.assertTrue(fake.killed)
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(task.done(), "a second cancel abandoned the reap")
            finally:
                # A failed assertion above must not leave the deliberately blocked reap behind.
                fake.release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3.0)
        self.assertTrue(fake.waited, "the probe was not awaited")
        self.assertFalse(backfill_routes._backfill_lock.locked())

    @unittest.skipUnless(_HAS_PROCFS, "reads this process's children from /proc")
    async def test_cancelling_at_any_point_of_the_probe_launch_leaves_no_process(self):
        """A smoke test, not a proof of every launch race: a real probe, cancelled after a sample of
        event-loop turns and short delays, across process creation, the transport's setup and the read.
        Afterwards this process has no new child, running or zombie, and the lock and state are clean."""
        probe = os.path.join(self.tmp.name, "recording.sh")
        pathlib.Path(probe).write_text(PID_RECORDING_PROBE)
        os.chmod(probe, stat.S_IRWXU)
        pids_file = pathlib.Path(self.tmp.name, "probe.pids")
        request = MagicMock()
        request.app.state.active_mines = set()
        before = _children()
        with patch.object(backfill_routes.sys, "executable", probe):
            for turns, delay in [(t, 0) for t in range(0, 41, 4)] + [(0, d) for d in (0.005, 0.01, 0.02, 0.05, 0.1, 0.2)]:
                task = asyncio.create_task(backfill_routes.backfill_age(request, BackfillAgeBody(), None))
                for _ in range(turns):
                    await asyncio.sleep(0)
                if delay:
                    await asyncio.sleep(delay)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5.0)
        await asyncio.sleep(0.2)
        self.assertTrue(pids_file.exists(), "no probe ever got as far as running, so the sweep checked little")
        self.assertEqual(_children() - before, set(), "a probe is left behind (running or a zombie)")
        for pid in (int(x) for x in pids_file.read_text().split()):
            with self.assertRaises(ProcessLookupError, msg=f"probe {pid} is still there"):
                os.kill(pid, 0)
        self.assertFalse(backfill_routes._backfill_lock.locked())
        self.assertFalse(backfill_routes._backfill_state["in_progress"])


class TestTheProbeReapIsDrainedAndBounded(_VenvCase):
    """(Review round 1 of the follow-ups) asyncio's ``wait()`` also waits for the stdout pipe. A pipe paused
    with a full buffer when the reader gives up never reaches EOF, and a grandchild can hold it open: the
    reap must still end, within its bound, with no child left behind."""

    def setUp(self):
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}

    async def _route_bounded(self, bound, before_cleanup=None):
        """Run the probe; return (result, seconds, the probe processes). If it is still pending after ``bound`` seconds, fail, after
        closing every probe's pipes so the stuck reap can end and the run goes on."""
        procs = []
        real_spawn = asyncio.create_subprocess_exec

        async def spawn(*args, **kw):
            proc = await real_spawn(*args, **kw)
            procs.append(proc)
            return proc

        started = time.monotonic()
        with patch.object(backfill_routes.sys, "executable", self.python), patch("asyncio.create_subprocess_exec", side_effect=spawn):
            task = asyncio.ensure_future(backfill_routes._backfill_takes_env_dsn(self.env))
            done, _ = await asyncio.wait({task}, timeout=bound)
            if not done:
                # Free the stuck reap so the run goes on: whatever holds the pipe open first, then drain it
                # (which resumes a paused pipe), then close it.
                if before_cleanup is not None:
                    before_cleanup()
                for proc in procs:
                    if proc.returncode is None:
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(_drain(proc.stdout), 3)
                    proc._transport.close()
                await asyncio.wait({task}, timeout=5)
                self.fail(f"the probe was still being reaped after {bound} s")
        return task.result(), time.monotonic() - started, procs

    @unittest.skipUnless(_HAS_PROCFS, "reads this process's children from /proc")
    async def test_a_probe_whose_stdout_is_paused_at_the_cap_is_still_reaped(self):
        # 64 MiB, then it hangs. The reader below gives up past the cap only after the transport has had time
        # to fill its buffer and pause reading, which a fast reader otherwise races past.
        _write_package(self.site, "import sys, time\nfor _ in range(1024):\n    sys.stdout.write('x' * 65536)\nsys.stdout.flush()\ntime.sleep(60)\n")
        real_read = backfill_routes._read_probe

        async def slow_reader(proc):
            size = 0
            while size <= backfill_routes._PROBE_MAX_STDOUT:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    return await real_read(proc)
                size += len(chunk)
            await asyncio.sleep(0.5)  # the transport reads on, past its high-water mark, and pauses
            raise backfill_routes._ProbeOutputTooLarge()

        before = _children()
        with patch.object(backfill_routes, "_read_probe", slow_reader), self.assertLogs("palace-daemon", level="WARNING") as logs:
            result, took, procs = await self._route_bounded(8.0)
        self.assertFalse(result)
        self.assertLess(took, 5.0, "reaped by draining, not by the reap bound")
        self.assertIn("capability probe printed too much", "\n".join(logs.output))
        self.assertNotIn("not reaped", "\n".join(logs.output))
        self.assertIsNotNone(procs[0].returncode)
        await asyncio.sleep(0.2)
        self.assertEqual(_children() - before, set(), "a probe is left behind (running or a zombie)")

    @unittest.skipUnless(_HAS_PROCFS, "reads this process's children from /proc")
    async def test_a_grandchild_holding_stdout_open_is_cut_off_at_the_reap_bound(self):
        pid_file = os.path.join(self.tmp.name, "grandchild.pid")
        _write_package(
            self.site,
            "import subprocess, sys, time\n"
            # The grandchild inherits stdout and keeps it open; killing the probe does not end the pipe.
            f"g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({pid_file!r}, 'w').write(str(g.pid))\n"
            "for _ in range(1024):\n    sys.stdout.write('x' * 65536)\n"
            "sys.stdout.flush()\ntime.sleep(60)\n",
        )
        def kill_grandchild():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pathlib.Path(pid_file).read_text()), signal.SIGKILL)

        before = _children()
        try:
            with patch.object(backfill_routes, "_REAP_TIMEOUT_S", 1.0), self.assertLogs("palace-daemon", level="WARNING") as logs:
                result, took, procs = await self._route_bounded(8.0, before_cleanup=kill_grandchild)
        finally:
            kill_grandchild()
        self.assertFalse(result)
        self.assertLess(took, 5.0)
        text = "\n".join(logs.output)
        self.assertIn("capability probe printed too much", text)
        self.assertIn("capability probe was not reaped: TimeoutError", text)
        self.assertTrue(procs[0]._transport.is_closing(), "the probe's pipes were not closed")
        await asyncio.sleep(0.2)
        self.assertEqual(_children() - before, set(), "the probe is left behind (running or a zombie)")



async def _drain(stream):
    while await stream.read(65536):
        pass

def _children() -> set[int]:
    """This process's child processes, zombies included, from /proc."""
    me, found = os.getpid(), set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat_line = pathlib.Path("/proc", entry, "stat").read_text()
        except OSError:
            continue
        fields = stat_line.rsplit(")", 1)[1].split()
        if int(fields[1]) == me:
            found.add(int(entry))
    return found


class TestRecordDbErrorKeepsNoSecret(unittest.TestCase):
    """The status handler's DB-error ring buffer keeps a 200-character preview of a connect error, and a
    driver error can quote a DSN it could not parse."""

    def setUp(self):
        db_errors.DB_ERROR_LOG.clear()
        self.addCleanup(db_errors.DB_ERROR_LOG.clear)

    def test_secrets_are_replaced_before_the_preview_is_cut(self):
        password = "FAKE-" + secrets.token_hex(16)
        # The password straddles character 200: a cut made first would keep its first ten characters.
        db_errors.record_db_error(RuntimeError("x" * 190 + password + " tail"), secrets=[password])
        _ts, _pattern, preview = db_errors.DB_ERROR_LOG[-1]
        self.assertTrue(preview.startswith("x" * 190 + "[REDACTED]"))
        for i in range(len(password) - 3):
            self.assertNotIn(password[i : i + 4], preview)

    def test_without_secrets_the_preview_is_as_before(self):
        db_errors.record_db_error(RuntimeError("connection refused"))
        self.assertEqual(db_errors.DB_ERROR_LOG[-1][2], "connection refused")


# Status caches that a refactor of the status handler may add (the off-the-event-loop rework names these). A
# cached answer would skip the connect this test is about, so each one present is cleared before and after.
_STATUS_CACHES = (
    "_STATUS_COUNTS",
    "_STATUS_BREAKDOWN",
    "_STATUS_LOOKUPS",
    "_status_cache",
    "_status_inflight",
    "_status_refresh",
)


def _clear_status_caches():
    for name in _STATUS_CACHES:
        cache = getattr(backfill_routes, name, None)
        if cache is not None and hasattr(cache, "clear"):
            cache.clear()


class TestTheStatusHandlerRecordsNoSecret(_RouteCase):
    """The guard for the status connect's ``secrets=``: driven through the handler, not a helper, so it
    still reaches the connect wherever it moves (a worker thread, a shared ``_status_connect``). It fails
    if that connect records the raw error."""

    def setUp(self):
        super().setUp()
        _clear_status_caches()
        self.addCleanup(_clear_status_caches)

    async def test_a_connect_error_quoting_the_dsn_is_recorded_without_it(self):
        db_errors.DB_ERROR_LOG.clear()
        self.addCleanup(db_errors.DB_ERROR_LOG.clear)
        driver = MagicMock(OperationalError=type("OperationalError", (Exception,), {}))
        driver.connect.side_effect = driver.OperationalError(f'invalid dsn: "{self.dsn}" (password {self.password})')
        with patch.dict(sys.modules, {"psycopg2": driver}), self.assertLogs("palace-daemon", level="WARNING") as logs:
            await backfill_routes.backfill_age_status(None, None)
        self._assert_secret_absent("\n".join(logs.output))
        self.assertTrue(db_errors.DB_ERROR_LOG, "the connect error was recorded")
        preview = db_errors.DB_ERROR_LOG[-1][2]
        self.assertIn("[REDACTED]", preview)
        self._assert_secret_absent(preview)
        self.assertNotIn(urllib.parse.unquote(self.password), preview)


if __name__ == "__main__":
    unittest.main()
