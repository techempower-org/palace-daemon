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


class RawServer:
    """Answers one request with ``segments``: (bytes, gap) pairs, each byte of a segment sent ``gap`` s after the
    one before (gap 0 = all at once). For a drip in the status line, the headers or the chunked framing."""

    def __init__(self, segments):
        self.segments = segments
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.stop = False
        threading.Thread(target=self._serve, daemon=True).start()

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
            for data, gap in self.segments:
                if gap == 0:
                    conn.sendall(data)
                    continue
                for i in range(len(data)):
                    if self.stop:
                        return
                    time.sleep(gap)
                    conn.sendall(data[i : i + 1])
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop = True
        self.sock.close()


_OK = b'{"redact_sha": "' + b"a" * 64 + b'"}'
_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
_CHUNKED = _HEAD + b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
_BODY = b"%x\r\n" % len(_OK) + _OK + b"\r\n"


class WholeExchangeHoldsTheDeadline(unittest.TestCase):
    """Oracle r1 on #466 (M1): the deadline covered only the body; the status line, the headers and the chunked
    framing were bounded only by the per-recv socket timeout, so a drip in any of them held the check 6 s past a
    1.5 s deadline (and a server dripping forever would hold it until systemd killed the unit)."""

    DEADLINE = 1.5
    CASES = {
        "status line": [(b"HTTP/1.1 200 OK", 0.4), (b"\r\nContent-Length: %d\r\n\r\n" % len(_OK) + _OK, 0)],
        "headers": [(_HEAD, 0), (b"X-Pad: aaaaaaaaaaaaaa", 0.4),
                    (b"\r\nContent-Length: %d\r\n\r\n" % len(_OK) + _OK, 0)],
        "chunk-size line": [(_CHUNKED, 0), (b"0000000000000" + b"%x" % len(_OK), 0.4),
                            (b"\r\n" + _OK + b"\r\n0\r\n\r\n", 0)],
        "chunked trailer": [(_CHUNKED + _BODY + b"0\r\n", 0), (b"X-Trailer: aaaaaaaaaa", 0.4), (b"\r\n\r\n", 0)],
    }

    def _run(self, segments):
        server = RawServer(segments)
        self.addCleanup(server.close)
        env = {"PALACE_DAEMON_URL": f"http://127.0.0.1:{server.port}"}
        with mock.patch.dict(os.environ, env), mock.patch.object(sd, "_HEALTH_DEADLINE_S", self.DEADLINE):
            started = time.monotonic()
            got = sd.daemon_redact_sha()
            return got, time.monotonic() - started

    def test_a_drip_anywhere_in_the_exchange_ends_at_the_deadline(self):
        for name, segments in self.CASES.items():
            with self.subTest(drip=name):
                got, took = self._run(segments)
                self.assertIsNone(got)
                self.assertLess(took, self.DEADLINE + 1.0, f"{name}: the deadline was {self.DEADLINE} s; held {took:.1f} s")

    def test_each_framing_reads_when_it_does_not_drip(self):
        quick = {
            "plain": [(_HEAD + b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(_OK) + _OK, 0)],
            "chunked": [(_CHUNKED + _BODY + b"0\r\n\r\n", 0)],
        }
        for name, segments in quick.items():
            with self.subTest(framing=name):
                got, took = self._run(segments)
                self.assertEqual(got, "a" * 64)
                self.assertLess(took, 1.0)

    def test_the_socket_timeout_shrinks_to_the_time_left(self):
        # L1: one recv must not be allowed a whole fresh timeout
        seen = []
        real = sd.urllib.request.urlopen

        def spy(url, timeout=None, **kw):
            seen.append(timeout)
            return real(url, timeout=timeout, **kw)

        server = RawServer([(_HEAD + b"Content-Length: %d\r\n\r\n" % len(_OK) + _OK, 0)])
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {"PALACE_DAEMON_URL": f"http://127.0.0.1:{server.port}"}), \
                mock.patch.object(sd.urllib.request, "urlopen", side_effect=spy):
            sd.daemon_redact_sha()
        self.assertEqual(len(seen), 1)
        self.assertLess(seen[0], sd._HEALTH_DEADLINE_S)  # the time left, never a whole fresh timeout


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


class SkewStateEdges(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "skew.json"

    def test_an_unknown_sha_leaves_the_state_alone(self):
        # Oracle r1 on #466 (L2): one flaky /health read must not restart a long skew's clock
        sd.skew_age(self.state, A, B, NOW)
        self.assertIsNone(sd.skew_age(self.state, None, B, NOW + dt.timedelta(hours=3)))
        self.assertIsNone(sd.skew_age(self.state, A, None, NOW + dt.timedelta(hours=4)))
        self.assertTrue(self.state.exists())
        self.assertEqual(sd.skew_age(self.state, A, B, NOW + dt.timedelta(hours=7)), dt.timedelta(hours=7))

    def test_each_write_uses_its_own_temp_name(self):
        # L6: overlapping runs must not share one fixed .tmp name
        names = []
        real = os.replace

        def spy(src, dst):
            names.append(str(src))
            return real(src, dst)

        with mock.patch.object(sd.os, "replace", side_effect=spy):
            sd.skew_age(self.state, A, B, NOW)
            sd.skew_age(self.state, A, "c" * 64, NOW)
        self.assertEqual(len(names), 2)
        self.assertNotEqual(names[0], names[1])
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir()], ["skew.json"])

    def test_the_docs_say_the_fail_comes_at_the_first_run_after_the_limit(self):
        doc = (ROOT / "docs" / "CHECKS.md").read_text(encoding="utf-8")
        self.assertIn("first run after 6 h", doc)


class RealBugsSurface(unittest.TestCase):
    def test_a_bug_in_the_read_is_raised_not_reported_as_unknown(self):
        # Oracle r2 on #466: the worker caught bare Exception, so a TypeError read as "unknown sha" (no skew)
        server = RawServer([(_HEAD + b"Content-Length: %d\r\n\r\n" % len(_OK) + _OK, 0)])
        self.addCleanup(server.close)
        with mock.patch.dict(os.environ, {"PALACE_DAEMON_URL": f"http://127.0.0.1:{server.port}"}), \
                mock.patch.object(sd, "_read_bounded", side_effect=TypeError("bug")):
            with self.assertRaises(TypeError):
                sd.daemon_redact_sha()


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
        self.assertIn("skew for over 6 h", out)  # why it failed (L4)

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
