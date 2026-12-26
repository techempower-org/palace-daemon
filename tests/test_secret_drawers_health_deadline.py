"""CHECK palace-secret-drawers, pd#458 Oracle r3 lows (Flow d1090708).

1. The 10 s /health deadline held against a stalled server but not a slow drip: ``stream.read(4096)`` blocks until
   4096 bytes or EOF, and urlopen's timeout is per recv, so 1 byte every 2 s (Content-Length 30) held the check
   58 s. The tests below use a REAL local socket server that drips, not a faked clock.
2. Under a known skew every hit is "older", so a real skipped-redaction FAIL stayed a WARN indefinitely: the line
   now says how long the skew has lasted and fails after SKEW_FAIL_AFTER.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CHECKS = ROOT / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"check_{name}", CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sd = _load("secret_drawers")
NOW = dt.datetime(2026, 12, 26, 12, 46, tzinfo=dt.timezone.utc)
A, B = "a" * 64, "b" * 64


class DrippingServer:
    """Answers one request with ``status``, a Content-Length of ``length`` and then ``length`` bytes, one every
    ``gap`` seconds."""

    def __init__(self, status=200, length=10, gap=0.5, body=b"x"):
        self.status, self.length, self.gap, self.body = status, length, gap, body
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        self.sock.settimeout(0.2)
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            conn.settimeout(2)
            conn.recv(4096)
            reason = {200: "OK", 503: "Service Unavailable"}[self.status]
            conn.sendall(
                f"HTTP/1.1 {self.status} {reason}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {self.length}\r\nConnection: close\r\n\r\n".encode()
            )
            for _ in range(self.length):
                if self.stop:
                    break
                time.sleep(self.gap)
                conn.sendall(self.body)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop = True
        self.sock.close()


class SlowDripHoldsTheDeadline(unittest.TestCase):
    DEADLINE = 1.5

    def _elapsed(self, status):
        server = DrippingServer(status=status, length=10, gap=0.5)
        self.addCleanup(server.close)
        env = {"PALACE_DAEMON_URL": f"http://127.0.0.1:{server.port}"}
        with mock.patch.dict(os.environ, env), mock.patch.object(sd, "_HEALTH_DEADLINE_S", self.DEADLINE):
            started = time.monotonic()
            got = sd.daemon_redact_sha()
            return got, time.monotonic() - started

    def test_a_one_byte_drip_on_a_200_ends_at_the_deadline(self):
        got, took = self._elapsed(200)
        self.assertIsNone(got)
        self.assertLess(took, self.DEADLINE + 1.0, f"the deadline was {self.DEADLINE} s; the read held {took:.1f} s")

    def test_a_one_byte_drip_on_a_503_ends_at_the_deadline(self):
        got, took = self._elapsed(503)
        self.assertIsNone(got)
        self.assertLess(took, self.DEADLINE + 1.0, f"the deadline was {self.DEADLINE} s; the read held {took:.1f} s")

    def test_a_prompt_answer_still_reads_over_a_real_socket(self):
        body = json.dumps({"status": "ok", "redact_sha": A}).encode()
        s2 = socket.socket()
        s2.bind(("127.0.0.1", 0))
        s2.listen(1)
        port = s2.getsockname()[1]

        def serve():
            c, _ = s2.accept()
            c.recv(4096)
            c.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body
            )
            c.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        self.addCleanup(s2.close)
        with mock.patch.dict(os.environ, {"PALACE_DAEMON_URL": f"http://127.0.0.1:{port}"}):
            self.assertEqual(sd.daemon_redact_sha(), A)
        t.join(2)


class SkewAge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "skew.json"

    def test_the_first_sight_of_a_skew_is_age_zero_and_is_remembered(self):
        self.assertEqual(sd.skew_age(self.state, A, B, NOW), dt.timedelta(0))
        self.assertTrue(self.state.exists())

    def test_the_age_grows_across_runs(self):
        sd.skew_age(self.state, A, B, NOW)
        self.assertEqual(sd.skew_age(self.state, A, B, NOW + dt.timedelta(hours=7)), dt.timedelta(hours=7))

    def test_a_different_pair_of_shas_is_a_new_skew(self):
        sd.skew_age(self.state, A, B, NOW)
        self.assertEqual(sd.skew_age(self.state, A, "c" * 64, NOW + dt.timedelta(hours=9)), dt.timedelta(0))

    def test_no_skew_forgets_the_old_one(self):
        sd.skew_age(self.state, A, B, NOW)
        self.assertIsNone(sd.skew_age(self.state, B, B, NOW + dt.timedelta(hours=1)))
        self.assertFalse(self.state.exists())
        self.assertEqual(sd.skew_age(self.state, A, B, NOW + dt.timedelta(hours=30)), dt.timedelta(0))

    def test_an_unreadable_state_starts_over_and_a_state_that_cannot_be_written_is_unknown(self):
        self.state.write_text("not json")
        self.assertEqual(sd.skew_age(self.state, A, B, NOW), dt.timedelta(0))
        blocker = Path(self.tmp.name) / "afile"
        blocker.write_text("x")  # a directory cannot be made under a regular file
        self.assertIsNone(sd.skew_age(blocker / "s.json", A, B, NOW))

    def test_the_state_holds_shas_and_a_time_never_a_value(self):
        sd.skew_age(self.state, A, B, NOW)
        data = json.loads(self.state.read_text())
        self.assertEqual(set(data), {"loaded", "disk", "since"})


class SkewLineAge(unittest.TestCase):
    def test_a_young_skew_is_a_warn_that_says_its_age(self):
        out = sd.assess([], {}, {("money", "code"): 7}, 0, 10, NOW, skew=True, skew_age=dt.timedelta(hours=2, minutes=5))
        self.assertTrue(out.startswith("CHECK palace-secret-drawers warn"), out)
        self.assertIn("2 h 5 min", out)

    def test_an_old_skew_fails_even_with_no_hit(self):
        out = sd.assess([], {}, {}, 0, 10, NOW, skew=True, skew_age=sd.SKEW_FAIL_AFTER + dt.timedelta(minutes=1))
        self.assertTrue(out.startswith("CHECK palace-secret-drawers fail"), out)
        self.assertIn("restart palace-daemon", out)
        self.assertIn("older redactor", out)

    def test_just_under_the_limit_is_still_a_warn(self):
        out = sd.assess([], {}, {}, 0, 10, NOW, skew=True, skew_age=sd.SKEW_FAIL_AFTER - dt.timedelta(minutes=1))
        self.assertTrue(out.startswith("CHECK palace-secret-drawers warn"), out)

    def test_an_unknown_age_is_a_warn_that_says_so(self):
        out = sd.assess([], {}, {}, 0, 10, NOW, skew=True, skew_age=None)
        self.assertTrue(out.startswith("CHECK palace-secret-drawers warn"), out)
        self.assertIn("age unknown", out)

    def test_the_limit_is_a_named_number_of_hours(self):
        self.assertEqual(sd.SKEW_FAIL_AFTER, dt.timedelta(hours=6))

    def test_no_skew_is_untouched_by_the_age(self):
        self.assertTrue(sd.assess([], {}, {}, 0, 10, NOW, skew_age=dt.timedelta(hours=99)).startswith(
            "CHECK palace-secret-drawers ok"))


class BodyRecordsTheSkew(unittest.TestCase):
    def test_a_run_under_skew_writes_the_state_file_in_the_checks_dir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_psycopg = mock.MagicMock()
        fake_psycopg.connect.side_effect = RuntimeError("no database here")
        env = {"PALACE_CHECKS_DIR": tmp.name, "PALACE_CHECKS_DSN_FILE": str(Path(tmp.name) / "env")}
        (Path(tmp.name) / "env").write_text("MEMPALACE_POSTGRES_DSN=postgresql://x\n")
        with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}), \
                mock.patch.object(sd, "daemon_redact_sha", return_value=A), \
                mock.patch.object(sd, "redact_source_sha", return_value=B), \
                mock.patch.object(sd, "daemon_start", return_value=None):
            sd.body()
        self.assertTrue((Path(tmp.name) / sd.SKEW_STATE_FILE).exists())

    def test_the_age_reaches_the_line(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (Path(tmp.name) / "env").write_text("MEMPALACE_POSTGRES_DSN=postgresql://x\n")
        env = {"PALACE_CHECKS_DIR": tmp.name, "PALACE_CHECKS_DSN_FILE": str(Path(tmp.name) / "env")}
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.return_value.fetchall.return_value = []
        fake_psycopg = mock.MagicMock()
        fake_psycopg.connect.return_value = conn
        seen = {}

        def assess(*a, **k):
            seen["args"] = a
            return "CHECK palace-secret-drawers warn · x · y"

        with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}), \
                mock.patch.object(sd, "daemon_redact_sha", return_value=A), \
                mock.patch.object(sd, "redact_source_sha", return_value=B), \
                mock.patch.object(sd, "daemon_start", return_value=None), \
                mock.patch.object(sd, "assess", side_effect=assess):
            sd.body()
        self.assertEqual(seen["args"][-2], True)  # skew
        self.assertEqual(seen["args"][-1], dt.timedelta(0))  # its age: first sight


if __name__ == "__main__":
    unittest.main()
