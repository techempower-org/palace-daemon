"""CHECK palace-nvme-endurance: parse, rate and verdict on fictional health logs (Flow 02bdcda0)."""
from __future__ import annotations

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "scripts", "checks"))

import nvme_endurance as ne  # noqa: E402

DAY = 86400.0
TB = 1_000_000_000_000


def _doc(**over):
    log = {"critical_warning": 0, "available_spare": 100, "available_spare_threshold": 10, "percentage_used": 50,
           "data_units_written": 200_000_000, "media_errors": 0, "power_on_hours": 1000}
    log.update(over)
    return {"model_name": "EXAMPLE NVMe 256GB", "nvme_smart_health_information_log": log}


def _units(tb):
    return int(tb * TB / ne.UNIT_BYTES)


class Parse(unittest.TestCase):
    def test_fields(self):
        h = ne.parse(_doc())
        self.assertEqual((h["percentage_used"], h["model"]), (50, "EXAMPLE NVMe 256GB"))

    def test_a_missing_or_bad_field_is_an_error_not_a_zero(self):
        for bad in ({"percentage_used": None}, {"data_units_written": -1}, {"critical_warning": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ne.parse(_doc(**bad))
        with self.assertRaises(ValueError):
            ne.parse({"model_name": "x"})

    def test_the_model_is_sanitised(self):
        self.assertEqual(ne.parse({**_doc(), "model_name": "A;rm -rf /\nB"})["model"], "Arm -rf /B")


def _report(code=0, device="/dev/nvme0", model="KINGSTON SNV3S1000G", msgs=None, **health):
    doc = _doc(**health)
    doc["model_name"] = model
    doc["device"] = {"name": device, "type": "nvme"}
    doc["smartctl"] = {"exit_status": code}
    if msgs:
        doc["smartctl"]["messages"] = [{"string": m, "severity": "error"} for m in msgs]
    return doc


class Identity(unittest.TestCase):
    """review #366 r1 (1) and (2): a non-zero smartctl exit, or a report for another device or drive, fails closed."""

    def test_a_clean_report_for_the_fixed_device_passes(self):
        ne.identity(_report())

    def test_a_non_zero_exit_fails_whatever_the_json_says(self):
        with self.assertRaisesRegex(ValueError, r"smartctl exited 4: Read NVMe Identify Controller failed"):
            ne.identity(_report(code=4, msgs=["Read NVMe Identify Controller failed"]))
        with self.assertRaisesRegex(ValueError, "exit status missing"):
            ne.identity({k: v for k, v in _report().items() if k != "smartctl"})

    def test_another_device_or_drive_fails(self):
        with self.assertRaisesRegex(ValueError, "not /dev/nvme0"):
            ne.identity(_report(device="/dev/nvme1"))
        with self.assertRaisesRegex(ValueError, "update MODEL"):
            ne.identity(_report(model="SOME NEW DRIVE 1TB"))
        with self.assertRaisesRegex(ValueError, "update MODEL"):   # the drive replaced on 2026-12-04
            ne.identity(_report(model="KXG50ZNV256G NVMe TOSHIBA 256GB"))

    def test_the_device_is_fixed_in_the_script(self):
        self.assertEqual(ne.DEVICE, "/dev/nvme0")
        self.assertNotIn("NVME_ENDURANCE_DEVICE", open(ne.__file__, encoding="utf-8").read())


class ReadReport(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.path = __import__("pathlib").Path(self.tmp.name) / "smart.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, doc, age_s=0):
        import json
        self.path.write_text(json.dumps(doc) if not isinstance(doc, str) else doc)
        t = __import__("time").time() - age_s
        os.utime(self.path, (t, t))

    def test_missing_unparsable_and_stale_fail(self):
        now = __import__("time").time()
        with self.assertRaisesRegex(ValueError, "has not run"):
            ne.read_report(self.path, now)
        self._write("{not json")
        with self.assertRaisesRegex(ValueError, "unreadable"):
            ne.read_report(self.path, now)
        self._write(_report(), age_s=3 * 3600)
        with self.assertRaisesRegex(ValueError, "h old"):
            ne.read_report(self.path, now)

    def test_a_fresh_clean_report_reads(self):
        self._write(_report(percentage_used=94))
        self.assertEqual(ne.parse(ne.read_report(self.path, __import__("time").time()))["percentage_used"], 94)


class Epoch(unittest.TestCase):
    """review #366 r1 (4): a counter reset starts a new epoch; samples from before it are never reused."""

    def test_the_reviewers_sequence(self):
        # 90, then 100, a reset to 10, now 95: the old 90 must not be the base (it would understate the writes)
        # (timed so the pre-reset 90 sits exactly 24 h back: a per-sample filter picks it, an epoch cannot)
        now = 100 * DAY
        hist = [{"t": now - 24 * 3600, "units": 90}, {"t": now - 20 * 3600, "units": 100},
                {"t": now - 10 * 3600, "units": 10}]
        per_day, span = ne.rate(hist, now, 95)
        self.assertAlmostEqual(span, 10)
        self.assertAlmostEqual(per_day, (95 - 10) * ne.UNIT_BYTES / (10 / 24))
        self.assertEqual([s["units"] for s in ne.epoch(hist, 95)], [10])

    def test_a_reading_below_the_newest_sample_is_a_new_epoch_with_no_rate(self):
        now = 100 * DAY
        hist = [{"t": now - 24 * 3600, "units": 500}]
        self.assertEqual(ne.epoch(hist, 20), [])
        self.assertEqual(ne.rate(hist, now, 20), (None, 0.0))

    def test_out_of_order_history_is_ordered_by_time(self):
        now = 100 * DAY
        hist = [{"t": now - 10 * 3600, "units": 200}, {"t": now - 30 * 3600, "units": 100}]
        self.assertEqual([s["units"] for s in ne.epoch(hist, 250)], [100, 200])


class Rate(unittest.TestCase):
    def test_against_the_sample_nearest_24h(self):
        now = 100 * DAY
        hist = [{"t": now - 30 * 3600, "units": _units(9.0)}, {"t": now - 24 * 3600, "units": _units(9.7)},
                {"t": now - 7 * 3600, "units": _units(9.9)}]
        per_day, span = ne.rate(hist, now, _units(10.0))
        self.assertAlmostEqual(per_day / 1e9, 300, delta=1)
        self.assertAlmostEqual(span, 24)

    def test_no_rate_before_min_span(self):
        now = 100 * DAY
        self.assertEqual(ne.rate([{"t": now - 3600, "units": 1}], now, 2), (None, 0.0))
        self.assertEqual(ne.rate([], now, 2), (None, 0.0))

    def test_a_sample_ahead_of_now_is_ignored(self):
        now = 100 * DAY  # another drive, or a reset: its counter is above today's
        self.assertEqual(ne.rate([{"t": now - DAY, "units": 999}], now, 10), (None, 0.0))


class Assess(unittest.TestCase):
    def test_the_measured_drive_reads_fail_on_its_warning_bit(self):
        # 2026-11-29: 94% used, 198 TB written, critical_warning 4, ~300 GB/day
        h = ne.parse(_doc(percentage_used=94, data_units_written=387_381_295, critical_warning=4))
        state, fact = ne.assess(h, 300e9, 24)
        self.assertEqual(state, "fail")
        self.assertIn("critical_warning 4 (reliability degraded)", fact)
        self.assertIn("94% of rated endurance used", fact)
        self.assertIn("~42 days", fact)   # (198.3/0.94 - 198.3) TB / 0.3 TB/day

    def test_thresholds(self):
        cases = [
            (dict(percentage_used=97), 1e9, "fail"),
            (dict(percentage_used=10), 1.0 * TB, "fail"),
            (dict(percentage_used=80), 1e9, "warn"),
            (dict(percentage_used=10, data_units_written=_units(10)), 1e9, "ok"),
        ]
        for over, per_day, want in cases:
            with self.subTest(over=over):
                self.assertEqual(ne.assess(ne.parse(_doc(**over)), per_day, 24)[0], want)
        # few days left warns: 50% used at 10 TB written → 10 TB left; at 0.1 TB/day = 100 days < 180
        self.assertEqual(ne.assess(ne.parse(_doc(percentage_used=50, data_units_written=_units(10))), 0.1 * TB, 24)[0], "warn")

    def test_no_rate_yet_is_warn_and_says_pending(self):
        state, fact = ne.assess(ne.parse(_doc(percentage_used=10)), None, 0)
        self.assertEqual(state, "warn")
        self.assertIn("rate: pending", fact)
        self.assertIn("days left: pending", fact)

    def test_every_warning_bit_is_named(self):
        self.assertEqual(ne.crit_names(0b11111), list(ne.CRIT_BITS))
        self.assertEqual(ne.crit_names(0x40), ["bits 0x40"])


if __name__ == "__main__":
    unittest.main()
