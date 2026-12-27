"""``bench-lock.sh status`` reads the part of a hold the daemon reads (Flow 00657d97; CodeRabbit review 6517164726 on
pd#464, architecture 2).

The daemon reads the first 65536 characters of a hold (``bench_lock.held_wings``). Status read the whole file, so a
wings line past that point showed as "writes held" while the daemon treated the hold as mining-only. Each case compares
status with ``held_wings`` itself.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bench_lock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bench-lock.sh"
N = bench_lock._HOLD_READ_MAX


class StatusReadsWhatTheDaemonReads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.hold = self.dir / "lane-a.hold"

    def status(self, **env):
        return subprocess.run(
            ["/bin/bash", str(SCRIPT), "status"],
            env={**os.environ, "PALACE_BENCH_LOCK_PATH": str(self.dir), "PALACE_BENCH_MANAGE_EXTRACTOR": "0", **env},
            capture_output=True, text=True, timeout=30,
        )

    def line(self, **env):
        out = self.status(**env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr, "")
        return next(ln for ln in out.stdout.splitlines() if "hold lane-a" in ln)

    def check(self, data: bytes, wings: list, **env):
        self.hold.write_bytes(data)
        with mock.patch.dict(os.environ, {"PALACE_BENCH_LOCK_PATH": str(self.dir)}):
            self.assertEqual(sorted(bench_lock.held_wings()), sorted(wings), "the case is not what the daemon does")
        m = re.search(r"writes held: (.*)$", self.line(**env))
        self.assertEqual(sorted(m[1].split(", ")) if m else [], sorted(wings))

    def test_a_wings_line_past_the_prefix_is_not_reported(self):
        self.check(b"x" * N + b"\nwings: money\n", [])

    def test_a_wings_line_before_the_end_of_the_prefix_is_reported(self):
        self.check(b"x" * (N - 14) + b"\nwings: money\n" + b"y" * 100, ["money"])

    def test_a_name_the_prefix_cuts_is_reported_as_the_daemon_reads_it(self):
        self.check(b"x" * (N - 11) + b"\nwings: money\n", ["mon"])

    def test_the_prefix_is_characters_not_bytes(self):
        """A cut at 65536 bytes would hide a hold the daemon enforces."""
        self.check("é".encode() * (N - 100) + b"\nwings: money\n", ["money"])

    def test_the_same_in_the_c_locale(self):
        self.check("é".encode() * (N - 100) + b"\nwings: money\n", ["money"], LC_ALL="C")

    def test_bytes_that_are_not_text_and_cr_line_ends(self):
        self.check(b"\xff\xfe\x00 why\r\nWings = Money, sdp_spending\r\n", ["money", "sdp_spending"])

    def test_a_short_hold_is_as_before(self):
        self.check(b"why\nwings: money, other\n", ["money", "other"])
        self.check(b"pause the drain\n", [])

    def test_without_python_status_says_it_did_not_look(self):
        """Never a guess: a hold shown with no wings reads as mining-only."""
        self.hold.write_bytes(b"why\nwings: money\n")
        bindir = self.dir / "bin"
        bindir.mkdir()
        for tool in ("date", "stat", "basename", "id", "sed", "tr", "paste", "rm"):
            (bindir / tool).symlink_to(next(p for d in ("/usr/bin", "/bin") if (p := Path(d, tool)).exists()))
        line = self.line(PATH=str(bindir))
        self.assertIn("wings not read", line)


if __name__ == "__main__":
    unittest.main()
