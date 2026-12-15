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
import sys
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
VAULT_RW = '"-@HOME@/.config/Bitwarden CLI" -/run/user/@UID@/vault-cli.lock -/run/user/@UID@/vault-calls.log'
# /run/user is a tmpfs: the two allowlisted runtime files are made before every run, as the account, never truncated
VAULT_PRE = ("-+/usr/bin/setpriv --reuid=@UID@ --regid=@GID@ --clear-groups /bin/sh -c 'umask 077; "
             "[ -d /run/user/@UID@ ] && touch -a /run/user/@UID@/vault-cli.lock /run/user/@UID@/vault-calls.log'")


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
    "palace-backup": {"ExecStartPre": None, "ExecStart": [PY + "palace_backup.py"], "Nice": ["15"], "TimeoutStartSec": ["5min"],
                      "ReadWritePaths": ["@HOME@/.local/state/checks"]},
    "palace-backup-integrity": {"ExecStart": [PY + "palace_backup.py --integrity"], "Nice": ["15"],
                                "TimeoutStartSec": ["60min"], "ReadWritePaths": ["@HOME@/.local/state/checks"]},
    "palace-secrets": {"ExecStartPre": [VAULT_PRE], "ExecStart": [PY + "palace_secrets.py"],
                       "ExecStopPost": [PY + "palace_secrets.py --stopped"],
                       "Nice": ["10"], "TimeoutStartSec": ["120min"],
                       "ReadWritePaths": ["@HOME@/.local/state/checks @HOME@/.local/state/palace-secrets " + VAULT_RW]},
    "secret-drawers": {"ExecStartPre": [VAULT_PRE], "ExecStart": [PY + "secret_drawers.py"], "Nice": ["10"],
                       "TimeoutStartSec": ["15min"],
                       "ReadWritePaths": ["@HOME@/.local/state/checks " + VAULT_RW]},
    "unit-drift": {"ExecStartPre": None, "ExecStart": [PY + "unit_drift.py"], "Nice": ["15"], "TimeoutStartSec": ["2min"],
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
# and EnvironmentFile the needle probe needs: the check's own configuration, xreview #394 r1.4).
SELFCHECK_KEYS = {
    "User", "Environment", "EnvironmentFile", "UMask", "LimitCORE", "NoNewPrivileges", "ProtectSystem", "ProtectHome", "PrivateTmp",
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
                self.assertEqual(set(re.findall(r"@([A-Z]+)@", body)) - {"USER", "HOME", "UID", "GID"}, set())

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
                self.assertEqual("/run/user/@UID@/vault-cli.lock -/run/user/@UID@/vault-calls.log" in rw, uses_redact)
                # never the whole runtime dir (the cached session token, the user bus, agents' sockets)
                self.assertNotRegex(rw, r"/run/user/@UID@(\s|$)")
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


# --- the needle probe ----------------------------------------------------------------------------------------------


class NeedleProbe(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(CHECKS))
        import needle_probe

        self.np = needle_probe

    def test_counts_only_the_configured_vault_needles(self):
        passes = [(None, ["aws", "github"]), (None, ["vault a"]), (None, ["vault b"]), (None, ["vault listed"])]
        self.assertEqual(self.np.needle_count(passes), 2)

    def test_the_verdict_needs_every_needle_and_the_control(self):
        self.assertTrue(self.np.verdict(5, 5, True))
        self.assertFalse(self.np.verdict(0, 0, True))  # nothing loaded is not a pass
        self.assertFalse(self.np.verdict(4, 5, True))  # one needle short
        self.assertFalse(self.np.verdict(5, 5, False))  # the control was not redacted

    def test_the_control_is_a_fresh_aws_shaped_fake(self):
        a, b = self.np.fake_aws_key(), self.np.fake_aws_key()
        self.assertRegex(a, r"^AKIA[0-9A-Z]{16}$")
        self.assertNotEqual(a, b)

    def test_it_writes_counts_and_a_boolean_only(self):
        src = (CHECKS / "needle_probe.py").read_text(encoding="utf-8")
        self.assertIn('f"needles={needles} configured={configured} control={int(control)}\\n"', src)
        self.assertNotRegex(src, r"\bprint\(")


# --- the installer, run against stubs -------------------------------------------------------------------------------

# State lives in files under STUB_DIR/state: "<scope>.<unit>" holds "enabled active", "disabled inactive", ...
STUBS = {
    "id": """
        case "$*" in
          "-u") echo "${STUB_UID0:-0}" ;;
          "-u tester") echo 4242 ;;
          "-g tester") echo 4243 ;;
          "-gn tester") echo testers ;;
          *) exit 1 ;;
        esac""",
    "getent": 'echo "tester:x:4242:4243::$STUB_HOME:/bin/bash"',
    "install": 'echo "install $*" >> "$STUB_LOG"',
    "chown": 'echo "chown $*" >> "$STUB_LOG"',
    "sha256sum": 'echo "0000000000000000  $1"',
    "sleep": "exit 0",
    # /var/lib is the host's: the probe dir is made under STUB_DIR instead
    "mktemp": """
        if [ "${1:-}" = -d ] && [ "${2#/var/lib/}" != "${2:-}" ]; then
          mkdir -p "$STUB_DIR/varlib"; exec /usr/bin/mktemp -d "$STUB_DIR/varlib/${2##*/}"
        fi
        exec /usr/bin/mktemp "$@\"""",
    # runuser -u tester -- CMD...: run it as the test's own user; STUB_OWNER_CANT_WRITE refuses the probe paths
    "runuser": """
        echo "runuser $*" >> "$STUB_LOG"
        shift 3
        if [ -n "${STUB_OWNER_CANT_WRITE:-}" ]; then
          for a; do case "$a" in *.palace-check-sandbox-probe) exit 1 ;; esac; done
        fi
        exec "$@\"""",
    "systemctl": r"""
        echo "systemctl $*" >> "$STUB_LOG"
        st="$STUB_DIR/state"; mkdir -p "$st"
        scope=sys
        if [ "$1" = --user ]; then
          [ "${STUB_USERMGR:-up}" = down ] && exit 1
          scope=user; shift 3
        fi
        get() { cat "$st/$scope.$1" 2>/dev/null || { case "$scope.$1" in
          user.*.timer) echo "enabled active" ;;
          user.*.service) echo "disabled ${STUB_USER_SVC:-inactive}" ;;
          *) echo "disabled inactive" ;; esac; }; }
        put() { echo "$2" > "$st/$scope.$1"; }
        case "$1" in
          show)
            if [ "$scope" = user ]; then echo "Version=259"; exit 0; fi
            u="$2"; echo "FragmentPath=/etc/systemd/system/$u"
            if [ -n "${STUB_DROPIN:-}" ] && [ "$u" = "$STUB_DROPIN_UNIT" ]; then echo "DropInPaths=$STUB_DROPIN"; else echo "DropInPaths="; fi
            echo "NeedDaemonReload=no" ;;
          daemon-reload|list-timers) ;;
          is-active) set -- $(get "$2"); echo "$2"; [ "$2" = active ] ;;
          is-enabled) set -- $(get "$2"); echo "$1"; [ "$1" = enabled ] ;;
          enable)
            shift; [ "$1" = --now ] && shift
            for u; do
              if [ "$scope" = sys ] && [ "${STUB_SYS_ENABLE_FAIL:-}" = "$u" ]; then exit 1; fi
              # enable says ok, but the timer ends up in this state (e.g. "enabled inactive")
              if [ "$scope" = sys ] && [ "${STUB_SYS_ENABLE_STATE_UNIT:-}" = "$u" ]; then put "$u" "$STUB_SYS_ENABLE_STATE"; continue; fi
              put "$u" "enabled active"
            done ;;
          disable)
            shift; [ "$1" = --now ] && shift
            for u; do
              if [ "$scope" = user ] && [ "${STUB_USER_DISABLE_FAIL:-}" = "$u" ]; then exit 1; fi
              put "$u" "disabled inactive"
            done ;;
          stop)
            [ "${STUB_USER_STOP_FAIL:-}" = "$2" ] && exit 1
            set -- "$2" $(get "$2"); put "$1" "$2 inactive" ;;
          *) exit 0 ;;
        esac""",
    # an emulated sandbox for the write probe: a path is written when it, or its dir, is a ReadWritePaths entry
    # (STUB_SANDBOX=leak: every path; nowrite: not the palace-secrets dir); the needle probe writes its marker per
    # STUB_VAULT (ok | zero | short | nocontrol | none)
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
        if [ "$1" = /bin/sh ]; then
          shift 3; res="$2"; shift 2
          { for f; do
              w=0
              if [ "${STUB_SANDBOX:-ok}" = leak ]; then w=1
              elif grep -qxF "$f" "$STUB_DIR/rw" || grep -qxF "$(dirname "$f")" "$STUB_DIR/rw"; then w=1
                [ "${STUB_SANDBOX:-ok}" = nowrite ] && [ "${f#*palace-secrets}" != "$f" ] && w=0
              fi
              if [ "$w" = 1 ] && ( : >> "$f" ) 2>/dev/null; then echo "w $f"; else echo "r $f"; fi
            done; } > "$res"
          exit 0
        fi
        # the needle probe: PY -I needle_probe.py MARKER
        marker="$4"
        case "${STUB_VAULT:-ok}" in
          ok) echo "needles=5 configured=5 control=1" > "$marker" ;;
          zero) echo "needles=0 configured=0 control=1" > "$marker" ;;
          short) echo "needles=4 configured=5 control=1" > "$marker" ;;
          nocontrol) echo "needles=5 configured=5 control=0" > "$marker" ;;
        esac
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
        for d in (".config/Bitwarden CLI", ".config/systemd/user/timers.target.wants", ".config/palace-checks"):
            (self.home / d).mkdir(parents=True)
        self.env_file = self.home / ".config/palace-checks/env"
        self.env_file.write_text(f"DREAM_OUT=/x\nPALACE_CHECKS_DIR={self.home}/.local/state/checks\n")
        # user-unit copies left by install-checks.sh: the five, and one check that stays a user unit
        self.user = self.home / ".config/systemd/user"
        for n in (*MIGRATED, "gs-auth"):
            (self.user / f"palace-check-{n}.service").write_text("x\n")
            (self.user / f"palace-check-{n}.timer").write_text("x\n")
            (self.user / "timers.target.wants" / f"palace-check-{n}.timer").symlink_to(self.user / f"palace-check-{n}.timer")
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
            "PALACE_INSTALL_WAIT_S": "0",
            **env,
        }
        return subprocess.run(["bash", str(INSTALLER), *names], env=e, capture_output=True, text=True, timeout=120)

    def lines(self):
        return self.log.read_text().splitlines()

    def state(self, scope, unit):
        f = self.tmp / "state" / f"{scope}.{unit}"
        return f.read_text().split() if f.exists() else None

    def timers_enabled(self, n):
        """(system timer enabled, user timer enabled) as the stubs left them; a user timer counts while its file is
        installed and the user manager has not disabled it."""
        sys_on = (self.state("sys", f"palace-check-{n}.timer") or ["disabled"])[0] == "enabled"
        user_file = (self.user / f"palace-check-{n}.timer").exists()
        user_on = user_file and (self.state("user", f"palace-check-{n}.timer") or ["enabled"])[0] == "enabled"
        return sys_on, user_on

    def assert_exactly_one(self, *names):
        for n in names:
            with self.subTest(check=n):
                self.assertEqual(sum(self.timers_enabled(n)), 1, self.timers_enabled(n))

    def no_install(self):
        return not any(x.startswith(("install -o root", "systemctl enable", "systemctl daemon-reload")) for x in self.lines())

    # --- the whole run

    def test_the_whole_run_probes_installs_proves_then_moves_each_timer(self):
        r = self.run_installer(*MIGRATED)
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.lines()
        first_install = next(i for i, x in enumerate(log) if x.startswith("install -o root"))
        probes = [i for i, x in enumerate(log) if x.startswith("systemd-run")]
        self.assertEqual(len(probes), len(MIGRATED) + 2)  # one write probe each, and a needle probe for the two
        self.assertLess(max(probes), first_install)  # every probe before any file is written
        controls = [i for i, x in enumerate(log) if x.startswith("runuser -u tester -- /bin/sh -c for f")]
        self.assertEqual(len(controls), len(MIGRATED))  # a positive control before each write probe
        reload_ = log.index("systemctl daemon-reload")
        shows = [i for i, x in enumerate(log) if x.startswith("systemctl show palace-check-")]
        self.assertEqual(len(shows), 2 * len(MIGRATED))  # the service and the timer of each
        self.assertLess(reload_, min(shows))
        for n in MIGRATED:
            user_off = log.index(f"systemctl --user -M tester@ disable --now palace-check-{n}.timer")
            sys_on = log.index(f"systemctl enable --now palace-check-{n}.timer")
            self.assertLess(max(shows), user_off)  # the installed units are proven before any timer moves
            self.assertLess(user_off, sys_on)  # the user timer is off before the system one is on
            with self.subTest(check=n):
                self.assertFalse((self.user / f"palace-check-{n}.service").exists())
                self.assertFalse((self.user / f"palace-check-{n}.timer").exists())
                self.assertFalse((self.user / "timers.target.wants" / f"palace-check-{n}.timer").is_symlink())
        self.assert_exactly_one(*MIGRATED)
        # a check that stays a user unit is untouched
        self.assertTrue((self.user / "palace-check-gs-auth.timer").exists())
        self.assertFalse(any("gs-auth" in x for x in log))
        # every probe file and the probe dir are gone
        self.assertEqual(list((self.tmp / "varlib").iterdir()), [])
        self.assertEqual([p.name for p in (self.home / ".local/state").rglob(".palace-check*")], [])

    def test_the_rendered_unit_and_its_environment_reach_the_probes(self):
        r = self.run_installer("secret-drawers")
        self.assertEqual(r.returncode, 0, r.stderr)
        probe, needle = [x for x in self.lines() if x.startswith("systemd-run")]
        for want in ("-p User=tester", "-p ProtectHome=read-only", "-p ProtectSystem=strict",
                     f"-p EnvironmentFile={self.home}/.config/palace-checks/env",
                     f"-p ReadWritePaths={self.home}/.local/state/checks \"-{self.home}/.config/Bitwarden CLI\" "
                     "-/run/user/4242/vault-cli.lock -/run/user/4242/vault-calls.log"):
            self.assertIn(want, probe)
            self.assertIn(want, needle)
        self.assertNotIn("@", probe.split(" /bin/sh ")[0])
        self.assertIn("needle_probe.py", needle)
        self.assertIn("needles load in the sandbox (needles=5 configured=5 control=1)", r.stdout)
        self.assertIn(f"runuser -u tester -- mkdir -p -m 0700 {self.home}/.local/state/checks "
                      f"{self.home}/.local/state/palace-secrets", self.lines())

    # --- preconditions

    def test_a_different_configured_line_dir_is_refused(self):
        self.env_file.write_text("PALACE_CHECKS_DIR=/elsewhere\n")
        r = self.run_installer("unit-drift")
        self.assertEqual(r.returncode, 4)
        self.assertIn("PALACE_CHECKS_DIR must be", r.stderr)
        self.assertTrue(self.no_install())
        self.env_file.unlink()
        self.assertEqual(self.run_installer("unit-drift").returncode, 4)

    def test_a_user_manager_that_does_not_answer_changes_nothing(self):
        r = self.run_installer(*MIGRATED, STUB_USERMGR="down")
        self.assertEqual(r.returncode, 1)
        self.assertIn("does not answer", r.stderr)
        self.assertTrue(self.no_install())
        self.assertFalse(any(x.startswith("systemd-run") for x in self.lines()))
        self.assert_exactly_one(*MIGRATED)  # the user timers, untouched

    def test_refusals(self):
        self.assertEqual(self.run_installer("unit-drift", STUB_UID0="1000").returncode, 2)  # not root
        self.assertEqual(self.run_installer("../x").returncode, 2)
        self.assertEqual(self.run_installer("gs-auth").returncode, 2)  # no template: a user check
        self.assertEqual(self.run_installer("unit-drift", PALACE_INSTALL_WAIT_S="5m").returncode, 2)
        self.assertTrue(self.no_install())

    # --- the self-check

    def test_a_leaking_sandbox_stops_the_install_before_any_file(self):
        r = self.run_installer(*MIGRATED, STUB_SANDBOX="leak")
        self.assertEqual(r.returncode, 1)
        self.assertIn("SANDBOX FAILED", r.stderr)
        self.assertTrue(self.no_install())
        self.assert_exactly_one(*MIGRATED)

    def test_the_protectsystem_only_path_is_probed(self):
        r = self.run_installer("unit-drift")
        self.assertEqual(r.returncode, 0, r.stderr)
        probe = next(x for x in self.lines() if x.startswith("systemd-run"))
        self.assertRegex(probe, re.escape(str(self.tmp / "varlib")) + r"/palace-check-probe\.\w+/\.palace-check-sandbox-probe")
        self.assertIn(f"{self.home}/.local/state/.palace-check-sandbox-probe", probe)

    def test_a_positive_control_that_cannot_write_stops_the_install(self):
        r = self.run_installer("unit-drift", STUB_OWNER_CANT_WRITE="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("positive control failed", r.stderr)
        self.assertFalse(any(x.startswith("systemd-run") for x in self.lines()))
        self.assertTrue(self.no_install())

    def test_a_writable_path_that_does_not_take_a_write_stops_the_install(self):
        r = self.run_installer("palace-secrets", STUB_SANDBOX="nowrite")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a write inside ReadWritePaths failed", r.stderr)
        self.assertTrue(self.no_install())

    def test_a_needle_probe_without_every_needle_and_the_control_stops_the_install(self):
        for vault in ("none", "zero", "short", "nocontrol"):
            with self.subTest(vault=vault):
                self.log.write_text("")
                r = self.run_installer("unit-drift", "secret-drawers", STUB_VAULT=vault)
                self.assertEqual(r.returncode, 1)
                self.assertIn("secret-drawers: the needle probe failed in the sandbox", r.stderr)
                self.assertTrue(self.no_install())

    def test_a_check_with_no_vault_path_gets_no_needle_probe(self):
        r = self.run_installer("unit-drift", "palace-backup", STUB_VAULT="none")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sum(x.startswith("systemd-run") for x in self.lines()), 2)

    # --- the installed unit

    def test_a_drop_in_dir_is_refused_before_any_change(self):
        # the dir test reads /etc/systemd/system, which the stubs cannot fake: the effective-unit check covers it
        src = INSTALLER.read_text(encoding="utf-8")
        self.assertIn('"$dest/palace-check-$n.service.d" "$dest/palace-check-$n.timer.d"', src)
        self.assertLess(src.index('palace-check-$n.service.d"'), src.index("sandbox_selfcheck \""))

    def test_a_drop_in_on_the_installed_unit_keeps_the_timers_off(self):
        r = self.run_installer(*MIGRATED, STUB_DROPIN="/run/systemd/system/palace-check-unit-drift.service.d/x.conf",
                               STUB_DROPIN_UNIT="palace-check-unit-drift.service")
        self.assertEqual(r.returncode, 1)
        self.assertIn("has drop-ins", r.stderr)
        self.assertFalse(any(x.startswith(("systemctl enable", "systemctl --user")) for x in self.lines()
                             if "show -p Version" not in x))
        self.assert_exactly_one(*MIGRATED)

    # --- moving the timers: exactly one enabled, whatever fails

    def test_a_running_user_run_is_stopped_before_the_system_timer_starts(self):
        r = self.run_installer("palace-secrets", STUB_USER_SVC="activating")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.lines()
        stop = log.index("systemctl --user -M tester@ stop palace-check-palace-secrets.service")
        self.assertLess(stop, log.index("systemctl enable --now palace-check-palace-secrets.timer"))
        self.assertIn("still activating", r.stderr)
        self.assert_exactly_one("palace-secrets")

    def test_a_user_run_that_will_not_stop_leaves_the_user_timer_enabled(self):
        r = self.run_installer("palace-secrets", STUB_USER_SVC="active",
                               STUB_USER_STOP_FAIL="palace-check-palace-secrets.service")
        self.assertEqual(r.returncode, 1)
        self.assertIn("would not stop", r.stderr)
        self.assertFalse(any(x.startswith("systemctl enable --now palace-check-palace-secrets.timer") for x in self.lines()))
        self.assertTrue((self.user / "palace-check-palace-secrets.timer").exists())
        self.assert_exactly_one("palace-secrets")

    def test_a_user_timer_that_will_not_disable_leaves_it_and_no_system_timer(self):
        r = self.run_installer("unit-drift", STUB_USER_DISABLE_FAIL="palace-check-unit-drift.timer")
        self.assertEqual(r.returncode, 1)
        self.assertFalse(any(x.startswith("systemctl enable --now palace-check-unit-drift.timer") for x in self.lines()))
        self.assert_exactly_one("unit-drift")

    def test_a_system_timer_that_does_not_come_up_gives_the_check_back_to_its_user_timer(self):
        r = self.run_installer(*MIGRATED, STUB_SYS_ENABLE_FAIL="palace-check-secret-drawers.timer")
        self.assertEqual(r.returncode, 1)
        self.assertIn("secret-drawers: the system timer did not come up", r.stderr)
        self.assertIn("secret-drawers: the user timer is enabled again", r.stderr)
        # the checks before it moved, it went back, the ones after it were not touched: one timer each
        self.assert_exactly_one(*MIGRATED)
        order = list(MIGRATED)
        for n in order[: order.index("secret-drawers")]:
            self.assertEqual(self.timers_enabled(n), (True, False), n)
        for n in order[order.index("secret-drawers"):]:
            self.assertEqual(self.timers_enabled(n), (False, True), n)
            self.assertTrue((self.user / f"palace-check-{n}.timer").exists())

    def test_a_system_timer_that_says_ok_but_is_not_up_is_not_trusted(self):
        for state in ("enabled inactive", "disabled active"):
            with self.subTest(state=state):
                shutil.rmtree(self.tmp / "state", ignore_errors=True)
                r = self.run_installer("unit-drift", STUB_SYS_ENABLE_STATE_UNIT="palace-check-unit-drift.timer",
                                       STUB_SYS_ENABLE_STATE=state)
                self.assertEqual(r.returncode, 1)
                self.assertIn("unit-drift: the system timer did not come up", r.stderr)
                self.assertEqual(self.timers_enabled("unit-drift"), (False, True))
                self.assertTrue((self.user / "palace-check-unit-drift.timer").exists())

    def test_a_check_with_no_user_copy_only_gets_its_system_timer(self):
        for f in self.user.glob("palace-check-unit-drift.*"):
            f.unlink()
        (self.user / "timers.target.wants" / "palace-check-unit-drift.timer").unlink()
        r = self.run_installer("unit-drift", STUB_USERMGR="down")  # no user copy: the user manager is never asked
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(any(x.startswith("systemctl --user") for x in self.lines()))
        self.assertEqual(self.timers_enabled("unit-drift"), (True, False))


if __name__ == "__main__":
    unittest.main()
