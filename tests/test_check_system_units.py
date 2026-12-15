"""The palace checks that run as SYSTEM units carry the sandbox they claim, and the installer proves it first.

Flow 971f6aa7 (realmwatch CHECK user-unit-sandbox): on the palace host kernel.apparmor_restrict_unprivileged_userns=1
stops a user manager from building namespaces, so six palace-check user units' ProtectSystem=, ReadWritePaths= and
PrivateTmp= did nothing. Five ask only the system manager and became system units run as the checks owner (the #366
pattern: .service.in rendered at install); dream-night asks the user manager and stays a user unit without the void
lines. The runtime proof is install-system-checks.sh's self-check, run as root at every install; this file keeps the
properties from drifting and runs the installer against stubs to pin the order of its steps.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
SYS = _ROOT / "scripts" / "systemd"
CHECKS = _ROOT / "scripts" / "checks"
INSTALLER = SYS / "install-system-checks.sh"

MIGRATED = ("palace-backup", "palace-backup-integrity", "palace-secrets", "secret-drawers", "unit-drift")
PY = "@HOME@/.local/share/palace-daemon/venv/bin/python @HOME@/Projects/palace-daemon/scripts/checks/"
VAULT_RW = '"-@HOME@/.config/Bitwarden CLI" -/run/user/@UID@'


def props(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z]+)=(.*)$", row)
        if m:
            out.setdefault(m.group(1), []).append(m.group(2))
    return out


# Every property each of the five carries, with its exact value: removing or weakening one line turns its subtest red.
COMMON = {
    "Type": ["oneshot"],
    "User": ["@USER@"],
    "Environment": ["PATH=@HOME@/.local/bin:/usr/local/bin:/usr/bin:/bin", "HOME=@HOME@"],
    "EnvironmentFile": ["@HOME@/.config/palace-checks/env"],
    "IOSchedulingClass": ["idle"],
    "UMask": ["0077"],
    "LimitCORE": ["0"],
    "NoNewPrivileges": ["yes"],
    "ProtectSystem": ["strict"],
    "ProtectHome": ["read-only"],
    "PrivateTmp": ["yes"],
    "ProtectKernelTunables": ["yes"],
    "ProtectKernelModules": ["yes"],
    "ProtectControlGroups": ["yes"],
    "CapabilityBoundingSet": [""],
    # no PrivateNetwork: palace-secrets and secret-drawers reach the database (and the daemon) over the network
    "PrivateNetwork": None,
}
PER_UNIT = {
    "palace-backup": {"ExecStart": [PY + "palace_backup.py"], "Nice": ["15"], "TimeoutStartSec": ["5min"],
                      "ReadWritePaths": ["@HOME@/.local/state/checks"]},
    "palace-backup-integrity": {"ExecStart": [PY + "palace_backup.py --integrity"], "Nice": ["15"],
                                "TimeoutStartSec": ["60min"], "ReadWritePaths": ["@HOME@/.local/state/checks"]},
    "palace-secrets": {"ExecStart": [PY + "palace_secrets.py"], "ExecStopPost": [PY + "palace_secrets.py --stopped"],
                       "Nice": ["10"], "TimeoutStartSec": ["120min"],
                       "ReadWritePaths": ["@HOME@/.local/state/checks @HOME@/.local/state/palace-secrets " + VAULT_RW]},
    "secret-drawers": {"ExecStart": [PY + "secret_drawers.py"], "Nice": ["10"], "TimeoutStartSec": ["15min"],
                       "ReadWritePaths": ["@HOME@/.local/state/checks " + VAULT_RW]},
    "unit-drift": {"ExecStart": [PY + "unit_drift.py"], "Nice": ["15"], "TimeoutStartSec": ["2min"],
                   "ReadWritePaths": ["@HOME@/.local/state/checks"]},
}
# The timers keep the cadence they had as user timers (OnCalendar, RandomizedDelaySec, Persistent).
TIMERS = {
    "palace-backup": ("*-*-* 03:10", "5min"),
    "palace-backup-integrity": ("Sun *-*-* 03:40", "10min"),
    "palace-secrets": ("*-*-* 06:55:00", "60"),
    "secret-drawers": ("*-*-* 04:35:00", "60"),
    "unit-drift": ("*-*-* 07:05", "5min"),
}
# Keys that need a mount or other namespace: a user manager on this host cannot build one, so in a user unit they
# are silently skipped.
NAMESPACE_KEYS = re.compile(
    r"^(Protect[A-Za-z]*|Private[A-Za-z]*|ReadWritePaths|ReadOnlyPaths|InaccessiblePaths|ExecPaths|NoExecPaths|"
    r"TemporaryFileSystem|BindPaths|BindReadOnlyPaths|RootDirectory|RootImage|RestrictNamespaces|MountAPIVFS)=",
    re.M,
)
# The installer's self-check hands these lines to its transient unit (everything that confines, and the environment
# the vault probe needs).
SELFCHECK_KEYS = {
    "User", "Environment", "UMask", "LimitCORE", "NoNewPrivileges", "ProtectSystem", "ProtectHome", "PrivateTmp",
    "PrivateNetwork", "ProtectKernelTunables", "ProtectKernelModules", "ProtectControlGroups", "CapabilityBoundingSet",
    "ReadWritePaths",
}


class SystemUnits(unittest.TestCase):
    def test_the_five_are_system_templates_and_nothing_else_moved(self):
        templates = sorted(p.name.removeprefix("palace-check-").removesuffix(".service.in")
                           for p in SYS.glob("palace-check-*.service.in"))
        self.assertEqual(templates, sorted((*MIGRATED, "nvme-endurance")))
        for n in MIGRATED:
            with self.subTest(check=n):
                self.assertFalse((SYS / f"palace-check-{n}.service").exists(), "a user-unit copy is still here")

    def test_every_property_is_present_exactly(self):
        for n in MIGRATED:
            p = props(SYS / f"palace-check-{n}.service.in")
            for key, want in {**COMMON, **PER_UNIT[n]}.items():
                with self.subTest(check=n, key=key):
                    self.assertEqual(p.get(key), want)

    def test_no_systemd_specifier_in_a_system_template(self):
        # %h in a system unit is the system manager's home (/root), not the checks owner's: every path is @HOME@
        for f in SYS.glob("*.service.in"):
            body = "\n".join(r for r in f.read_text(encoding="utf-8").splitlines() if not r.startswith("#"))
            with self.subTest(unit=f.name):
                self.assertNotRegex(body, r"%[A-Za-z]")
                self.assertEqual(set(re.findall(r"@([A-Z]+)@", body)) - {"USER", "HOME", "UID"}, set())

    def test_the_timers_keep_their_cadence(self):
        for n, (cal, delay) in TIMERS.items():
            p = props(SYS / f"palace-check-{n}.timer")
            with self.subTest(check=n):
                self.assertEqual(p.get("OnCalendar"), [cal])
                self.assertEqual(p.get("RandomizedDelaySec"), [delay])
                self.assertEqual(p.get("Persistent"), ["true"])
                self.assertEqual(p.get("WantedBy"), ["timers.target"])

    def test_the_five_ask_only_the_system_manager(self):
        # a system unit cannot reach the user manager: a `systemctl --user` call here would read "not loaded"
        scripts = {"palace-backup": "palace_backup.py", "palace-backup-integrity": "palace_backup.py",
                   "palace-secrets": "palace_secrets.py", "secret-drawers": "secret_drawers.py",
                   "unit-drift": "unit_drift.py"}
        for n, s in scripts.items():
            with self.subTest(check=n):
                self.assertNotRegex((CHECKS / s).read_text(encoding="utf-8"), r"[\"']--user[\"']")
                self.assertIn(s, PER_UNIT[n]["ExecStart"][0])

    def test_only_the_vault_checks_may_write_the_vault_cli_paths(self):
        # mempalace.redact loads the needles through the vault CLI: only the checks that import it get its paths
        for n in MIGRATED:
            rw = PER_UNIT[n]["ReadWritePaths"][0]
            uses_redact = n in ("palace-secrets", "secret-drawers")
            with self.subTest(check=n):
                self.assertEqual("Bitwarden CLI" in rw, uses_redact)
                self.assertEqual("/run/user/@UID@" in rw, uses_redact)
        for s in ("palace_secrets.py", "secret_drawers.py"):
            self.assertIn("from mempalace", (CHECKS / s).read_text(encoding="utf-8"))


class UserUnits(unittest.TestCase):
    def test_no_user_unit_carries_a_namespace_line(self):
        # every plain .service but the root producer is a user unit (install-checks.sh); none may claim a sandbox
        # its manager cannot build
        for f in SYS.glob("*.service"):
            if f.name == "palace-nvme-smart.service":  # a root system unit, installed by install-system-checks.sh
                continue
            with self.subTest(unit=f.name):
                self.assertIsNone(NAMESPACE_KEYS.search(f.read_text(encoding="utf-8")))
        self.assertIn("palace-nvme-smart.service", INSTALLER.read_text(encoding="utf-8"))

    def test_dream_night_stays_a_user_unit_with_what_works_without_namespaces(self):
        p = props(SYS / "palace-check-dream-night.service")
        for key, want in {"NoNewPrivileges": ["yes"], "UMask": ["0077"], "LimitCORE": ["0"]}.items():
            with self.subTest(key=key):
                self.assertEqual(p.get(key), want)
        self.assertNotIn("User", p)
        # why it stays: it asks the user manager
        self.assertRegex((CHECKS / "dream_night.py").read_text(encoding="utf-8"), r"\"systemctl\",\s*\"--user\"")


class InstallerText(unittest.TestCase):
    text = INSTALLER.read_text(encoding="utf-8")

    def test_the_self_check_probes_with_every_confining_property(self):
        m = re.search(r"grep -E '\^\(([A-Za-z|]+)\)='", self.text)
        self.assertIsNotNone(m, "sandbox_props key list not found")
        self.assertEqual(set(m.group(1).split("|")), SELFCHECK_KEYS)
        for n in MIGRATED:
            # every key a unit sets that confines it is in the list
            confining = {k for k in props(SYS / f"palace-check-{n}.service.in") if NAMESPACE_KEYS.match(k + "=")}
            with self.subTest(check=n):
                self.assertLessEqual(confining, SELFCHECK_KEYS)

    def test_the_user_installer_skips_every_system_check(self):
        self.assertIn(".service.in", (SYS / "install-checks.sh").read_text(encoding="utf-8"))

    def test_the_nvme_installer_is_this_one(self):
        self.assertIn("install-system-checks.sh\" nvme-endurance", (SYS / "install-nvme-endurance.sh").read_text())


# --- the installer, run against stubs -------------------------------------------------------------------------------

STUBS = {
    # root unless asked about the account
    "id": """
        case "$*" in
          "-u") echo "${STUB_UID0:-0}" ;;
          "-u tester") echo 4242 ;;
          "-gn tester") echo testers ;;
          *) exit 1 ;;
        esac""",
    "getent": 'echo "tester:x:4242:4242::$STUB_HOME:/bin/bash"',
    # install: log; make dirs only under the fake home; never write outside it
    "install": """
        echo "install $*" >> "$STUB_LOG"
        if [ "$1" = -d ]; then for a; do case "$a" in "$STUB_HOME"/*) mkdir -p "$a" ;; esac; done; fi""",
    "systemctl": 'echo "systemctl $*" >> "$STUB_LOG"',
    "sha256sum": 'echo "0000000000000000  $1"',
    # an emulated sandbox: -p ReadWritePaths= decides which of the probe files a write reaches (STUB_SANDBOX=leak
    # lets every write through); the vault probe touches its marker when STUB_VAULT=ok
    "systemd-run": r"""
        echo "systemd-run $*" >> "$STUB_LOG"
        rw=""
        while [ $# -gt 0 ]; do
          case "$1" in
            -p) case "$2" in ReadWritePaths=*) rw="${2#ReadWritePaths=}" ;; esac; shift 2 ;;
            --*) shift ;;
            *) break ;;
          esac
        done
        printf '%s\n' "$rw" | xargs -n1 printf '%s\n' | sed 's/^-//' > "$STUB_DIR/rw"
        # /bin/sh -c SCRIPT sh ARGS...
        shift 4
        case "$1" in
          */python) [ "${STUB_VAULT:-ok}" = ok ] && touch "$2"; exit 0 ;;
        esac
        for f; do
          d="$(dirname "$f")"
          if [ "${STUB_SANDBOX:-ok}" = leak ] || grep -qxF "$d" "$STUB_DIR/rw"; then
            [ "${STUB_SANDBOX:-ok}" = nowrite ] && grep -qF "palace-secrets" <<<"$d" && continue
            touch "$f" 2>/dev/null
          fi
        done
        exit 0""",
}


class InstallerRun(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            f = self.bin / name
            f.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body).strip() + "\n")
            f.chmod(0o755)
        for d in (".local/state/checks", ".config/Bitwarden CLI", ".config/systemd/user/timers.target.wants"):
            (self.home / d).mkdir(parents=True)
        self.run_dir = self.tmp / "run"  # stands in for /run/user/<uid>: the template's path is not under the fake home
        # user-unit copies left by install-checks.sh: the five, and one check that stays a user unit
        user = self.home / ".config/systemd/user"
        for n in (*MIGRATED, "gs-auth"):
            (user / f"palace-check-{n}.service").write_text("x\n")
            (user / f"palace-check-{n}.timer").write_text("x\n")
            (user / "timers.target.wants" / f"palace-check-{n}.timer").symlink_to(user / f"palace-check-{n}.timer")
        self.log = self.tmp / "log"
        self.log.write_text("")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_installer(self, *names, **env):
        e = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "SUDO_USER": "tester",
            "STUB_HOME": str(self.home),
            "STUB_LOG": str(self.log),
            "STUB_DIR": str(self.tmp),
            "TMPDIR": str(self.tmp),
            **env,
        }
        return subprocess.run(["bash", str(INSTALLER), *names], env=e, capture_output=True, text=True, timeout=60)

    def lines(self):
        return self.log.read_text().splitlines()

    def test_the_whole_run_probes_then_installs_then_enables_then_retires_the_user_copies(self):
        r = self.run_installer(*MIGRATED)
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.lines()
        first_install = next(i for i, x in enumerate(log) if x.startswith("install -o root"))
        probes = [i for i, x in enumerate(log) if x.startswith("systemd-run")]
        self.assertEqual(len(probes), len(MIGRATED) + 2)  # one write probe each, and a vault probe for the two
        self.assertLess(max(probes), first_install)  # every probe before any file is written
        enable = next(i for i, x in enumerate(log) if x.startswith("systemctl enable --now"))
        for n in MIGRATED:
            self.assertIn(f"palace-check-{n}.timer", log[enable])
        retire = [i for i, x in enumerate(log) if x.startswith("systemctl --user -M tester@ disable --now")]
        self.assertEqual(len(retire), len(MIGRATED))
        self.assertLess(enable, min(retire))  # the system timers are on before a user timer goes
        user = self.home / ".config/systemd/user"
        for n in MIGRATED:
            with self.subTest(check=n):
                self.assertFalse((user / f"palace-check-{n}.service").exists())
                self.assertFalse((user / f"palace-check-{n}.timer").exists())
                self.assertFalse((user / "timers.target.wants" / f"palace-check-{n}.timer").is_symlink())
        # a check that stays a user unit is untouched
        self.assertTrue((user / "palace-check-gs-auth.timer").exists())
        self.assertTrue((user / "timers.target.wants" / "palace-check-gs-auth.timer").is_symlink())
        self.assertFalse(any("gs-auth" in x for x in log))

    def test_the_rendered_units_hold_the_account_and_every_confining_line_reaches_the_probe(self):
        r = self.run_installer("secret-drawers")
        self.assertEqual(r.returncode, 0, r.stderr)
        probe = next(x for x in self.lines() if x.startswith("systemd-run"))
        self.assertIn("-p User=tester", probe)
        self.assertIn("-p ProtectHome=read-only", probe)
        self.assertIn("-p ProtectSystem=strict", probe)
        self.assertIn(f"-p ReadWritePaths={self.home}/.local/state/checks \"-{self.home}/.config/Bitwarden CLI\" "
                      "-/run/user/4242", probe)
        self.assertNotIn("@", probe.split(" /bin/sh ")[0])
        install = next(x for x in self.lines() if x.startswith("install -o root") and x.endswith(".service"))
        self.assertTrue(install.endswith("/etc/systemd/system/palace-check-secret-drawers.service"), install)

    def test_a_leaking_sandbox_stops_the_install_before_any_file(self):
        r = self.run_installer(*MIGRATED, STUB_SANDBOX="leak")
        self.assertEqual(r.returncode, 1)
        self.assertIn("SANDBOX FAILED", r.stderr)
        self.assertFalse(any(x.startswith(("install -o root", "systemctl")) for x in self.lines()))
        self.assertTrue((self.home / ".config/systemd/user/palace-check-unit-drift.timer").exists())

    def test_a_writable_path_that_does_not_take_a_write_stops_the_install(self):
        (self.home / ".local/state/palace-secrets").mkdir(parents=True)
        r = self.run_installer("palace-secrets", STUB_SANDBOX="nowrite")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a write inside ReadWritePaths failed", r.stderr)
        self.assertFalse(any(x.startswith("install -o root") for x in self.lines()))

    def test_needles_that_do_not_load_in_the_sandbox_stop_the_install(self):
        r = self.run_installer("unit-drift", "secret-drawers", STUB_VAULT="fail")
        self.assertEqual(r.returncode, 1)
        self.assertIn("secret-drawers: mempalace.redact's patterns did not load", r.stderr)
        self.assertFalse(any(x.startswith("install -o root") for x in self.lines()))

    def test_a_check_with_no_vault_path_gets_no_vault_probe(self):
        r = self.run_installer("unit-drift", "palace-backup", STUB_VAULT="fail")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sum(x.startswith("systemd-run") for x in self.lines()), 2)

    def test_refusals(self):
        self.assertEqual(self.run_installer("unit-drift", STUB_UID0="1000").returncode, 2)  # not root
        self.assertEqual(self.run_installer("../x").returncode, 2)
        self.assertEqual(self.run_installer("gs-auth").returncode, 2)  # no template: a user check
        self.assertFalse(any(x.startswith("install -o root") for x in self.lines()))


if __name__ == "__main__":
    unittest.main()
