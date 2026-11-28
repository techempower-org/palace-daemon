"""The needles check asks the daemon instead of fetching every needle itself (row c81d2860, 2026-11-28).

The vault ledger's first hour: the palace venv made 50 of 114 vault CLI calls, 30 an hour from
palace-check-redact-needles loading the redaction patterns in its own process (5 needles, every 10 min).
The daemon already holds good values (its refresher), so the check reads GET /redact/needles: labels,
ages and whether the patterns load, never a value, and no vault call.
"""

import http.server
import importlib.util
import json
import os
import sys
import tempfile
import threading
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

    def patterns():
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
            {"ok": True, "error": None, "refresher": True,
             "needles": [{"label": "alpha", "age_s": 12.3}, {"label": "bravo", "age_s": None}]},
        )
        self.assertNotIn(CANARY, r.text)

    def test_a_needle_that_cannot_load_is_not_ok_with_the_modules_reason(self):
        why = "vault item bravo: vault answered rc 1, empty"
        r = self._get(_fake_redact([("alpha", 1.0), ("bravo", None)], load_error=why, alive=False))
        body = r.json()
        self.assertEqual((body["ok"], body["error"], body["refresher"]), (False, why, False))
        self.assertNotIn(CANARY, r.text)

    def test_the_key_is_required(self):
        mod = _fake_redact([("alpha", 1.0)])
        self.assertEqual(self._get(mod, key="the-key", headers={"X-API-Key": "wrong"}).status_code, 401)
        self.assertEqual(self._get(mod, key="the-key", headers={"X-API-Key": "the-key"}).status_code, 200)


class _Daemon(http.server.BaseHTTPRequestHandler):
    reply = (200, {"ok": True, "error": None, "needles": [], "refresher": True})
    seen = []

    def do_GET(self):  # noqa: N802
        _Daemon.seen.append((self.path, self.headers.get("X-API-Key")))
        code, body = _Daemon.reply
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class TestTheCheckAsksTheDaemon(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "config").mkdir()
        (t / "config" / "config.json").write_text(json.dumps({"secret_vault_items": [
            {"id": "item-a", "label": "alpha"}, {"id": "item-b", "label": "bravo"}]}))
        (t / "env").write_text("PALACE_API_KEY=sk-check-test\n")
        # A vault CLI that logs every call and fails: a probe that fetches is visible and refused.
        (t / "bin").mkdir()
        self.calls = t / "bw-calls.log"
        bw = t / "bin" / "bw"
        bw.write_text(f'#!/bin/sh\necho "$*" >> {self.calls}\nexit 1\n')
        bw.chmod(0o755)
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _Daemon)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        _Daemon.seen = []
        self.env = patch.dict(os.environ, {
            "MEMPALACE_CONFIG_DIR": str(t / "config"),
            "PALACE_CHECKS_DSN_FILE": str(t / "env"),
            "PALACE_DAEMON_URL": f"http://127.0.0.1:{self.srv.server_port}",
            "PATH": f"{t / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            # a dead proxy, and no exemption for loopback: a probe that honours the environment fails
            "HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9",
            "NO_PROXY": "", "no_proxy": "",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_loaded_needles_cost_no_vault_call_and_the_key_rides_one_header(self):
        _Daemon.reply = (200, {"ok": True, "error": None, "needles": [], "refresher": True})
        err, labels = needles._probe()
        self.assertIsNone(err)
        self.assertEqual(labels, ["alpha", "bravo"])
        self.assertFalse(self.calls.exists(), "the check called the vault CLI")
        self.assertEqual(_Daemon.seen, [("/redact/needles", "sk-check-test")])  # direct, not via HTTP_PROXY

    def test_a_needle_the_daemon_cannot_load_fails_the_check_by_label(self):
        _Daemon.reply = (200, {"ok": False, "error": "vault item bravo: vault unreachable (TimeoutExpired)"})
        err, labels = needles._probe()
        state, fact = needles.assess(err, labels, ["x"], 2)
        self.assertEqual(state, "fail")
        self.assertIn("vault item bravo", fact)
        self.assertIn("vault-unreachable", fact)
        self.assertFalse(self.calls.exists())

    def test_a_daemon_that_cannot_answer_fails_closed(self):
        _Daemon.reply = (401, {"detail": "nope"})
        err, labels = needles._probe()
        self.assertEqual(needles.assess(err, labels, ["x"], 2)[0], "fail")
        self.assertIn("daemon-error", needles.assess(err, labels, ["x"], 2)[1])
        os.environ["PALACE_DAEMON_URL"] = "http://127.0.0.1:9"
        err, labels = needles._probe()
        state, fact = needles.assess(err, labels, ["x"], 2)
        self.assertEqual(state, "fail")
        self.assertIn("daemon-unreachable", fact)
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
