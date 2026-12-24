"""scripts/mine_source.py: the hourly call-records timer's client for POST /mine with ``source``.

A stub daemon on 127.0.0.1 records what arrives. Claims: the body is exactly {dir, source}; the key
rides the X-API-Key header and never reaches the output; the exit code is the mine's; a skip is 0; a
refusal, a non-loopback URL, a missing key or a redirect is 1 and (for the last three) the key is not
sent anywhere else.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

import mine_source  # noqa: E402

KEY = "k" + "test" * 5  # built at run time; token-shaped (20+ chars), as post_body requires


class _Stub(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        self.server.seen.append((self.path, self.headers.get("X-API-Key"), json.loads(self.rfile.read(n))))
        status, doc = self.server.answer
        body = json.dumps(doc).encode()
        self.send_response(status)
        if status in (301, 302, 307):
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class TestMineSourceClient(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), _Stub)
        self.srv.seen, self.srv.answer = [], (200, {"returncode": 0, "stdout": "2 drawer(s).", "stderr": ""})
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Path(self.tmp.name) / "env"
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        self._write_env(KEY, self.url)
        # The whole environment is restored after each test (CodeRabbit #363): NO_PROXY is cleared so a
        # session that exempts loopback cannot hide a proxy bug, and that must not leak into later tests.
        env = patch.dict(os.environ, {"PALACE_DAEMON_ENV_FILE": str(self.env)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("NO_PROXY", None)
        os.environ.pop("no_proxy", None)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def _write_env(self, key, url):
        lines = ([f"PALACE_API_KEY={key}"] if key else []) + ([f"PALACE_DAEMON_URL={url}"] if url else [])
        self.env.write_text("\n".join(lines) + "\n")

    def _run(self, directory="~/calls", adapter="livekit-calls"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mine_source.main(["mine_source.py", directory, adapter])
        self.assertNotIn(KEY, out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue()

    def test_posts_exactly_dir_and_source_with_the_key_header(self):
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.srv.seen), 1)
        path, key, body = self.srv.seen[0]
        self.assertEqual((path, key), ("/mine", KEY))
        self.assertEqual(body, {"dir": os.path.expanduser("~/calls"), "source": "livekit-calls"})
        self.assertIn("2 drawer(s).", out)

    def test_the_exit_code_is_the_mines(self):
        self.srv.answer = (200, {"returncode": 3, "stdout": "", "stderr": "lock held"})
        self.assertEqual(self._run()[0], 3)

    def test_a_skip_is_zero(self):
        self.srv.answer = (200, {"skipped": True, "reason": "repair-in-progress"})
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("skipped", out)

    def test_a_refusal_is_one(self):
        self.srv.answer = (400, {"detail": "'source' mines are blocking"})
        self.assertEqual(self._run()[0], 1)

    def test_a_redirect_is_not_followed(self):
        self.srv.answer = (307, {})
        self.assertEqual(self._run()[0], 1)
        self.assertEqual(len(self.srv.seen), 1)

    def test_a_non_loopback_url_gets_nothing(self):
        self._write_env(KEY, "http://192.0.2.10:8085")
        rc, _, err = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("loopback", err)
        self.assertEqual(self.srv.seen, [])

    def test_no_key_asks_nobody(self):
        self._write_env("", self.url)
        self.assertEqual(self._run()[0], 1)
        self.assertEqual(self.srv.seen, [])

    def test_a_request_refused_before_sending_is_told_apart_from_no_answer(self):
        """xreview r2 #1 on pd#437: REFUSED (nothing sent: no key, or no loopback URL) is not 0 (sent, no answer)."""
        for env in (("", self.url), (KEY, "http://192.0.2.10:8085")):
            with self.subTest(env=env[1]):
                self._write_env(*env)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(mine_source.post_body({"dir": "/x"}), (mine_source.REFUSED, None))
                self.assertEqual(self.srv.seen, [])
        self._write_env(KEY, "http://127.0.0.1:9")  # nothing listens: sent, no answer
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mine_source.post_body({"dir": "/x"}, timeout=5), (0, None))
        self.assertNotEqual(mine_source.REFUSED, 0)


if __name__ == "__main__":
    unittest.main()
