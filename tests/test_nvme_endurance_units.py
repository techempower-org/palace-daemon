"""palace-nvme-endurance's units carry the sandbox they claim (review #366 r2).

The runtime proof is install-nvme-endurance.sh's self-check (a transient unit with the check unit's exact
properties: a write outside ReadWritePaths must fail, inside must work), run as root at every install. This file
keeps the properties themselves from drifting.
"""
from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
SYS = _ROOT / "scripts" / "systemd"
sys.path.insert(0, str(_ROOT / "scripts" / "checks"))

import nvme_endurance as ne  # noqa: E402


def props(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z]+)=(.*)$", row)
        if m:
            out.setdefault(m.group(1), []).append(m.group(2))
    return out


class CheckUnit(unittest.TestCase):
    p = props(SYS / "palace-check-nvme-endurance.service.in")

    def test_runs_unprivileged_and_sandboxed(self):
        for key, want in (("User", "@USER@"), ("NoNewPrivileges", "yes"), ("ProtectSystem", "strict"),
                          ("ProtectHome", "read-only"), ("PrivateTmp", "yes"), ("PrivateNetwork", "yes"),
                          ("CapabilityBoundingSet", ""), ("Environment", "PATH=/usr/bin:/bin")):
            with self.subTest(key=key):
                self.assertIn(want, self.p.get(key, []))

    def test_the_only_writable_path_is_the_checks_dir(self):
        self.assertEqual(self.p.get("ReadWritePaths"), ["@HOME@/.local/state/checks"])

    def test_a_catch_up_run_pulls_in_the_producer_first(self):
        # Persistent=true can fire the check at boot: After= alone orders nothing that is not also queued
        self.assertIn("palace-nvme-smart.service", self.p.get("Wants", []))
        self.assertIn("palace-nvme-smart.service", self.p.get("After", []))

    def test_no_sudo_anywhere(self):
        invoke = re.compile(r"sudo\s+-|/usr/bin/sudo|[\"']sudo[\"']")  # an invocation, not a comment saying "no sudo"
        for f in (SYS / "palace-check-nvme-endurance.service.in", SYS / "palace-nvme-smart.service", Path(ne.__file__)):
            self.assertNotRegex(f.read_text(encoding="utf-8"), invoke, f.name)


class ReaderUnit(unittest.TestCase):
    p = props(SYS / "palace-nvme-smart.service")

    def test_reads_only_the_fixed_device(self):
        self.assertEqual(self.p.get("DevicePolicy"), ["closed"])
        self.assertEqual(self.p.get("DeviceAllow"), [f"{ne.DEVICE} r"])
        self.assertIn(f"/usr/sbin/smartctl -j -i -A {ne.DEVICE} ", self.p["ExecStart"][0])
        self.assertIn(str(ne.SOURCE), self.p["ExecStart"][0])

    def test_sandboxed(self):
        for key, want in (("NoNewPrivileges", "yes"), ("ProtectSystem", "strict"), ("ProtectHome", "yes"),
                          ("PrivateTmp", "yes"), ("PrivateNetwork", "yes"),
                          ("CapabilityBoundingSet", "CAP_SYS_ADMIN CAP_SYS_RAWIO"),
                          ("RuntimeDirectory", "palace-nvme-endurance"), ("RuntimeDirectoryMode", "0755")):
            with self.subTest(key=key):
                self.assertIn(want, self.p.get(key, []))


class Installer(unittest.TestCase):
    text = (SYS / "install-nvme-endurance.sh").read_text(encoding="utf-8")

    def test_the_installer_proves_the_sandbox_before_enabling(self):
        self.assertIn("sandbox_selfcheck", self.text)
        self.assertLess(self.text.index("sandbox_selfcheck \""), self.text.index("systemctl enable"))

    def test_user_install_skips_system_checks(self):
        self.assertIn(".service.in", (SYS / "install-checks.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
