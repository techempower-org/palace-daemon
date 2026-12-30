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
import unittest.mock
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
SYS = _ROOT / "scripts" / "systemd"
CHECKS = _ROOT / "scripts" / "checks"
INSTALLER = SYS / "install-system-checks.sh"

MIGRATED = ("palace-backup", "palace-backup-integrity", "palace-secrets", "refile-zero", "secret-drawers", "unit-drift")
PY = "@HOME@/.local/share/palace-daemon/venv/bin/python @HOME@/Projects/palace-daemon/scripts/checks/"
VAULT_RW = '"-@HOME@/.config/Bitwarden CLI" -/run/user/@UID@/vault-cli.lock -/run/user/@UID@/vault-calls.log'
# /run/user is a tmpfs: the two allowlisted runtime files are made before every run by palace-vault-files.service, as
# the account and with no EnvironmentFile; a check that may write them Requires= it (xreview #394 r2.1: no root step)
VAULT_DEP = ["palace-vault-files.service"]
# the cached session token read-only in the needle checks even if a runtime-file name were swapped for a symlink to it
TOKEN_RO = ["-/run/user/@UID@/bw-session-token"]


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
    # root-owned: PID 1 reads it as root, so never a file the account could swap for a symlink (Flow 01969745)
    "EnvironmentFile": ["/etc/palace-checks/env"],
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
    # only the integrity unit reads the dumps (2026-12-15), so only it is given their group
    "SupplementaryGroups": None,
    # no step before the check (the r1 root ExecStartPre is gone: xreview #394 r2.1)
    "ExecStartPre": None,
}
PER_UNIT = {
    "palace-backup": {"Requires": None, "ReadOnlyPaths": None, "ExecStart": [PY + "palace_backup.py"], "Nice": ["15"], "TimeoutStartSec": ["5min"],
                      "ReadWritePaths": ["@HOME@/.local/state/checks"]},
    "palace-backup-integrity": {"ExecStart": [PY + "palace_backup.py --integrity"], "Nice": ["15"],
                                "SupplementaryGroups": ["palace-dumps"],
                                "TimeoutStartSec": ["60min"], "ReadWritePaths": ["@HOME@/.local/state/checks"]},
    "palace-secrets": {"Requires": VAULT_DEP, "After": VAULT_DEP, "ReadOnlyPaths": TOKEN_RO, "ExecStart": [PY + "palace_secrets.py"],
                       "ExecStopPost": [PY + "palace_secrets.py --stopped"],
                       "Nice": ["10"], "TimeoutStartSec": ["120min"],
                       "ReadWritePaths": ["@HOME@/.local/state/checks @HOME@/.local/state/palace-secrets " + VAULT_RW]},
    "refile-zero": {"Requires": VAULT_DEP, "After": VAULT_DEP, "ReadOnlyPaths": TOKEN_RO, "ExecStart": [PY + "refile_zero.py"],
                    "ExecStopPost": [PY + "refile_zero.py --stopped"], "Nice": ["10"],
                    "TimeoutStartSec": ["120min"],
                    "ReadWritePaths": ["@HOME@/.local/state/checks " + VAULT_RW]},
    "secret-drawers": {"Requires": VAULT_DEP, "After": VAULT_DEP, "ReadOnlyPaths": TOKEN_RO, "ExecStart": [PY + "secret_drawers.py"], "Nice": ["10"],
                       "TimeoutStartSec": ["15min"],
                       "ReadWritePaths": ["@HOME@/.local/state/checks " + VAULT_RW]},
    "unit-drift": {"Requires": None, "ReadOnlyPaths": None, "ExecStart": [PY + "unit_drift.py"], "Nice": ["15"], "TimeoutStartSec": ["2min"],
                   "ReadWritePaths": ["@HOME@/.local/state/checks"]},
}
# The timers keep the cadence they had as user timers (OnCalendar, RandomizedDelaySec, Persistent).
TIMERS = {
    "palace-backup": ("*-*-* 03:10", "5min"),
    "palace-backup-integrity": ("Sun *-*-* 03:40", "10min"),
    "palace-secrets": ("*-*-* 06:55:00", "60"),
    "refile-zero": ("*-*-* 05:10:00", "60"),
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
    "ReadWritePaths", "ReadOnlyPaths",
}


class SystemUnits(unittest.TestCase):
    def test_the_five_are_system_templates_and_nothing_else_moved(self):
        templates = sorted(p.name.removeprefix("palace-check-").removesuffix(".service.in")
                           for p in SYS.glob("palace-check-*.service.in"))
        self.assertEqual(templates, sorted((*MIGRATED, "nvme-endurance", "roadmap-sync")))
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
                   "palace-secrets": "palace_secrets.py", "refile-zero": "refile_zero.py", "secret-drawers": "secret_drawers.py",
                   "unit-drift": "unit_drift.py"}
        for n, s in scripts.items():
            with self.subTest(check=n):
                self.assertNotRegex((CHECKS / s).read_text(encoding="utf-8"), r"[\"']--user[\"']")
                self.assertIn(s, PER_UNIT[n]["ExecStart"][0])

    def test_only_the_vault_checks_may_write_the_vault_cli_paths(self):
        # mempalace.redact loads the needles through the vault CLI: only the checks that import it get its paths
        for n in MIGRATED:
            rw = PER_UNIT[n]["ReadWritePaths"][0]
            uses_redact = n in ("palace-secrets", "refile-zero", "secret-drawers")
            with self.subTest(check=n):
                self.assertEqual("Bitwarden CLI" in rw, uses_redact)
                self.assertEqual("/run/user/@UID@/vault-cli.lock -/run/user/@UID@/vault-calls.log" in rw, uses_redact)
                # never the whole runtime dir (the cached session token, the user bus, agents' sockets)
                self.assertNotRegex(rw, r"/run/user/@UID@(\s|$)")
        for s in ("palace_secrets.py", "secret_drawers.py"):
            self.assertIn("from mempalace", (CHECKS / s).read_text(encoding="utf-8"))


