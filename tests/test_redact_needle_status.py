"""The needles check asks the daemon instead of fetching every needle itself (row c81d2860, 2026-11-28).

The vault ledger's first hour: the palace venv made 50 of 114 vault CLI calls, 30 an hour from
palace-check-redact-needles loading the redaction patterns in its own process (5 needles, every 10 min).
The daemon already holds good values (its refresher), so the check reads GET /redact/needles: labels,
ages and whether the patterns load, never a value, and no vault call. Lead ruling after review round 1:
the response carries allowlisted codes only; the check refuses redirects, talks to loopback only, takes
exactly 200 plus the schema as ok, and refuses a missing key.
"""

import http.server
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))
_spec = importlib.util.spec_from_file_location("check_redact_needles_status", CHECKS / "redact_needles.py")
needles = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(needles)

CANARY = "canary" + "needlevalue" + "q"  # a kept needle value: must never leave the daemon


class Unavailable(RuntimeError):
    pass


def _fake_redact(status, load_error=None, alive=True):
    mod = types.ModuleType("mempalace.redact")
    mod.SecretPatternsUnavailable = Unavailable
    mod._vault_values = {"item-a": (CANARY, 0.0)}
    mod._refresher_alive = lambda: alive
    mod.vault_status = lambda: status
    mod.redact = lambda text: text.replace(CANARY, "[redacted vault alpha]")

    def patterns():
        if isinstance(load_error, Exception):
            raise load_error
        if load_error:
            raise Unavailable(load_error)
        return []

    mod.patterns = patterns
    return mod


