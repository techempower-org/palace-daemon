"""CHECK palace-secret-drawers judges "since the rules loaded" by the rules the daemon loaded (row fee2d43c).

2026-12-26 04:46: the check failed with 11573 raw runs. The daemon had run a pre-#812 redactor since 12-24 10:13,
while the disk held #812 from 12-25 20:44. The check judges with the disk redactor and took rules_since from the
daemon's start, so every drawer the daemon filed under its older rules read as a writer that skipped redaction.
Now /health names the sha256 of the mempalace.redact source the daemon imported (redact_sha), and the check
compares it with the source it imported itself: equal, rules_since is the daemon's start, as before; different,
the daemon has not loaded the disk rules, so nothing it filed was judged by them (every hit is "older"), and the
line says the daemon runs an older redactor and must be restarted. Unknown (an older daemon, /health down),
the check keeps the daemon's start, as before.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import importlib.util
import io
import json
import sys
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
START = dt.datetime(2026, 12, 24, 18, 13, tzinfo=dt.timezone.utc)
NOW = dt.datetime(2026, 12, 26, 12, 46, tzinfo=dt.timezone.utc)


class RulesSince(unittest.TestCase):
    def test_the_same_rules_keep_the_daemon_start(self):
        self.assertEqual(sd.rules_since_for(START, "a" * 64, "a" * 64), (START, False))

    def test_other_rules_on_disk_make_every_hit_older_and_say_skew(self):
        since, skew = sd.rules_since_for(START, "a" * 64, "b" * 64)
        self.assertTrue(skew)
        # every timed hit is older, a drawer filed while the check scans included (CodeRabbit on 5bbd1b1d)
        during = (NOW + dt.timedelta(minutes=3)).astimezone(dt.timezone(dt.timedelta(hours=-8)))
        self.assertLess(during, since)

    def test_unknown_loaded_rules_keep_the_daemon_start(self):
        self.assertEqual(sd.rules_since_for(START, None, "b" * 64), (START, False))
        self.assertEqual(sd.rules_since_for(START, "a" * 64, None), (START, False))

    def test_an_unknown_start_stays_unknown_when_the_rules_agree(self):
        self.assertEqual(sd.rules_since_for(None, "a" * 64, "a" * 64), (None, False))
        self.assertEqual(sd.rules_since_for(None, None, "b" * 64), (None, False))

    def test_a_known_skew_survives_an_unknown_start(self):
        # systemctl failing must not discard a known mismatch (CodeRabbit on 5bbd1b1d)
        since, skew = sd.rules_since_for(None, "a" * 64, "b" * 64)
        self.assertTrue(skew)
        self.assertLess(NOW, since)

    def test_the_disk_sha_is_the_source_the_check_imported(self):
        mod = mock.MagicMock(__file__=__file__)
        self.assertEqual(sd.redact_source_sha(mod), hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        self.assertIsNone(sd.redact_source_sha(mock.MagicMock(__file__="/nonexistent/redact.py")))


class DaemonSha(unittest.TestCase):
    def _resp(self, payload):
        r = mock.MagicMock()
        r.__enter__.return_value = io.BytesIO(json.dumps(payload).encode())
        return r

    def test_read_from_health(self):
        with mock.patch.object(sd.urllib.request, "urlopen", return_value=self._resp({"redact_sha": "c" * 64})):
            self.assertEqual(sd.daemon_redact_sha(), "c" * 64)

    def test_an_older_daemon_or_a_bad_value_is_unknown(self):
        for payload in ({"status": "ok"}, {"redact_sha": "not a sha"}, {"redact_sha": 5}):
            with mock.patch.object(sd.urllib.request, "urlopen", return_value=self._resp(payload)):
                self.assertIsNone(sd.daemon_redact_sha(), payload)

    def test_a_truncated_health_is_unknown_never_a_crash(self):
        import http.client

        with mock.patch.object(sd.urllib.request, "urlopen", side_effect=http.client.IncompleteRead(b"{")):
            self.assertIsNone(sd.daemon_redact_sha())

    def test_a_degraded_daemon_still_names_its_rules(self):
        # /health answers 503 with its body when the palace cannot open; the sha in it is still the daemon's
        import urllib.error

        body = io.BytesIO(json.dumps({"status": "degraded", "redact_sha": "d" * 64}).encode())
        err = urllib.error.HTTPError("http://x/health", 503, "Service Unavailable", {}, body)
        with mock.patch.object(sd.urllib.request, "urlopen", side_effect=err):
            self.assertEqual(sd.daemon_redact_sha(), "d" * 64)

    def test_another_http_error_is_unknown_even_with_a_sha_in_its_body(self):
        # only /health's own degraded answer (503) names the daemon's rules; a proxy's 502 or a 500 does not
        import urllib.error

        for code in (500, 502, 401):
            body = io.BytesIO(json.dumps({"redact_sha": "e" * 64}).encode())
            err = urllib.error.HTTPError("http://x/health", code, "err", {}, body)
            with mock.patch.object(sd.urllib.request, "urlopen", side_effect=err):
                self.assertIsNone(sd.daemon_redact_sha(), code)

    def test_a_daemon_that_does_not_answer_is_unknown(self):
        with mock.patch.object(sd.urllib.request, "urlopen", side_effect=OSError("refused")):
            self.assertIsNone(sd.daemon_redact_sha())


def _stub(doc):
    return doc.replace("SECRET", "[redacted litellm sha256:00000000]")


class SkewScanners(unittest.TestCase):
    """Under a known skew every hit is older, timed or not (CodeRabbit on c6a58a13): the daemon filed it with
    rules the check does not judge by, whatever its stamp says."""

    def test_the_row_scan_puts_timed_and_untimed_hits_in_older(self):
        rows = [("money", "2026-12-26T12:50:00Z", "a SECRET here"), ("money", None, "another SECRET")]
        raw, older, _u, n = sd.scan_window(rows, _stub, START, skew=True)
        self.assertEqual((raw, older, n), ({}, {("money", "litellm"): 2}, 2))

    def test_without_skew_the_untimed_hit_stays_raw(self):
        rows = [("money", "2026-12-26T12:50:00Z", "a SECRET here"), ("money", None, "another SECRET")]
        raw, older, _u, _n = sd.scan_window(rows, _stub, START)
        self.assertEqual((raw, older), ({("money", "litellm"): 2}, {}))

    def test_the_split_scan_puts_an_untimed_straddle_in_older(self):
        import collections

        rows = [("p1", 0, "money", None, "clean then SEC"), ("p1", 1, "money", None, "RET and clean")]
        for skew, want_raw, want_older in ((True, {}, {("money", "straddle.litellm"): 1}),
                                           (False, {("money", "straddle.litellm"): 1}, {})):
            raw, older = collections.Counter(), collections.Counter()
            sd.scan_split_drawers(iter(rows), _stub, START, raw, older, skew=skew)
            self.assertEqual((dict(raw), dict(older)), (want_raw, want_older), skew)


class HealthBounded(unittest.TestCase):
    """/health is read to at most 64 KiB and within one 10 s deadline (Oracle r2 low, CodeRabbit on c6a58a13)."""

    def _resp(self, raw):
        r = mock.MagicMock()
        r.__enter__.return_value = io.BytesIO(raw)
        return r

    def test_an_oversized_answer_is_unknown(self):
        big = json.dumps({"redact_sha": "c" * 64, "pad": "x" * 70000}).encode()
        with mock.patch.object(sd.urllib.request, "urlopen", return_value=self._resp(big)):
            self.assertIsNone(sd.daemon_redact_sha())

    def test_an_oversized_503_body_is_unknown(self):
        import urllib.error

        big = io.BytesIO(json.dumps({"redact_sha": "d" * 64, "pad": "x" * 70000}).encode())
        err = urllib.error.HTTPError("http://x/health", 503, "Service Unavailable", {}, big)
        with mock.patch.object(sd.urllib.request, "urlopen", side_effect=err):
            self.assertIsNone(sd.daemon_redact_sha())

    def test_a_slow_drip_past_the_deadline_is_unknown(self):
        body = json.dumps({"status": "ok", "redact_sha": "c" * 64}).encode()

        class Drip:
            """A complete, valid answer that arrives one byte per clock tick (each read a second later)."""

            def __init__(self):
                self.left = body

            def read(self, n=-1):
                if n is None or n < 0:  # an unbounded read waits for all of it, however long it drips
                    out, self.left = self.left, b""
                    return out
                out, self.left = self.left[:1], self.left[1:]
                return out

        r = mock.MagicMock()
        r.__enter__.return_value = Drip()
        clock = iter(range(10_000))
        with mock.patch.object(sd.urllib.request, "urlopen", return_value=r), mock.patch.object(
            sd.time, "monotonic", side_effect=lambda: float(next(clock))
        ):
            self.assertIsNone(sd.daemon_redact_sha())

    def test_a_normal_answer_still_reads(self):
        ok = json.dumps({"status": "ok", "redact_sha": "c" * 64}).encode()
        with mock.patch.object(sd.urllib.request, "urlopen", return_value=self._resp(ok)):
            self.assertEqual(sd.daemon_redact_sha(), "c" * 64)


class SkewLine(unittest.TestCase):
    def test_skew_warns_with_the_restart_and_never_fails(self):
        older = {("money", "code"): 7}
        out = sd.assess([], {}, older, 0, 10, NOW, skew=True)
        self.assertTrue(out.startswith("CHECK palace-secret-drawers warn"), out)
        self.assertIn("palace-daemon runs an older redactor than the disk", out)
        self.assertIn("restart palace-daemon", out)

    def test_a_failing_line_under_skew_still_says_it_and_the_restart(self):
        # the scanners put no hit in raw under skew (SkewScanners); should assess ever see one, the failing line
        # still carries the skew and the restart (CodeRabbit on 5bbd1b1d)
        out = sd.assess([], {("money", "code"): 1}, {}, 0, 10, NOW, skew=True)
        self.assertTrue(out.startswith("CHECK palace-secret-drawers fail"), out)
        self.assertIn("palace-daemon runs an older redactor than the disk", out)
        self.assertIn("restart palace-daemon", out)

    def test_a_failing_line_without_skew_reads_as_before(self):
        out = sd.assess([], {("money", "code"): 1}, {}, 0, 10, NOW)
        self.assertNotIn("older redactor", out)
        self.assertNotIn("restart palace-daemon", out)

    def test_skew_alone_is_a_warn(self):
        out = sd.assess([], {}, {}, 0, 10, NOW, skew=True)
        self.assertTrue(out.startswith("CHECK palace-secret-drawers warn"), out)

    def test_no_skew_reads_as_before(self):
        self.assertTrue(sd.assess([], {}, {}, 0, 10, NOW).startswith("CHECK palace-secret-drawers ok"))


class HealthNamesTheLoadedRedactor(unittest.TestCase):
    def test_health_carries_the_sha_of_the_imported_redact_source(self):
        sys.path.insert(0, str(ROOT))
        from mempalace import redact

        import main

        want = hashlib.sha256(Path(redact.__file__).read_bytes()).hexdigest()
        self.assertEqual(main._REDACT_SHA, want)
        with mock.patch.object(main._mp, "handle_request", return_value={"result": {}}), mock.patch.object(
            main._mp, "_get_collection", return_value=object()
        ), mock.patch.object(main, "_crash_loop_state", return_value={}), mock.patch.object(
            main, "_db_errors_summary", return_value={}
        ), mock.patch.object(main, "_memcg_snapshot", return_value=None):
            body = asyncio.run(main.health())
        self.assertEqual(body["redact_sha"], want)


if __name__ == "__main__":
    unittest.main()