class VaultFiles(unittest.TestCase):
    """palace-vault-files: the two runtime files the needle checks may write, plain files and never a symlink."""

    unit = SYS / "palace-vault-files.service.in"
    script = SYS / "palace-vault-files.sh"

    def test_no_unit_that_reads_an_environment_file_runs_a_privileged_line(self):
        # "+" and "!" run a line outside the sandbox (as root when User= is set): an EnvironmentFile the account can
        # write would steer it (LD_PRELOAD before the privilege drop; PATH)
        units = [*SYS.glob("*.service"), *SYS.glob("*.service.in")]
        self.assertGreater(len(units), 10)
        for f in units:
            p = props(f)
            if "EnvironmentFile" not in p:
                continue
            for key, values in p.items():
                if key.startswith("Exec"):
                    for v in values:
                        with self.subTest(unit=f.name, key=key):
                            self.assertNotRegex(re.match(r"^[-@:+!]*", v).group(0), r"[+!]")

    def test_the_unit_runs_a_fixed_script_as_the_account_with_no_account_environment(self):
        p = props(self.unit)
        want = {
            "Type": ["oneshot"], "User": ["@USER@"], "Environment": ["PATH=/usr/bin:/bin"], "EnvironmentFile": None,
            # the root-owned installed copy, never the account's checkout (xreview #394 r3.1)
            "ExecStart": ["/usr/local/libexec/palace-checks/palace-vault-files.sh /run/user/@UID@"],
            "ExecStartPre": None, "NoNewPrivileges": ["yes"], "ProtectSystem": ["strict"], "ProtectHome": ["read-only"],
            "PrivateTmp": ["yes"], "PrivateNetwork": ["yes"], "CapabilityBoundingSet": [""], "UMask": ["0077"],
            "ReadWritePaths": ["-/run/user/@UID@"], "ReadOnlyPaths": TOKEN_RO,
        }
        for key, v in want.items():
            with self.subTest(key=key):
                self.assertEqual(p.get(key), v)
        self.assertNotIn("WantedBy", p)  # started only as a dependency of a check

    def run_script(self, d):
        return subprocess.run(["bash", str(self.script), str(d)], capture_output=True, text=True, timeout=30)

    def test_it_makes_both_files_private_and_never_truncates(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        self.assertEqual(self.run_script(d).returncode, 0)
        for name in ("vault-cli.lock", "vault-calls.log"):
            with self.subTest(name=name):
                self.assertTrue((d / name).is_file())
                self.assertEqual((d / name).stat().st_mode & 0o777, 0o600)
        (d / "vault-calls.log").write_text("kept\n")
        self.assertEqual(self.run_script(d).returncode, 0)
        self.assertEqual((d / "vault-calls.log").read_text(), "kept\n")

    def test_a_symlink_or_a_non_file_at_either_name_is_refused_and_not_followed(self):
        for name in ("vault-cli.lock", "vault-calls.log"):
            for kind in ("link", "dangling", "dir"):
                with self.subTest(name=name, kind=kind):
                    d = Path(tempfile.mkdtemp())
                    self.addCleanup(shutil.rmtree, d, True)
                    token = d / "bw-session-token"
                    token.write_text("fake\n")
                    token.chmod(0o400)
                    if kind == "link":
                        (d / name).symlink_to(token)
                    elif kind == "dangling":
                        (d / name).symlink_to(d / "elsewhere")
                    else:
                        (d / name).mkdir()
                    r = self.run_script(d)
                    self.assertEqual(r.returncode, 1)
                    self.assertIn("refusing", r.stderr)
                    self.assertEqual(token.read_text(), "fake\n")
                    self.assertEqual(token.stat().st_mode & 0o777, 0o400)
                    self.assertFalse((d / "elsewhere").exists())

    def test_the_create_does_not_follow_a_symlink(self):
        src = self.script.read_text(encoding="utf-8")
        self.assertIn("set -C", src)  # noclobber: ": > f" is an O_EXCL create, refused on any existing name
        self.assertNotRegex(src, r"\btouch\b")

    def test_it_refuses_a_file_another_account_owns(self):
        # a root-only case to build for real; the check itself is pinned here
        self.assertIn('[ ! -O "$f" ]', self.script.read_text(encoding="utf-8"))

    def test_the_installer_runs_only_a_root_owned_copy(self):
        src = INSTALLER.read_text(encoding="utf-8")
        self.assertIn("helper_dir=/usr/local/libexec/palace-checks", src)
        self.assertIn('install -o root -g root -m 0755 "$here/palace-vault-files.sh" "$helper"', src)
        self.assertIn('cmp -s "$here/palace-vault-files.sh" "$helper"', src)

    def test_no_runtime_dir_is_not_a_failure(self):
        self.assertEqual(self.run_script(Path(tempfile.gettempdir()) / "no-such-runtime-dir-xyz").returncode, 0)


class CheckOutput(unittest.TestCase):
    """The installer's first-run proof reads the line from the journal (xreview #394 r4): stdout must go there."""

    def test_no_check_unit_sends_its_output_elsewhere(self):
        for f in [*SYS.glob("palace-check-*.service"), *SYS.glob("palace-check-*.service.in")]:
            p = props(f)
            with self.subTest(unit=f.name):
                self.assertIsNone(p.get("StandardOutput"))  # the default: the journal
                self.assertNotIn("null", p.get("StandardError", []))

    def test_the_line_is_printed_as_it_is_saved(self):
        # emit saves text + "\n" and prints text: the journal entry equals the file without its newline
        src = (CHECKS / "checklib.py").read_text(encoding="utf-8")
        self.assertIn('f.write(text + "\\n")', src)
        self.assertIn("print(text, flush=True)", src)
        self.assertNotIn("receipt", src)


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


    def test_every_user_check_unit_has_the_checks_md_hardening(self):
        """docs/CHECKS.md: every unit runs with NoNewPrivileges, UMask=0077, no core dumps, at idle I/O. Review
        #356 (CodeRabbit): palace-check-daemon-restarts shipped with Nice=15 alone and nothing caught it."""
        want = {"NoNewPrivileges": ["yes"], "UMask": ["0077"], "LimitCORE": ["0"], "IOSchedulingClass": ["idle"]}
        units = sorted(SYS.glob("palace-check-*.service"))
        self.assertIn("palace-check-daemon-restarts.service", [f.name for f in units])
        for f in units:
            p = props(f)
            for key, value in want.items():
                with self.subTest(unit=f.name, key=key):
                    self.assertEqual(p.get(key), value)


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

# State lives in files under STUB_DIR/state: "<scope>.<unit>" holds "enabled active", "disabled inactive", ...; a
# system service's runs in "sys.<unit>.run" ("<inactive-enter counter> <result>").
STUBS = {
    # python3 -I root_env.py ...: the real helper, with /etc/palace-checks mapped under STUB_DIR, the account's uid
    # (4242 here) mapped to the test's own, and the copy owned by the test's user instead of root
    "python3": r"""
        echo "python3 $*" >> "$STUB_LOG"
        mkdir -p "$STUB_DIR/etc"
        a=(); for x; do x="${x//\/etc\/palace-checks/$STUB_DIR/etc/palace-checks}"; [ "$x" = 4242 ] && x="$(/usr/bin/id -u)"; a+=("$x"); done
        case " $* " in *" ensure "*) a+=(--owner "$(/usr/bin/id -u):$(/usr/bin/id -g)") ;; esac
        exec /usr/bin/python3 "${a[@]}"
    """,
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
    # journalctl: _PID=1 UNIT=U INVOCATION_ID=I MESSAGE_ID=...: PID 1's end of that run, once it ended;
    # _SYSTEMD_UNIT=U _SYSTEMD_INVOCATION_ID=I: that run's stdout. A "late" run shows one CHECK line on the first read and
    # two after; a "growing" one a line more on every read. STUB_JOURNAL_FAIL=end|read: that query prints its entries and
    # then exits 1, as a journal read error would
    "journalctl": """
        echo "journalctl $*" >> "$STUB_LOG"
        st="$STUB_DIR/state"; u=""; i=""; mu=""; mi=""
        for a; do case "$a" in
          _SYSTEMD_UNIT=*) u="${a#*=}" ;; _SYSTEMD_INVOCATION_ID=*) i="${a#*=}" ;;
          UNIT=*) mu="${a#*=}" ;; INVOCATION_ID=*) mi="${a#*=}" ;; esac; done
        if [ -n "$mu" ] && [ -n "$mi" ]; then
          [ -f "$st/end.$mu.$mi" ] && echo "Finished $mu - palace lane check"
          [ "${STUB_JOURNAL_FAIL:-}" = end ] && exit 1
          exit 0
        fi
        [ -n "$u" ] && [ -n "$i" ] || exit 0
        r=$(( $(cat "$st/reads.$u.$i" 2>/dev/null || echo 0) + 1 )); echo "$r" > "$st/reads.$u.$i"
        cat "$st/journal.$u.$i" 2>/dev/null
        if [ -f "$st/late.$u.$i" ] && [ "$r" -ge 2 ]; then echo "CHECK $(cat "$st/late.$u.$i") warn · late"; fi
        if [ -f "$st/growing.$u.$i" ]; then for k in $(seq 1 "$r"); do echo "CHECK $(cat "$st/growing.$u.$i") warn · $k"; done; fi
        [ "${STUB_JOURNAL_FAIL:-}" = read ] && exit 1
        exit 0""",
    # the installed helper's owner, mode and content (STUB_HELPER_STAT=bad, STUB_HELPER_CMP=1); every other path is real
    "stat": """
        for a; do case "$a" in
          /usr/local/libexec/*.sh) k="${STUB_HELPER_STAT:-ok}" ;;
          /usr/local/libexec/*) k="${STUB_HELPER_DIR_STAT:-ok}" ;;
          *) continue ;; esac
          if [ "$k" = ok ]; then echo "root:root 755"; else echo "tester:testers 775"; fi; exit 0; done
        exec /usr/bin/stat "$@\"""",
    "cmp": """
        for a; do case "$a" in /usr/local/libexec/*) exit "${STUB_HELPER_CMP:-0}" ;; esac; done
        exec /usr/bin/cmp "$@\"""",
    # /var/lib is the host's: the probe dir is made under STUB_DIR instead
    "mktemp": """
        if [ "${1:-}" = -d ] && [ "${2#/var/lib/}" != "${2:-}" ]; then
          mkdir -p "$STUB_DIR/varlib"; exec /usr/bin/mktemp -d "$STUB_DIR/varlib/${2##*/}"
        fi
        exec /usr/bin/mktemp "$@\"""",
    # runuser -u tester -- CMD...: run it as the test's own user, the account's runtime dir mapped to STUB_DIR/run;
    # STUB_OWNER_CANT_WRITE refuses the probe paths
    "runuser": """
        echo "runuser $*" >> "$STUB_LOG"
        shift 3
        a=(); for x; do a+=("${x//\\/run\\/user\\/4242/$STUB_DIR/run}"); done
        if [ -n "${STUB_OWNER_CANT_WRITE:-}" ]; then
          for x in "${a[@]}"; do case "$x" in *.palace-check-sandbox-probe) exit 1 ;; esac; done
        fi
        exec "${a[@]}\"""",
    "systemctl": r"""
        echo "systemctl $*" >> "$STUB_LOG"
        ORIG="$*"
        st="$STUB_DIR/state"; mkdir -p "$st"
        scope=sys
        if [ "$1" = --user ]; then
          [ "${STUB_USERMGR:-up}" = down ] && exit 1
          scope=user; shift 3
        fi
        [ -n "${STUB_KILL_ON:-}" ] && [ "$scope $*" = "$STUB_KILL_ON" ] && kill_after=1
        get() { cat "$st/$scope.$1" 2>/dev/null || { case "$scope.$1" in
          user.*.timer) echo "enabled active" ;;
          user.*.service) echo "disabled ${STUB_USER_SVC:-inactive}" ;;
          *) echo "disabled inactive" ;; esac; }; }
        put() { echo "$2" > "$st/$scope.$1"; }
        lineof() { local n="${1#palace-check-}"; n="${n%.service}"
          case "$n" in palace-backup|palace-backup-integrity) echo palace-backup.line ;; palace-secrets) echo palace-secrets.line ;;
            *) echo "palace-$n.line" ;; esac; }
        case "$1" in
          show)
            if [ "$scope" = user ]; then echo "Version=259"; exit 0; fi
            u="$2"; set -- $(cat "$st/sys.$u.run" 2>/dev/null || echo "0 success"); ie="$1"; res="$2"
            if grep -q -- "-p FragmentPath" <<<"$ORIG"; then
              echo "FragmentPath=/etc/systemd/system/$u"
              if [ -n "${STUB_DROPIN:-}" ] && [ "$u" = "$STUB_DROPIN_UNIT" ]; then echo "DropInPaths=$STUB_DROPIN"; else echo "DropInPaths="; fi
              echo "NeedDaemonReload=no"
            elif grep -q -- "-p StandardOutput" <<<"$ORIG"; then
              if [ "${STUB_STDOUT_UNIT:-}" = "$u" ]; then echo "$STUB_STDOUT"; else echo journal; fi
            elif grep -q -- "-p InvocationID" <<<"$ORIG"; then
              cat "$st/sys.$u.inv" 2>/dev/null || echo
            elif grep -q -- "--value" <<<"$ORIG"; then
              echo "$ie"
            else
              set -- $(get "$u"); as="$2"
              [ "$res" = success ] || as=failed
              echo "ActiveState=$as"; echo "Result=$res"; echo "InactiveEnterTimestampMonotonic=$ie"
            fi ;;
          daemon-reload|list-timers) ;;
          list-jobs) [ -f "$st/sys.$4.job" ] && echo "1 $4 start running" ;;
          is-active|is-enabled)
            if [ "$scope" = user ] && [ "${STUB_USER_QUERY_UNIT:-}" = "$2" ]; then
              case "$STUB_USER_QUERY" in err) exit 1 ;; empty) exit 0 ;; junk) echo "Failed to connect to bus"; exit 0 ;; esac
            fi
            set -- "$1" $(get "$2")
            if [ "$1" = is-active ]; then echo "$3"; [ "$3" = active ]; else echo "$2"; [ "$2" = enabled ]; fi ;;
          enable)
            shift; [ "$1" = --now ] && shift
            for u; do
              if [ "$scope" = sys ] && [ "${STUB_SYS_ENABLE_FAIL:-}" = "$u" ]; then exit 1; fi
              if [ "$scope" = user ] && [ "${STUB_USER_ENABLE_FAIL:-}" = "$u" ]; then exit 1; fi
              # enable says ok, but the timer ends up in this state (e.g. "enabled inactive")
              if [ "$scope" = sys ] && [ "${STUB_SYS_ENABLE_STATE_UNIT:-}" = "$u" ]; then put "$u" "$STUB_SYS_ENABLE_STATE"; continue; fi
              put "$u" "enabled active"
            done ;;
          disable)
            shift; [ "$1" = --now ] && shift
            for u; do
              if [ "$scope" = user ] && [ "${STUB_USER_DISABLE_FAIL:-}" = "$u" ]; then exit 1; fi
              # says ok, but the timer stays enabled (stopped, so only the is-enabled check can see it)
              [ "$scope" = user ] && [ "${STUB_USER_NOOP:-}" = "$u" ] && { put "$u" "enabled inactive"; continue; }
              if [ "$scope" = sys ] && [ "${STUB_SYS_DISABLE_FAIL:-}" = "$u" ]; then exit 1; fi
              put "$u" "disabled inactive"
            done ;;
          stop)
            [ "$scope" = user ] && [ "${STUB_USER_STOP_FAIL:-}" = "$2" ] && exit 1
            [ "$scope" = user ] && [ "${STUB_USER_NOOP:-}" = "$2" ] && exit 0  # says ok, changes nothing
            [ "$scope" = sys ] && [ "${STUB_SYS_STOP_FAIL:-}" = "$2" ] && exit 1
            rm -f "$st/sys.$2.job"
            if [ "$scope" = sys ] && [ -n "${STUB_SYS_SVC_AFTER_STOP:-}" ] && [ "${2%.service}" != "$2" ]; then
              set -- "$2" $(get "$2"); put "$1" "$2 $STUB_SYS_SVC_AFTER_STOP"; exit 0
            fi
            set -- "$2" $(get "$2"); put "$1" "$2 inactive" ;;
          start)
            # a run of the real unit: STUB_RUN (ok | fail | noline | nojournal | mismatch | twolines | symlink |
            # future | stale | late | growing | noend | dep | hang) for STUB_RUN_UNIT, or every unit. As checklib does, a run saves its line and
            # prints it: the stub's journal ($st/journal.<unit>.<invocation>) gets the same text
            [ "$2" = --no-block ] && shift
            u="$2"; mode=ok
            if [ -z "${STUB_RUN_UNIT:-}" ] || [ "$STUB_RUN_UNIT" = "$u" ]; then mode="${STUB_RUN:-ok}"; fi
            set -- $(cat "$st/sys.$u.run" 2>/dev/null || echo "0 success"); ie=$(( $1 + 1 ))
            line="$STUB_HOME/.local/state/checks/$(lineof "$u")"
            name="$(lineof "$u")"; name="${name%.line}"
            inv="$(printf '%032x' "$ie")"; jr="$st/journal.$u.$inv"
            text="CHECK $name ok · stub run $ie · owner palace lane"
            case "$mode" in hang|dep) ;; *) echo "$inv" > "$st/sys.$u.inv" ;; esac
            case "$mode" in hang|dep|noend) ;; *) : > "$st/end.$u.$inv" ;; esac
            case "$mode" in late) echo "$name" > "$st/late.$u.$inv" ;; growing) echo "$name" > "$st/growing.$u.$inv" ;; esac
            case "$mode" in
              ok|future|late|growing|noend) printf '%s\n' "$text" > "$line.new" && mv "$line.new" "$line"; printf 'starting\n%s\n' "$text" > "$jr"
                [ "$mode" = future ] && touch -d "@$(( $(date +%s) + 3600 ))" "$line"
                echo "$ie success" > "$st/sys.$u.run" ;;
              nojournal) printf '%s\n' "$text" > "$line"; echo "$ie success" > "$st/sys.$u.run" ;;
              mismatch) printf '%s\n' "$text" > "$line"; printf '%s\n' "${text/ok/warn}" > "$jr"; echo "$ie success" > "$st/sys.$u.run" ;;
              twolines) printf '%s\n' "$text" > "$line"; printf '%s\n%s\n' "$text" "$text" > "$jr"; echo "$ie success" > "$st/sys.$u.run" ;;
              symlink) printf '%s\n' "$text" > "$line.real"; ln -sfn "$line.real" "$line"; printf '%s\n' "$text" > "$jr"; echo "$ie success" > "$st/sys.$u.run" ;;
              stale) cat "$line" > "$jr"; echo "$ie success" > "$st/sys.$u.run" ;;
              fail) printf '%s\n' "$text" > "$line"; printf '%s\n' "$text" > "$jr"; echo "$ie exit-code" > "$st/sys.$u.run" ;;
              noline) printf '%s\n' "$text" > "$jr"; echo "$ie success" > "$st/sys.$u.run" ;;
              hang) : > "$st/sys.$u.job"; put "$u" "static activating" ;;
              dep) ;;
            esac ;;
          *) exit 0 ;;
        esac
        [ -n "${kill_after:-}" ] && kill -TERM "$PPID"
        exit 0""",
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
        self.user = self.home / ".config/systemd/user"
        self.user_copies()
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

    def idx(self, line):
        return self.lines().index(line)

    def user_copies(self):
        """The user-unit copies install-checks.sh leaves: the five, and one check that stays a user unit."""
        for n in (*MIGRATED, "gs-auth"):
            (self.user / f"palace-check-{n}.service").write_text("x\n")
            (self.user / f"palace-check-{n}.timer").write_text("x\n")
            w = self.user / "timers.target.wants" / f"palace-check-{n}.timer"
            if not w.is_symlink():
                w.symlink_to(self.user / f"palace-check-{n}.timer")

    def reset(self):
        """Between subtests: no stub state, no line dir, an empty log and every user copy back (a subtest whose install
        wrongly succeeded removed them, and must not fail the next one)."""
        shutil.rmtree(self.tmp / "state", ignore_errors=True)
        shutil.rmtree(self.home / ".local/state/checks", ignore_errors=True)
        self.log.write_text("")
        self.user_copies()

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

    def assert_rolled_back(self, n):
        self.assertEqual(self.timers_enabled(n), (False, True))
        self.assertTrue((self.user / f"palace-check-{n}.timer").exists())
        log = self.lines()
        sys_off = log.index(f"systemctl disable --now palace-check-{n}.timer")
        sys_stop = log.index(f"systemctl stop palace-check-{n}.service")
        user_on = log.index(f"systemctl --user -M tester@ enable --now palace-check-{n}.timer")
        self.assertLess(sys_off, sys_stop)
        self.assertLess(sys_stop, user_on)  # the system side is proven stopped before the user side comes back
        # and the user timer is confirmed enabled AND active after it
        self.assertIn(f"systemctl --user -M tester@ is-enabled palace-check-{n}.timer", log[user_on:])
        self.assertIn(f"systemctl --user -M tester@ is-active palace-check-{n}.timer", log[user_on:])

    # --- the whole run

    def test_the_whole_run_probes_installs_proves_runs_then_moves_each_timer(self):
        r = self.run_installer(*MIGRATED)
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.lines()
        first_install = next(i for i, x in enumerate(log) if x.startswith("install -o root"))
        probes = [i for i, x in enumerate(log) if x.startswith("systemd-run")]
        self.assertEqual(len(probes), len(MIGRATED) + 3)  # one write probe each, and a needle probe for the three
        self.assertLess(max(probes), first_install)  # every probe before any file is installed
        vfiles = next(i for i, x in enumerate(log) if x.startswith("runuser") and "palace-vault-files.sh" in x)
        self.assertLess(vfiles, min(probes))  # the runtime files are checked and made before the probes
        controls = [i for i, x in enumerate(log) if x.startswith("runuser -u tester -- /bin/sh -c for f")]
        self.assertEqual(len(controls), len(MIGRATED))  # a positive control before each write probe
        self.assertTrue(any(x.endswith("/etc/systemd/system/palace-vault-files.service") for x in log))
        self.assertTrue(any(x.startswith("install -o root -g root -m 0755 ") and
                            x.endswith(" /usr/local/libexec/palace-checks/palace-vault-files.sh") for x in log))
        for n in MIGRATED:  # the proof reads root's journal for exactly that unit and invocation; nothing is written
            self.assertTrue(any(x.startswith("journalctl -o cat --no-pager _SYSTEMD_UNIT=palace-check-" + n + ".service "
                                             "_SYSTEMD_INVOCATION_ID=") for x in log), n)
        self.assertEqual(sorted(p.name for p in (self.home / ".local/state/checks").iterdir()),
                         sorted({"palace-backup.line", "palace-secrets.line", "palace-secret-drawers.line",
                                 "palace-refile-zero.line", "palace-unit-drift.line"}))
        reload_ = log.index("systemctl daemon-reload")
        shows = [i for i, x in enumerate(log) if x.startswith("systemctl show palace-") and "FragmentPath" in x]
        self.assertEqual(len(shows), 2 * len(MIGRATED) + 1)  # the service and timer of each, and palace-vault-files
        self.assertLess(reload_, min(shows))
        prev = max(shows)
        for n in MIGRATED:
            user_off = log.index(f"systemctl --user -M tester@ disable --now palace-check-{n}.timer")
            sys_on = log.index(f"systemctl enable --now palace-check-{n}.timer")
            run = log.index(f"systemctl start --no-block palace-check-{n}.service")
            with self.subTest(check=n):
                self.assertLess(prev, user_off)  # proven units first, then one check at a time
                self.assertLess(user_off, sys_on)
                self.assertLess(sys_on, run)
                self.assertFalse((self.user / f"palace-check-{n}.service").exists())
                self.assertFalse((self.user / f"palace-check-{n}.timer").exists())
                self.assertFalse((self.user / "timers.target.wants" / f"palace-check-{n}.timer").is_symlink())
                self.assertIn(f"{n}: the first run succeeded and wrote its line", r.stdout)
            prev = run
        self.assert_exactly_one(*MIGRATED)
        self.assertIn("palace-secrets' takes about 45-50 min", r.stdout.splitlines()[0])  # said up front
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
                     "-p EnvironmentFile=/etc/palace-checks/env",
                     f"-p ReadWritePaths={self.home}/.local/state/checks \"-{self.home}/.config/Bitwarden CLI\" "
                     "-/run/user/4242/vault-cli.lock -/run/user/4242/vault-calls.log"):
            self.assertIn(want, probe)
            self.assertIn(want, needle)
        self.assertNotIn("@", probe.split(" /bin/sh ")[0])
        self.assertIn("needle_probe.py", needle)
        self.assertIn("needles load in the sandbox (needles=5 configured=5 control=1)", r.stdout)
        self.assertIn(f"runuser -u tester -- mkdir -p -m 0700 {self.home}/.local/state/checks "
                      f"{self.home}/.local/state/palace-secrets", self.lines())

    def test_the_line_each_check_writes_is_the_one_waited_for(self):
        src = INSTALLER.read_text(encoding="utf-8")
        a = src.index("line_of() {")
        fn = src[a: src.index("\n}\n", a) + 3]
        scripts = {"palace-backup": "palace_backup.py", "palace-backup-integrity": "palace_backup.py",
                   "palace-secrets": "palace_secrets.py", "refile-zero": "refile_zero.py", "secret-drawers": "secret_drawers.py",
                   "unit-drift": "unit_drift.py", "nvme-endurance": "nvme_endurance.py",
                   "roadmap-sync": "roadmap_sync.py"}
        for n, s in scripts.items():
            with self.subTest(check=n):
                name = re.search(r'^NAME = "([a-z-]+)"', (CHECKS / s).read_text(encoding="utf-8"), re.M).group(1)
                got = subprocess.run(["bash", "-c", fn + f"line_of {n}"], capture_output=True, text=True).stdout.strip()
                self.assertEqual(got, f"{name}.line")

    # --- preconditions

    def test_a_different_configured_line_dir_is_refused(self):
        self.env_file.write_text("PALACE_CHECKS_DIR=/elsewhere\n")
        r = self.run_installer("unit-drift")
        self.assertEqual(r.returncode, 4)
        self.assertIn("PALACE_CHECKS_DIR must be", r.stderr)
        self.assertTrue(self.no_install())
        self.env_file.unlink()
        self.assertEqual(self.run_installer("unit-drift").returncode, 4)

    def test_the_root_copy_is_made_before_any_probe_and_a_symlinked_source_is_refused(self):
        r = self.run_installer("unit-drift")
        self.assertEqual(r.returncode, 0, r.stderr)
        copy = self.tmp / "etc/palace-checks/env"
        self.assertEqual(copy.read_text(), self.env_file.read_text())
        log = self.lines()
        made = next(i for i, x in enumerate(log) if x.startswith("python3 -I ") and " ensure " in x)
        self.assertLess(made, min(i for i, x in enumerate(log) if x.startswith("systemd-run")))
        self.assertIn(f"--src {self.env_file} --dest /etc/palace-checks/env --src-uid 4242", log[made])
        # a symlink at the account's file: refused, nothing installed
        shutil.rmtree(self.tmp / "etc")
        self.reset()
        real = self.tmp / "planted"
        real.write_text(self.env_file.read_text())
        self.env_file.unlink()
        self.env_file.symlink_to(real)
        r = self.run_installer("unit-drift")
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("could not be made from", r.stderr)
        self.assertFalse(copy.exists())
        self.assertTrue(self.no_install())

    def test_the_line_dir_is_read_from_the_root_copy_which_is_never_overwritten(self):
        etc = self.tmp / "etc/palace-checks"
        etc.mkdir(parents=True, mode=0o700)
        copy = etc / "env"
        copy.write_text("PALACE_CHECKS_DIR=/elsewhere\n")
        copy.chmod(0o600)
        r = self.run_installer("unit-drift")  # the account's copy names the right dir; root's copy is what counts
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("PALACE_CHECKS_DIR must be", r.stderr)
        self.assertEqual(copy.read_text(), "PALACE_CHECKS_DIR=/elsewhere\n")
        self.assertTrue(self.no_install())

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
        self.assertEqual(self.run_installer("unit-drift", PALACE_INSTALL_RUN_CAP_S="2h").returncode, 2)
        self.assertTrue(self.no_install())

    # --- the runtime files

    def test_a_symlink_at_either_runtime_file_stops_the_install_before_any_file(self):
        for name in ("vault-cli.lock", "vault-calls.log"):
            with self.subTest(name=name):
                run = self.tmp / "run"
                shutil.rmtree(run, ignore_errors=True)
                run.mkdir()
                (run / "bw-session-token").write_text("fake\n")
                (run / name).symlink_to(run / "bw-session-token")
                self.reset()
                r = self.run_installer("unit-drift", "secret-drawers")
                self.assertEqual(r.returncode, 1)
                self.assertIn("refusing", r.stderr)
                self.assertIn("not plain files", r.stderr)
                self.assertTrue(self.no_install())
                self.assertFalse(any(x.startswith("systemd-run") for x in self.lines()))
                self.assertEqual((run / "bw-session-token").read_text(), "fake\n")

    def test_the_runtime_files_are_made_when_missing(self):
        (self.tmp / "run").mkdir()
        r = self.run_installer("secret-drawers")
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in ("vault-cli.lock", "vault-calls.log"):
            self.assertTrue((self.tmp / "run" / name).is_file())

    def test_a_check_with_no_vault_path_gets_no_vault_files_unit(self):
        r = self.run_installer("unit-drift", "palace-backup", STUB_VAULT="none")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sum(x.startswith("systemd-run") for x in self.lines()), 2)
        self.assertFalse(any("palace-vault-files" in x for x in self.lines()))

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
                self.reset()
                r = self.run_installer("unit-drift", "secret-drawers", STUB_VAULT=vault)
                self.assertEqual(r.returncode, 1)
                self.assertIn("secret-drawers: the needle probe failed in the sandbox", r.stderr)
                self.assertTrue(self.no_install())

    # --- the installed unit

    def test_a_drop_in_dir_is_refused_before_any_change(self):
        # the dir test reads /etc/systemd/system, which the stubs cannot fake: the effective-unit check covers it
        src = INSTALLER.read_text(encoding="utf-8")
        self.assertIn('"$dest/palace-check-$n.service.d" "$dest/palace-check-$n.timer.d" "$dest/$vf.d"', src)
        self.assertLess(src.index('palace-check-$n.service.d"'), src.index("sandbox_selfcheck \""))

    def test_a_drop_in_on_an_installed_unit_keeps_the_timers_off(self):
        for unit in ("palace-check-unit-drift.service", "palace-vault-files.service"):
            with self.subTest(unit=unit):
                self.reset()
                r = self.run_installer(*MIGRATED, STUB_DROPIN=f"/run/systemd/system/{unit}.d/x.conf", STUB_DROPIN_UNIT=unit)
                self.assertEqual(r.returncode, 1)
                self.assertIn("has drop-ins", r.stderr)
                self.assertFalse(any(x.startswith(("systemctl enable", "systemctl --user")) for x in self.lines()
                                     if "show -p Version" not in x))
                self.assert_exactly_one(*MIGRATED)

    # --- moving the timers: exactly one enabled, whatever fails

    def test_a_running_user_run_is_stopped_before_the_system_timer_starts(self):
        r = self.run_installer("palace-secrets", STUB_USER_SVC="activating")
        self.assertEqual(r.returncode, 0, r.stderr)
        stop = self.idx("systemctl --user -M tester@ stop palace-check-palace-secrets.service")
        self.assertLess(stop, self.idx("systemctl enable --now palace-check-palace-secrets.timer"))
        self.assertIn("still activating", r.stderr)
        self.assert_exactly_one("palace-secrets")

    def test_a_user_run_that_will_not_stop_gives_the_check_back_to_its_user_timer(self):
        r = self.run_installer("palace-secrets", STUB_USER_SVC="active",
                               STUB_USER_STOP_FAIL="palace-check-palace-secrets.service")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the user run would not stop", r.stderr)
        self.assertNotIn("systemctl enable --now palace-check-palace-secrets.timer", self.lines())
        self.assert_rolled_back("palace-secrets")

    def test_a_user_stop_or_disable_that_says_ok_but_changes_nothing_is_not_trusted(self):
        for unit, env, msg in (
            ("palace-check-palace-secrets.service", {"STUB_USER_SVC": "active"}, "the user run is active, not stopped"),
            ("palace-check-palace-secrets.timer", {}, "the user timer is enabled"),
        ):
            with self.subTest(unit=unit):
                self.reset()
                r = self.run_installer("palace-secrets", STUB_USER_NOOP=unit, **env)
                self.assertEqual(r.returncode, 1)
                self.assertIn(msg, r.stderr)
                self.assertNotIn("systemctl enable --now palace-check-palace-secrets.timer", self.lines())
                self.assertFalse(self.timers_enabled("palace-secrets")[0])
                self.assertTrue((self.user / "palace-check-palace-secrets.timer").exists())

    def test_a_user_timer_that_will_not_disable_leaves_it_and_no_system_timer(self):
        r = self.run_installer("unit-drift", STUB_USER_DISABLE_FAIL="palace-check-unit-drift.timer")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("systemctl enable --now palace-check-unit-drift.timer", self.lines())
        self.assert_exactly_one("unit-drift")

    def test_a_user_state_query_that_does_not_answer_is_never_read_as_stopped(self):
        for mode in ("err", "empty", "junk"):
            for unit in ("palace-check-unit-drift.service", "palace-check-unit-drift.timer"):
                with self.subTest(mode=mode, unit=unit):
                    self.reset()
                    r = self.run_installer("unit-drift", STUB_USER_QUERY=mode, STUB_USER_QUERY_UNIT=unit)
                    self.assertEqual(r.returncode, 1)
                    self.assertIn("the user manager did not say whether", r.stderr)
                    self.assertNotIn("systemctl enable --now palace-check-unit-drift.timer", self.lines())
                    self.assertFalse(self.timers_enabled("unit-drift")[0])
                    if unit.endswith(".service"):
                        self.assert_rolled_back("unit-drift")
                    else:  # the timer's own state cannot be confirmed: said loudly, never claimed
                        self.assertIn("NEITHER TIMER IS ENABLED", r.stderr)

    def test_a_system_timer_that_does_not_come_up_gives_the_check_back_to_its_user_timer(self):
        r = self.run_installer(*MIGRATED, STUB_SYS_ENABLE_FAIL="palace-check-secret-drawers.timer")
        self.assertEqual(r.returncode, 1)
        self.assertIn("secret-drawers: the system timer did not come up", r.stderr)
        self.assertIn("secret-drawers: rolled back", r.stderr)
        self.assert_exactly_one(*MIGRATED)
        order = list(MIGRATED)
        for n in order[: order.index("secret-drawers")]:
            self.assertEqual(self.timers_enabled(n), (True, False), n)
        self.assert_rolled_back("secret-drawers")
        for n in order[order.index("secret-drawers") + 1:]:
            self.assertEqual(self.timers_enabled(n), (False, True), n)

    def test_a_system_timer_that_says_ok_but_is_not_up_is_not_trusted(self):
        for state in ("enabled inactive", "disabled active"):
            with self.subTest(state=state):
                self.reset()
                r = self.run_installer("unit-drift", STUB_SYS_ENABLE_STATE_UNIT="palace-check-unit-drift.timer",
                                       STUB_SYS_ENABLE_STATE=state)
                self.assertEqual(r.returncode, 1)
                self.assertIn("unit-drift: the system timer did not come up", r.stderr)
                self.assert_rolled_back("unit-drift")

    # --- the real unit's first run

    def test_a_first_run_that_fails_rolls_the_check_back(self):
        for mode, msg in (("fail", "ended with Result=exit-code"), ("noline", "is not a regular file"),
                          ("dep", "never started"), ("hang", "did not end within 0s")):
            with self.subTest(mode=mode):
                self.reset()
                r = self.run_installer("unit-drift", STUB_RUN=mode, PALACE_INSTALL_RUN_CAP_S="0")
                self.assertEqual(r.returncode, 1)
                self.assertIn(msg, r.stderr)
                self.assert_rolled_back("unit-drift")
                self.assertTrue((self.user / "palace-check-unit-drift.service").exists())

    def test_an_old_line_does_not_count_as_the_first_run(self):
        line = self.home / ".local/state/checks/palace-unit-drift.line"
        line.parent.mkdir(parents=True)
        line.write_text("CHECK palace-unit-drift ok · old\n")
        r = self.run_installer("unit-drift", STUB_RUN="stale")  # the journal holds the old text, the file is not rewritten
        self.assertEqual(r.returncode, 1)
        self.assertIn("wrote no new", r.stderr)

    # --- rollback: the system side proven stopped first

    def test_a_system_service_that_will_not_stop_still_gets_the_user_timer_back(self):
        # the system timer is proven off: two timers are worse only if both are enabled, and neither is worse still
        for env in ({"STUB_SYS_STOP_FAIL": "palace-check-unit-drift.service"},
                    {"STUB_SYS_SVC_AFTER_STOP": "maintenance"}, {"STUB_SYS_SVC_AFTER_STOP": "deactivating"}):
            with self.subTest(env=env):
                self.reset()
                r = self.run_installer("unit-drift", STUB_RUN="fail", **env)
                self.assertEqual(r.returncode, 1)
                self.assertIn("unit-drift: the system timer is off but its service could not be proven stopped", r.stderr)
                self.assertIn("unit-drift: rolled back", r.stderr)
                self.assertEqual(self.timers_enabled("unit-drift"), (False, True))

    def test_a_system_timer_that_will_not_disable_stays_the_one_timer(self):
        r = self.run_installer("unit-drift", STUB_RUN="fail", STUB_SYS_DISABLE_FAIL="palace-check-unit-drift.timer")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the system timer could not be proven disabled and inactive, so the user timer stays off", r.stderr)
        self.assertEqual(self.timers_enabled("unit-drift"), (True, False))

    def test_a_user_timer_that_will_not_come_back_is_said_loudly(self):
        r = self.run_installer("unit-drift", STUB_RUN="fail", STUB_USER_ENABLE_FAIL="palace-check-unit-drift.timer")
        self.assertEqual(r.returncode, 1)
        self.assertIn("NEITHER TIMER IS ENABLED", r.stderr)
        self.assertFalse(self.timers_enabled("unit-drift")[0])  # never both

    # --- an interruption mid-move rolls back

    def test_a_signal_mid_move_rolls_the_check_back(self):
        for point in ("sys enable --now palace-check-unit-drift.timer",
                      "sys start --no-block palace-check-unit-drift.service"):
            with self.subTest(point=point):
                self.reset()
                r = self.run_installer("unit-drift", STUB_KILL_ON=point, STUB_RUN="hang")
                self.assertEqual(r.returncode, 143)
                self.assertIn("unit-drift: stopped mid-move (exit 143): rolling back", r.stderr)
                self.assert_rolled_back("unit-drift")
                self.assertEqual(list((self.tmp / "varlib").iterdir()), [])

    def test_a_check_with_no_user_copy_that_fails_says_plainly_it_has_no_timer(self):
        for f in self.user.glob("palace-check-unit-drift.*"):
            f.unlink()
        (self.user / "timers.target.wants" / "palace-check-unit-drift.timer").unlink()
        r = self.run_installer("unit-drift", STUB_RUN="fail")
        self.assertEqual(r.returncode, 1)
        self.assertIn("unit-drift: rolled back to no timer: it had no user timer to restore", r.stderr)
        self.assertEqual(self.timers_enabled("unit-drift"), (False, False))

    # --- the first run bound to its invocation, by root's journal

    def test_a_line_the_journal_does_not_hold_for_that_run_is_not_proof(self):
        for mode, msg in (("nojournal", "the journal holds no CHECK palace-unit-drift line for invocation"),
                          ("mismatch", "is not the line invocation"),
                          ("twolines", "more than one CHECK palace-unit-drift line"),
                          ("symlink", "is not a regular file (a symlink?)"),
                          ("future", "is dated in the future")):
            with self.subTest(mode=mode):
                self.reset()
                r = self.run_installer("unit-drift", STUB_RUN=mode)
                self.assertEqual(r.returncode, 1)
                self.assertIn(msg, r.stderr)
                self.assert_rolled_back("unit-drift")

    def test_a_check_line_that_arrives_late_is_counted(self):
        # the first read finds one CHECK line, the next two: the install must refuse (xreview #394 r5)
        r = self.run_installer("unit-drift", STUB_RUN="late")
        self.assertEqual(r.returncode, 1)
        self.assertIn("more than one CHECK palace-unit-drift line", r.stderr)
        self.assert_rolled_back("unit-drift")

    def test_a_count_that_never_settles_is_refused(self):
        r = self.run_installer("unit-drift", STUB_RUN="growing")
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not settle within 30s", r.stderr)
        self.assert_rolled_back("unit-drift")

    def test_the_lines_are_counted_only_after_pid_1_logged_the_end(self):
        r = self.run_installer("unit-drift", STUB_RUN="noend")
        self.assertEqual(r.returncode, 1)
        self.assertIn("systemd logged no end of invocation", r.stderr)
        self.assertFalse(any("_SYSTEMD_UNIT=" in x for x in self.lines()))  # never counted before the end
        self.assert_rolled_back("unit-drift")

    def test_a_journal_query_that_fails_is_not_read(self):
        # journalctl prints the matching entries and then exits 1: neither an end nor a count (xreview #394 r6)
        for where, msg in (("end", "journalctl failed reading the end of invocation"),
                           ("read", "journalctl failed reading the CHECK palace-unit-drift lines of invocation")):
            with self.subTest(where=where):
                self.reset()
                r = self.run_installer("unit-drift", STUB_JOURNAL_FAIL=where)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn(msg, r.stderr)
                self.assert_rolled_back("unit-drift")
                if where == "end":
                    self.assertFalse(any("_SYSTEMD_UNIT=" in x for x in self.lines()))

    def test_the_count_is_read_twice_after_the_end(self):
        r = self.run_installer("unit-drift")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.lines()
        end = [i for i, x in enumerate(log) if x.startswith("journalctl -o cat --no-pager _PID=1 UNIT=palace-check-unit-drift.service ")]
        reads = [i for i, x in enumerate(log) if x.startswith("journalctl -o cat --no-pager _SYSTEMD_UNIT=palace-check-unit-drift.service ")]
        self.assertTrue(end)
        self.assertIn("MESSAGE_ID=39f53479d3a045ac8e11786248231fbf MESSAGE_ID=7ad2d189f7e94e70a38c781354912448", log[end[0]])
        self.assertGreaterEqual(len(reads), 2)
        self.assertLess(max(end), min(reads))
        self.assertIn("sleep 2", INSTALLER.read_text(encoding="utf-8"))

    def test_a_future_dated_old_line_is_not_a_new_one(self):
        line = self.home / ".local/state/checks/palace-unit-drift.line"
        line.parent.mkdir(parents=True)
        line.write_text("CHECK palace-unit-drift ok · old\n")
        os.utime(line, (line.stat().st_atime, line.stat().st_mtime + 86400))
        r = self.run_installer("unit-drift", STUB_RUN="stale")
        self.assertEqual(r.returncode, 1)
        self.assertIn("dated in the future", r.stderr)

    def test_the_two_backup_checks_cannot_prove_each_other(self):
        # one line file, two units: the integrity run's own journal entry is required, not the backup's
        r = self.run_installer("palace-backup", "palace-backup-integrity", STUB_RUN="nojournal",
                               STUB_RUN_UNIT="palace-check-palace-backup-integrity.service")
        self.assertEqual(r.returncode, 1)
        self.assertIn("palace-backup-integrity: the journal holds no CHECK palace-backup line", r.stderr)
        self.assertEqual(self.timers_enabled("palace-backup"), (True, False))
        self.assert_rolled_back("palace-backup-integrity")

    def test_a_check_whose_stdout_does_not_reach_the_journal_keeps_the_timers_off(self):
        r = self.run_installer("unit-drift", STUB_STDOUT_UNIT="palace-check-unit-drift.service", STUB_STDOUT="null")
        self.assertEqual(r.returncode, 1)
        self.assertIn("logs stdout to 'null', not the journal", r.stderr)
        self.assertNotIn("systemctl enable --now palace-check-unit-drift.timer", self.lines())
        self.assert_exactly_one("unit-drift")

    # --- the installed helper

    def test_a_helper_that_is_not_roots_or_not_the_reviewed_one_keeps_the_timers_off(self):
        for env, msg in (({"STUB_HELPER_STAT": "bad"}, "palace-vault-files.sh is not root's 0755"),
                         ({"STUB_HELPER_DIR_STAT": "bad"}, "palace-checks is not root's 0755"),
                         ({"STUB_HELPER_CMP": "1"}, "differs from the repo's")):
            with self.subTest(env=env):
                self.reset()
                r = self.run_installer("secret-drawers", **env)
                self.assertEqual(r.returncode, 1)
                self.assertIn(msg, r.stderr)
                self.assertFalse(any(x.startswith(("systemctl enable", "systemctl --user -M tester@ disable")) for x in self.lines()))
                self.assert_exactly_one("secret-drawers")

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
