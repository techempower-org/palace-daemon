"""The palace API key never reaches curl's argv (argv is readable by every local user through /proc/<pid>/cmdline
and ps). The scripts hand it over as a curl config read from a pipe (``curl -K <(key_cfg)``; bash's printf is a
builtin, so no process gets the key as an argument), and refuse a key holding a control character before any curl
runs (a newline would start another config line).

Every changed call site runs here: ``verify-routes.sh`` to its last line, ``auto-repair-if-empty.sh`` through its
background rebuild, the sweep client for real, and deploy's /graph warm-up lines (deploy itself cannot run here).
A stand-in ``curl`` first on PATH records its argv and every ``-K`` config it read; the record is written config
first, argv last, by rename, so a finished argv file means a finished read. Real curl, against a local receiver,
checks what the header carries. The key is a fake built at run time.

Run with::

    python -m unittest tests.test_curl_key_not_in_argv -v
"""
import http.server
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = ("scripts/auto-repair-if-empty.sh", "scripts/verify-routes.sh", "scripts/deploy.sh",
            "clients/palace-memory-sweep.sh", "scripts/key-cfg.sh")

# Answers every probe verify-routes makes (each token it greps for, a status code for -w) and the auto-repair
# search probe (a "vector ranked 0" warning, so the background rebuild runs).
_STUB = r"""#!/usr/bin/env bash
n=$(mktemp "$CURL_STUB_DIR/call.XXXXXX")
out= prev= w=
: > "$n.cfg"
for a in "$@"; do
  case "$prev" in
    -K|--config) cat -- "$a" >> "$n.cfg" ;;
    -o) out=$a ;;
    -w) w=1 ;;
  esac
  prev=$a
done
body='{"results":[],"warnings":["vector ranked 0 of 1"],"drawers":[],"kg":{},"wings":[],"in_progress":false,"name":"palace-daemon"}'
if [ -n "$out" ]; then printf '%s' "$body" > "$out"; else printf '%s' "$body"; fi
[ -n "$w" ] && printf '%s' "${CURL_STUB_CODE:-200}"
printf '%s\0' "$@" > "$n.tmp" && mv "$n.tmp" "$n.argv"
exit 0
"""


