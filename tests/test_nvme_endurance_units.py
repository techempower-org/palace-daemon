"""palace-nvme-endurance's units carry the sandbox they claim (review #366 r2).

The runtime proof is install-system-checks.sh's self-check (a transient unit with the check unit's exact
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


# Every property that confines each unit, with its exact value (review #366 r3 note 3): removing or weakening any
# one line in the unit turns its subtest red.
CHECK_SANDBOX = {
    "User": ["@USER@"],
    "Environment": ["PATH=/usr/bin:/bin", "HOME=@HOME@"],
    "UMask": ["0077"],
    "LimitCORE": ["0"],
    "NoNewPrivileges": ["yes"],
    "ProtectSystem": ["strict"],
    "ProtectHome": ["read-only"],
    "PrivateTmp": ["yes"],
    "PrivateNetwork": ["yes"],
    "ProtectKernelTunables": ["yes"],
    "ProtectKernelModules": ["yes"],
    "ProtectControlGroups": ["yes"],
    "CapabilityBoundingSet": [""],
    "ReadWritePaths": ["@HOME@/.local/state/checks"],  # the only writable path
}
READER_SANDBOX = {
    "RuntimeDirectory": ["palace-nvme-endurance"],
    "RuntimeDirectoryMode": ["0755"],
    "RuntimeDirectoryPreserve": ["yes"],
    "UMask": ["0022"],
    "NoNewPrivileges": ["yes"],
    "ProtectSystem": ["strict"],
    "ProtectHome": ["yes"],
    "PrivateTmp": ["yes"],
    "PrivateNetwork": ["yes"],
    "CapabilityBoundingSet": ["CAP_SYS_ADMIN CAP_SYS_RAWIO"],
    "DevicePolicy": ["closed"],
    "DeviceAllow": [f"{ne.DEVICE} r"],
    "ProtectKernelTunables": ["yes"],
    "ProtectKernelModules": ["yes"],
    "ProtectControlGroups": ["yes"],
    "RestrictAddressFamilies": ["AF_UNIX"],
    "LockPersonality": ["yes"],
    "MemoryDenyWriteExecute": ["yes"],
    "SystemCallArchitectures": ["native"],
}
# What the installer's self-check hands to its transient unit: everything in CHECK_SANDBOX (Environment confines no
# write, but the vault probe of tests/test_check_system_units.py needs it).
SELFCHECK_KEYS = set(CHECK_SANDBOX) | {"EnvironmentFile", "ReadOnlyPaths"}  # the needle probe needs a check's EnvironmentFile


class CheckUnit(unittest.TestCase):
    p = props(SYS / "palace-check-nvme-endurance.service.in")

    def test_every_sandbox_property_is_present_exactly(self):
        for key, want in CHECK_SANDBOX.items():
            with self.subTest(key=key):
                self.assertEqual(self.p.get(key), want)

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

    def test_every_sandbox_property_is_present_exactly(self):
        for key, want in READER_SANDBOX.items():
            with self.subTest(key=key):
                self.assertEqual(self.p.get(key), want)


class Installer(unittest.TestCase):
    # install-nvme-endurance.sh is kept as a one-line shim onto the system-check installer (Flow 971f6aa7)
    text = (SYS / "install-system-checks.sh").read_text(encoding="utf-8")

    def test_the_installer_proves_the_sandbox_before_enabling(self):
        self.assertIn("sandbox_selfcheck", self.text)
        self.assertLess(self.text.index("sandbox_selfcheck \""), self.text.index("systemctl enable"))
        self.assertIn('sandbox_selfcheck "$work/palace-check-$n.service" "$n" || exit 1', self.text)  # stops the install
        self.assertIn('install-system-checks.sh" nvme-endurance', (SYS / "install-nvme-endurance.sh").read_text())

    def test_the_installer_installs_the_producer_with_the_check(self):
        self.assertIn('"$here/palace-nvme-smart.service" "$here/palace-nvme-smart.timer"', self.text)
        self.assertIn("systemctl enable --now palace-nvme-smart.timer", self.text)

    def test_the_self_check_probes_with_every_confining_property(self):
        # the transient unit gets the rendered unit's own lines, picked by this key list (review #366 r3 note 3)
        m = re.search(r"grep -E '\^\(([A-Za-z|]+)\)='", self.text)
        self.assertIsNotNone(m, "sandbox_props key list not found")
        self.assertEqual(set(m.group(1).split("|")), SELFCHECK_KEYS)

    def test_user_install_skips_system_checks(self):
        self.assertIn(".service.in", (SYS / "install-checks.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
