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
        self.assertEqual(ne.parse({**_doc(), "model_name": "A;rm -rf /\nB"})["model"], "Arm -rf B")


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