class _Base(unittest.TestCase):
    def setUp(self):
        self.key = "fake-key-" + secrets.token_hex(12)
        self.dir = tempfile.mkdtemp(prefix="curlstub-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        self._exe("curl", _STUB)
        self._exe("systemd-cat", "#!/bin/sh\ncat >/dev/null\n")  # the host's journal stays out
        self.home = os.path.join(self.dir, "home")
        os.mkdir(self.home)

    def _exe(self, name, text):
        p = os.path.join(self.bin, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(p, 0o755)

    def _env(self, **extra):
        env = {"PATH": self.bin + os.pathsep + "/usr/bin:/bin", "HOME": self.home, "CURL_STUB_DIR": self.dir,
               "TMPDIR": self.dir}
        env.update(extra)
        return env

    def _bash(self, args, env, timeout=60):
        return subprocess.run(["bash", *args], env=env, cwd=self.dir, capture_output=True, text=True,
                              timeout=timeout)

    def _calls(self, want=0, wait_s=10.0):
        deadline = time.monotonic() + wait_s
        while True:
            names = sorted(n for n in os.listdir(self.dir) if n.endswith(".argv"))
            if len(names) >= want or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        out = []
        for name in names:
            base = os.path.join(self.dir, name[: -len(".argv")])
            with open(base + ".argv", "rb") as f:
                argv = [a.decode() for a in f.read().split(b"\0") if a]
            with open(base + ".cfg", encoding="utf-8") as f:
                out.append((argv, f.read()))
        return out

    def _assert_every_call(self, calls, want):
        self.assertEqual(len(calls), want, f"curl ran {len(calls)} time(s), not {want}")
        for argv, cfg in calls:
            self.assertFalse(any(self.key in a for a in argv), "the key is in curl's argv")
            self.assertEqual(cfg, f'header = "x-api-key: {self.key}"\n', "the key did not reach curl as a header")


def _verify_routes_calls():
    """One curl per probe line in verify-routes.sh, plus its limit=3 check."""
    with open(os.path.join(_ROOT, "scripts/verify-routes.sh"), encoding="utf-8") as f:
        return len(re.findall(r"^(?:probe|probe_status|probe_json_field) ", f.read(), re.M)) + 1


class TestEveryCallSite(_Base):
    def test_verify_routes_runs_to_the_end(self):
        """Every probe (body, JSON field, the status canaries) and the limit=3 check."""
        r = self._bash([os.path.join(_ROOT, "scripts/verify-routes.sh")],
                       self._env(PALACE_API_KEY=self.key, PALACE_DAEMON_URL="http://127.0.0.1:9", CURL_STUB_CODE="400"))
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertIn("all routes verified", r.stdout)
        self._assert_every_call(self._calls(), _verify_routes_calls())

    def test_auto_repair_through_its_background_rebuild(self):
        """The health wait, the search probe, and the backgrounded rebuild, waited for until its read is done."""
        r = self._bash([os.path.join(_ROOT, "scripts/auto-repair-if-empty.sh")],
                       self._env(PALACE_API_KEY=self.key, PALACE_AUTO_REPAIR_WAIT_SECS="2",
                                 PALACE_ENV_FILE="/nonexistent"))
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        calls = self._calls(want=3)
        self._assert_every_call(calls, 3)
        self.assertTrue(any(a.endswith("/repair") for argv, _cfg in calls for a in argv), "no rebuild call")

    def test_the_sweep_client(self):
        mem = os.path.join(self.home, ".claude", "projects", "-home-u-Projects-sample", "memory")
        os.makedirs(mem)
        with open(os.path.join(mem, "note.md"), "w", encoding="utf-8") as f:
            f.write("# a note built for the test\n")
        r = self._bash([os.path.join(_ROOT, "clients/palace-memory-sweep.sh")],
                       self._env(PALACE_API_KEY=self.key, PALACE_DAEMON_URL="http://127.0.0.1:9",
                                 PALACE_SWEEP_LOG=os.path.join(self.dir, "sweep.log")))
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self._assert_every_call(self._calls(), 1)

    def test_deploys_graph_warm_up(self):
        """deploy.sh cannot run here; its own key_check, key_cfg and warm-up lines run as written."""
        with open(os.path.join(_ROOT, "scripts/deploy.sh"), encoding="utf-8") as f:
            text = f.read()
        fns = "".join(re.search(rf"^{n}\(\) \{{\n.*?^\}}\n", text, re.S | re.M).group(0)
                      for n in ("key_check", "key_cfg"))
        warm = [ln.strip() for ln in text.splitlines() if ln.strip().startswith(("warm_args=(", "warm_code=$(curl"))]
        self.assertEqual(len(warm), 2, warm)
        body = "set -euo pipefail\nKEY=$PALACE_API_KEY\nURL=http://127.0.0.1:9\n" + fns + "\n".join(warm) + '\necho "$warm_code"\n'
        r = self._bash(["-c", body], self._env(PALACE_API_KEY=self.key))
        self.assertEqual(r.stdout.strip(), "200", r.stderr[-300:])
        self._assert_every_call(self._calls(), 1)


class TestTheKey(_Base):
    def test_no_key_sends_no_header(self):
        r = self._bash([os.path.join(_ROOT, "scripts/verify-routes.sh")],
                       self._env(PALACE_API_KEY="", PALACE_DAEMON_URL="http://127.0.0.1:9", CURL_STUB_CODE="400"))
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        calls = self._calls()
        self.assertEqual(len(calls), _verify_routes_calls())
        self.assertTrue(all(cfg == "" for _a, cfg in calls), "an empty key still wrote a header")

    def test_a_key_with_a_control_character_is_refused_before_any_curl(self):
        for bad in ("a\nurl = http://127.0.0.1:9/x", "a\rb", "a\tb", "a\x7fb"):
            for script, extra in (("scripts/verify-routes.sh", {}), ("scripts/auto-repair-if-empty.sh",
                                                                    {"PALACE_ENV_FILE": "/nonexistent"}),
                                  ("clients/palace-memory-sweep.sh", {}), ("scripts/key-cfg.sh", {})):
                with self.subTest(script=script, key=repr(bad)):
                    r = self._bash([os.path.join(_ROOT, script)], self._env(PALACE_API_KEY=bad, **extra))
                    self.assertEqual(r.returncode, 2, r.stderr[-200:])
                    self.assertIn("control character", r.stderr)
                    self.assertEqual(r.stdout, "")
                    self.assertEqual(self._calls(), [], "curl ran with a refused key")

    def test_every_copy_of_the_helper_is_the_same(self):
        """The four scripts keep their own copy (the sweep client is installed alone); none may drift."""
        bodies = set()
        for rel in _SCRIPTS:
            with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
                text = f.read()
            bodies.add("".join(re.search(rf"^{n}\(\) \{{\n.*?^\}}\n", text, re.S | re.M).group(0)
                               for n in ("key_check", "key_cfg")))
        self.assertEqual(len(bodies), 1)


class _Receiver(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        _Receiver.seen.append(self.headers.get_all("x-api-key") or [])
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


@unittest.skipUnless(shutil.which("curl", path="/usr/bin:/bin"), "needs a real curl")
class TestRealCurlSendsTheKeyAsIs(_Base):
    """The config text is what real curl parses: the header it sends carries the key byte for byte, once."""

    def test_quotes_and_backslashes_arrive_intact(self):
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Receiver)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        for key in ('plain-' + secrets.token_hex(4), 'q"uote', 'back\\slash', 'bs\\n-not-a-newline', '\\"mix\\\\'):
            with self.subTest(key=key):
                _Receiver.seen.clear()
                r = subprocess.run(
                    ["bash", "-c", f'/usr/bin/curl -sS -K <("{os.path.join(_ROOT, "scripts/key-cfg.sh")}") '
                                   f'http://127.0.0.1:{port}/'],
                    env={"PATH": "/usr/bin:/bin", "PALACE_API_KEY": key}, capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(_Receiver.seen, [[key]])


class TestNoKeyInCurlArgvForm(unittest.TestCase):
    """The ``-H "X-Api-Key: $VAR"`` form is gone from every tracked script and doc example."""

    _FORM = re.compile(r"""-H\s+["']x-api-key:\s*\$""", re.I)

    def test_no_tracked_file_uses_the_argv_form(self):
        files = subprocess.run(["git", "ls-files"], cwd=_ROOT, capture_output=True, text=True, check=True).stdout
        hits = []
        for rel in files.splitlines():
            if rel.startswith(("docs/evals/", "tests/")) or not rel.endswith((".sh", ".py", ".md")):
                continue
            try:
                with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
                    for i, line in enumerate(f, 1):
                        if self._FORM.search(line):
                            hits.append(f"{rel}:{i}")
            except (OSError, UnicodeDecodeError):
                continue
        self.assertEqual(hits, [])

    def test_the_check_sees_the_form(self):
        for line in ('curl -H "X-Api-Key: $PALACE_API_KEY"', "curl -H 'x-api-key: $KEY'", 'HEADERS=(-H "x-api-key: $KEY")'):
            self.assertRegex(line, self._FORM)


if __name__ == "__main__":
    unittest.main()
