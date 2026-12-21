"""The palace API key never reaches curl's argv (argv is readable by every local user through /proc/<pid>/cmdline
and ps). The scripts hand it over as a curl config read from a pipe (``curl -K <(key_cfg)``; bash's printf is a
builtin, so no process gets the key as an argument).

Each script that runs curl with the key is run for real with a stand-in ``curl`` first on PATH: it records its
argv and the text of every ``-K`` config it was given. The key is a fake built at run time. A static check also
keeps the ``-H "X-Api-Key: $..."`` form out of every tracked script and doc example.

Run with::

    python -m unittest tests.test_curl_key_not_in_argv -v
"""
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_STUB = r"""#!/usr/bin/env bash
# a stand-in curl: records argv (NUL-separated) and each -K config's text, then answers like a healthy daemon
n=$(mktemp "$CURL_STUB_DIR/call.XXXXXX")
printf '%s\0' "$@" > "$n.argv"
prev=
for a in "$@"; do
  if [ "$prev" = -K ] || [ "$prev" = --config ]; then cat -- "$a" >> "$n.cfg"; fi
  prev=$a
done
case "$*" in
  *"/search"*) printf '{"results":[],"warnings":["vector ranked 0 of 1"]}' ;;
  *) printf '{"status":"ok"}' ;;
esac
exit 0
"""


def _run(script, env_extra, cwd=None, timeout=60):
    stub_dir = tempfile.mkdtemp(prefix="curlstub-")
    bin_dir = os.path.join(stub_dir, "bin")
    os.mkdir(bin_dir)
    with open(os.path.join(bin_dir, "curl"), "w", encoding="utf-8") as f:
        f.write(_STUB)
    os.chmod(os.path.join(bin_dir, "curl"), 0o755)
    with open(os.path.join(bin_dir, "systemd-cat"), "w", encoding="utf-8") as f:  # the host's journal stays out
        f.write("#!/bin/sh\ncat >/dev/null\n")
    os.chmod(os.path.join(bin_dir, "systemd-cat"), 0o755)
    home = os.path.join(stub_dir, "home")
    os.mkdir(home)
    env = {
        "PATH": bin_dir + os.pathsep + "/usr/bin:/bin",
        "HOME": home,
        "CURL_STUB_DIR": stub_dir,
        "TMPDIR": stub_dir,
    }
    env.update(env_extra)
    r = subprocess.run(["bash", os.path.join(_ROOT, script)], env=env, cwd=cwd or stub_dir,
                       capture_output=True, text=True, timeout=timeout)
    return stub_dir, r


def _calls(stub_dir, want=1, wait_s=5.0):
    deadline = time.monotonic() + wait_s
    while True:
        argvs = sorted(n for n in os.listdir(stub_dir) if n.endswith(".argv"))
        if len(argvs) >= want or time.monotonic() > deadline:
            break
        time.sleep(0.05)
    out = []
    for name in argvs:
        base = os.path.join(stub_dir, name[: -len(".argv")])
        with open(base + ".argv", "rb") as f:
            argv = [a.decode() for a in f.read().split(b"\0") if a]
        cfg = ""
        if os.path.exists(base + ".cfg"):
            with open(base + ".cfg", encoding="utf-8") as f:
                cfg = f.read()
        out.append((argv, cfg))
    return out


class TestScriptsKeepTheKeyOutOfArgv(unittest.TestCase):
    def setUp(self):
        self.key = "fake-key-" + secrets.token_hex(12)
        real = globals()["_run"]

        def _run_and_clean(*a, **k):
            stub_dir, r = real(*a, **k)
            self.addCleanup(shutil.rmtree, stub_dir, True)
            return stub_dir, r

        self._run = _run_and_clean

    def _assert(self, calls, want):
        self.assertGreaterEqual(len(calls), want, f"the script ran curl {len(calls)} time(s), not {want}")
        for argv, cfg in calls:
            self.assertFalse(any(self.key in a for a in argv), "the key is in curl's argv")
            self.assertIn(f'header = "x-api-key: {self.key}"', cfg, "the key did not reach curl as a header")

    def test_verify_routes(self):
        stub_dir, _r = self._run("scripts/verify-routes.sh",
                            {"PALACE_API_KEY": self.key, "PALACE_DAEMON_URL": "http://127.0.0.1:9"})
        self._assert(_calls(stub_dir), 1)

    def test_auto_repair_if_empty(self):
        """The health wait, the search probe and the background rebuild: all three curl calls."""
        stub_dir, r = self._run("scripts/auto-repair-if-empty.sh",
                           {"PALACE_API_KEY": self.key, "PALACE_AUTO_REPAIR_WAIT_SECS": "2",
                            "PALACE_ENV_FILE": "/nonexistent"})
        self.assertEqual(r.returncode, 0, r.stderr[-300:])
        self._assert(_calls(stub_dir, want=3), 3)

    def test_no_key_sends_no_header(self):
        stub_dir, _r = self._run("scripts/verify-routes.sh",
                            {"PALACE_API_KEY": "", "PALACE_DAEMON_URL": "http://127.0.0.1:9"})
        calls = _calls(stub_dir)
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(all(cfg == "" for _argv, cfg in calls), "an empty key still wrote a header")

    def test_the_helper_escapes_quotes_and_backslashes(self):
        """A key holding a quote or a backslash stays one header value in curl's config syntax."""
        with open(os.path.join(_ROOT, "scripts/verify-routes.sh"), encoding="utf-8") as f:
            text = f.read()
        fn = re.search(r"^key_cfg\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        r = subprocess.run(["bash", "-c", fn + "key_cfg"], env={"KEY": 'a"b\\c', "PATH": "/usr/bin:/bin"},
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(r.stdout, 'header = "x-api-key: a\\"b\\\\c"\n')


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
        """The instrument: the pattern matches the old form, quoted either way."""
        for line in ('curl -H "X-Api-Key: $PALACE_API_KEY"', "curl -H 'x-api-key: $KEY'", 'HEADERS=(-H "x-api-key: $KEY")'):
            self.assertRegex(line, self._FORM)


if __name__ == "__main__":
    unittest.main()