class TestNeedleStatusEndpoint(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def _get(self, mod, key="", headers=None):
        with patch.dict(os.environ, {"PALACE_API_KEY": key}), patch.dict(
            sys.modules, {"mempalace.redact": mod}
        ), patch.object(sys.modules["mempalace"], "redact", mod, create=True):
            return self.client.get("/redact/needles", headers=headers or {})

    def test_labels_ages_and_load_state_never_a_value(self):
        r = self._get(_fake_redact([("alpha", 12.34), ("bravo", None)]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {"ok": True, "error": None, "label": None, "refresher": True,
             "needles": [{"label": "alpha", "age_s": 12.3}, {"label": "bravo", "age_s": None}]},
        )
        self.assertNotIn(CANARY, r.text)

    def test_a_needle_that_cannot_load_answers_a_code_and_a_configured_label(self):
        why = "vault item bravo: vault answered rc 1, empty"
        r = self._get(_fake_redact([("alpha", 1.0), ("bravo", None)], load_error=why, alive=False))
        body = r.json()
        self.assertEqual((body["ok"], body["error"], body["label"], body["refresher"]),
                         (False, "vault-locked-or-empty", "bravo", False))
        self.assertNotIn("answered rc", r.text)

    def test_secret_bearing_exception_text_never_reaches_the_response_or_the_log_raw(self):
        why = f"vault item bravo: vault answered rc 1, value {CANARY} (and more)"
        mod = _fake_redact([("alpha", 1.0), ("bravo", None)], load_error=why)
        with self.assertLogs("palace-daemon", level="WARNING") as logs:
            r = self._get(mod)
        self.assertEqual((r.json()["error"], r.json()["label"]), ("vault-error", "bravo"))
        self.assertNotIn(CANARY, r.text)
        self.assertNotIn("(and more)", r.text)
        log = "\n".join(logs.output)
        self.assertNotIn(CANARY, log)
        self.assertIn("[redacted vault alpha]", log)  # the text went through the redactor
        # Any other exception: its type only, never its message.
        r = self._get(_fake_redact([("alpha", 1.0)], load_error=ValueError(f"boom {CANARY}")))
        self.assertEqual(r.json()["error"], "unavailable")
        self.assertNotIn(CANARY, r.text)

    def test_a_label_not_configured_is_never_echoed(self):
        why = "vault item injected-label: vault unreachable (TimeoutExpired)"
        r = self._get(_fake_redact([("alpha", 1.0)], load_error=why))
        self.assertEqual((r.json()["error"], r.json()["label"]), ("vault-unreachable", None))

    def test_the_key_is_required(self):
        mod = _fake_redact([("alpha", 1.0)])
        self.assertEqual(self._get(mod, key="the-key", headers={"X-API-Key": "wrong"}).status_code, 401)
        self.assertEqual(self._get(mod, key="the-key", headers={"X-API-Key": "the-key"}).status_code, 200)


OK_BODY = {"ok": True, "error": None, "label": None, "refresher": True, "needles": [{"label": "alpha", "age_s": 3.0}]}


class _Daemon(http.server.BaseHTTPRequestHandler):
    reply = (200, OK_BODY)
    delay = 0.0
    seen: list = []

    def do_GET(self):  # noqa: N802
        _Daemon.seen.append((self.path, self.headers.get("X-API-Key")))
        if _Daemon.delay:
            time.sleep(_Daemon.delay)
        code, body = _Daemon.reply
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        if 300 <= code < 400:
            self.send_header("Location", _Other.url + "/redact/needles")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class _Other(http.server.BaseHTTPRequestHandler):
    url = ""
    seen: list = []

    def do_GET(self):  # noqa: N802
        _Other.seen.append(self.headers.get("X-API-Key"))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(OK_BODY).encode())

    def log_message(self, *a):
        pass


class TestTheCheckAsksTheDaemon(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = Path(self.tmp.name)
        (t / "config").mkdir()
        (t / "config" / "config.json").write_text(json.dumps({"secret_vault_items": [
            {"id": "item-a", "label": "alpha"}, {"id": "item-b", "label": "bravo"}]}))
        # A vault CLI that logs every call and fails: a probe that fetches is visible and refused.
        (t / "bin").mkdir()
        self.calls = t / "bw-calls.log"
        bw = t / "bin" / "bw"
        bw.write_text(f'#!/bin/sh\necho "$*" >> {self.calls}\nexit 1\n')
        bw.chmod(0o755)
        self.servers = []
        for handler in (_Daemon, _Other):
            s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.servers.append(s)
        _Other.url = f"http://127.0.0.1:{self.servers[1].server_port}"
        _Daemon.seen, _Other.seen, _Daemon.delay, _Daemon.reply = [], [], 0.0, (200, OK_BODY)
        self.write_env(f"http://127.0.0.1:{self.servers[0].server_port}")
        self.env = patch.dict(os.environ, {
            "MEMPALACE_CONFIG_DIR": str(t / "config"),
            "PALACE_CHECKS_DSN_FILE": str(t / "env"),
            "PATH": f"{t / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            # a dead proxy, and no exemption for loopback: a probe that honours the environment fails
            "HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9",
            "NO_PROXY": "", "no_proxy": "",
        })
        self.env.start()

    def write_env(self, url, key="sk-check-test"):
        lines = [f"PALACE_DAEMON_URL={url}"] + ([f"PALACE_API_KEY={key}"] if key is not None else [])
        (self.t / "env").write_text("\n".join(lines) + "\n")

    def tearDown(self):
        self.env.stop()
        for s in self.servers:
            s.shutdown()
            s.server_close()
        self.tmp.cleanup()

    def code(self):
        err, labels = needles._probe()
        return (None if err is None else needles.assess(err, labels, ["x"], 2)[1]), err

    def test_loaded_needles_cost_no_vault_call_and_the_key_rides_one_header(self):
        err, labels = needles._probe()
        self.assertIsNone(err)
        self.assertEqual(labels, ["alpha", "bravo"])
        self.assertFalse(self.calls.exists(), "the check called the vault CLI")
        self.assertEqual(_Daemon.seen, [("/redact/needles", "sk-check-test")])  # direct, not via HTTP_PROXY

    def test_a_needle_the_daemon_cannot_load_fails_the_check_by_label(self):
        _Daemon.reply = (200, {**OK_BODY, "ok": False, "error": "vault-unreachable", "label": "bravo"})
        fact, _ = self.code()
        self.assertIn("vault item bravo", fact)
        self.assertIn("vault-unreachable", fact)
        self.assertFalse(self.calls.exists())

    def test_an_unknown_code_or_label_from_the_daemon_is_never_echoed(self):
        _Daemon.reply = (200, {**OK_BODY, "ok": False, "error": "free text from somewhere", "label": "evil"})
        fact, err = self.code()
        self.assertEqual(err, "daemon-error")
        self.assertNotIn("free text", fact)
        self.assertNotIn("evil", fact)

    def test_a_redirect_is_refused_and_the_key_goes_nowhere_else(self):
        _Daemon.reply = (302, b"")
        fact, err = self.code()
        self.assertEqual(err, "daemon-error")
        self.assertEqual(_Other.seen, [])

    def test_a_malformed_body_is_daemon_error(self):
        for body in (b"not json", {"ok": True}, {**OK_BODY, "extra": 1}, {**OK_BODY, "ok": "yes"},
                     {**OK_BODY, "needles": [{"label": "alpha"}]}, {**OK_BODY, "error": "x"}, []):
            _Daemon.reply = (200, body)
            self.assertEqual(self.code()[1], "daemon-error", body)
        for status in (201, 401, 404, 500):
            _Daemon.reply = (status, OK_BODY)
            self.assertEqual(self.code()[1], "daemon-error", status)

    def test_unreachable_only_on_connect_or_the_deadline(self):
        self.write_env("http://127.0.0.1:9")
        self.assertEqual(self.code()[1], "daemon-unreachable")
        self.write_env(f"http://127.0.0.1:{self.servers[0].server_port}")
        _Daemon.delay = 3.0
        with patch.object(needles, "TOTAL_DEADLINE", 0.5):
            t0 = time.monotonic()
            self.assertEqual(self.code()[1], "daemon-unreachable")
            self.assertLess(time.monotonic() - t0, 2.0)

    def test_a_missing_or_empty_key_refuses_before_any_request(self):
        for key in (None, ""):
            self.write_env(f"http://127.0.0.1:{self.servers[0].server_port}", key=key)
            self.assertEqual(self.code()[1], "key-missing")
        self.assertEqual(_Daemon.seen, [])

    def test_the_key_goes_to_loopback_only(self):
        for url in ("http://10.0.0.5:8085", "https://127.0.0.1:8085", "http://user@127.0.0.1:8085",
                    "http://127.0.0.1:8085/elsewhere", "http://127.0.0.1.example.com:8085"):
            self.write_env(url)
            self.assertEqual(self.code()[1], "daemon-error", url)
        self.assertEqual(_Daemon.seen, [])


if __name__ == "__main__":
    unittest.main()
