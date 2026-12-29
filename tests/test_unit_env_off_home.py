"""System units load their environment from root-owned /etc, never from the account's home (raven 103 b, Flow 01969745).

A system unit's EnvironmentFile= (and LoadCredential=) is read by PID 1 as root before User= applies. A path under the
account's home is one the account can replace with a symlink, and root then reads whatever it points at into the
unit's environment, or logs a rejected line of it to the journal. Removing a sudo restart does not close it: with
Restart=always the account kills its own daemon and systemd re-reads the file as root about 10 s later.

- Every system unit in this repo names its EnvironmentFile under /etc and nothing under /home, %h, @HOME@ or ~.
  The user units (installed into ~/.config/systemd/user, read by the account's own manager as the account) stay
  allowed: outline-mine and slack-mine, and the checks install-checks.sh installs.
- scripts/systemd/root_env.py makes the /etc copy from the account's file when it is absent, as both installers do:
  never through a symlink, never from a file the account does not own, never over an existing file, never printing a
  value.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SYS = ROOT / "scripts" / "systemd"
HELPER = SYS / "root_env.py"

# Units read by the account's own user manager (installed into ~/.config/systemd/user): %h there is the account's
# home and the account reads it, so it may name a file there. Every other unit file is treated as a system unit.
USER_MINES = ("palace-outline-mine.service", "palace-slack-mine.service", "palace-calls-mine.service",
              "palace-share-mine.service")
CRED_KEYS = ("EnvironmentFile", "LoadCredential", "LoadCredentialEncrypted", "SetCredentialEncrypted",
             "ImportCredential")
HOME_LIKE = re.compile(r"(^|[\s=:-])(/home/|/root/|%h|@HOME@|~)")


def unit_files() -> list[Path]:
    found = sorted(ROOT.glob("*.service")) + sorted((ROOT / "scripts").rglob("*.service")) \
        + sorted((ROOT / "scripts").rglob("*.service.in"))
    return [p for p in found if ".venv" not in p.parts and "node_modules" not in p.parts]


def user_units() -> set[Path]:
    """install-checks.sh's rule (a palace-check-*.service with no .service.in is a user unit) and the four mines."""
    out = {SYS / n for n in USER_MINES}
    out |= {p for p in SYS.glob("palace-check-*.service") if not (SYS / f"{p.name}.in").exists()}
    return out


def system_units() -> list[Path]:
    users = user_units()
    return [p for p in unit_files() if p not in users]


# The installers' own sets, read from them, so a template added later is covered without editing this file.
CHECKS_INSTALLER = SYS / "install-system-checks.sh"
CHECKS_GLOB_LINE = 'for f in "$here"/palace-check-*.service.in; do'
DAEMON_INSTALLER = SYS / "install_daemon_unit.py"


def installed_check_templates() -> list[Path]:
    """What install-system-checks.sh installs when it is given no names: every palace-check-*.service.in."""
    return sorted(SYS.glob("palace-check-*.service.in"))


def daemon_installer_unit() -> Path:
    """The repo unit install_daemon_unit.py writes (its ``UNIT``, relative to the repo root)."""
    for ln in DAEMON_INSTALLER.read_text(encoding="utf-8").splitlines():
        if ln.startswith("UNIT = "):
            return ROOT / ln.split("=", 1)[1].strip().strip('"').strip("'")
    raise AssertionError("install_daemon_unit.py names no UNIT")


def keyed(path: Path, keys) -> list[tuple[str, str]]:
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        ln = raw.strip()
        if not ln or ln[0] in "#;" or "=" not in ln:
            continue
        k, v = (p.strip() for p in ln.split("=", 1))
        if k in keys:
            out.append((k, v))
    return out


class SystemUnitsLoadNothingFromHome(unittest.TestCase):
    def test_the_scan_sees_the_units_it_must(self):
        names = {p.name for p in system_units()}
        for must in ("palace-daemon.service", "palace-check-palace-secrets.service.in",
                     "palace-check-secret-drawers.service.in", "palace-check-unit-drift.service.in",
                     "palace-check-palace-backup.service.in", "palace-check-palace-backup-integrity.service.in",
                     "palace-check-roadmap-sync.service.in", "palace-nvme-smart.service",
                     "syncthing-keepalive.service"):
            self.assertIn(must, names)
        self.assertFalse({p.name for p in user_units()} & names)

    def test_no_system_unit_loads_an_env_file_or_credential_from_a_home(self):
        for p in system_units():
            for k, v in keyed(p, CRED_KEYS):
                with self.subTest(unit=p.name, key=k):
                    self.assertIsNone(HOME_LIKE.search(v), f"{p.name}: {k}={v} is under a home")

    def test_every_system_env_file_is_under_etc(self):
        for p in system_units():
            for _k, v in keyed(p, ("EnvironmentFile",)):
                with self.subTest(unit=p.name):
                    self.assertTrue(v.lstrip("-").startswith("/etc/"), f"{p.name}: EnvironmentFile={v}")

    def test_the_checks_installer_still_finds_its_templates_by_glob(self):
        # installed_check_templates() mirrors this line; if the installer stops globbing, this must be revisited.
        self.assertIn(CHECKS_GLOB_LINE, CHECKS_INSTALLER.read_text(encoding="utf-8"))

    def test_every_unit_an_installer_installs_is_scanned_as_a_system_unit(self):
        scanned = set(system_units())
        for p in [daemon_installer_unit(), *installed_check_templates()]:
            with self.subTest(unit=p.name):
                self.assertIn(p, scanned)

    def test_the_daemon_and_every_installed_check_name_their_etc_files(self):
        self.assertEqual(keyed(daemon_installer_unit(), ("EnvironmentFile",)),
                         [("EnvironmentFile", "/etc/palace-daemon/env")])
        with_env = []
        for p in installed_check_templates():
            env = keyed(p, ("EnvironmentFile",))
            with self.subTest(template=p.name):
                self.assertIn(env, ([], [("EnvironmentFile", "/etc/palace-checks/env")]))
            if env:
                with_env.append(p.name)
        # Today seven load the checks' env file (nvme-endurance loads none); a later template only adds to this.
        self.assertGreaterEqual(len(with_env), 7, with_env)

    def test_the_docs_list_every_installed_check(self):
        checks_md = (ROOT / "docs" / "CHECKS.md").read_text(encoding="utf-8")
        for p in installed_check_templates():
            timer = p.name.replace(".service.in", ".timer")
            with self.subTest(timer=timer):
                self.assertIn(timer, checks_md)

    def test_a_home_path_is_caught(self):  # the scan's positive control
        for v in ("/home/jp/.config/palace-daemon/env", "%h/.config/x/env", "@HOME@/.config/x", "-/home/jp/e",
                  "key:/home/jp/k", "~/.config/e", "/root/env"):
            with self.subTest(v=v):
                self.assertIsNotNone(HOME_LIKE.search(v))
        for v in ("/etc/palace-daemon/env", "-/etc/palace-checks/env", "key:/etc/credstore/k"):
            with self.subTest(v=v):
                self.assertIsNone(HOME_LIKE.search(v))

    def test_a_user_unit_carries_no_user_line(self):
        for p in sorted(user_units()):
            with self.subTest(unit=p.name):
                self.assertTrue(p.exists())
                self.assertEqual(keyed(p, ("User",)), [], "a unit with User= is a system unit")


def _load_helper():
    spec = importlib.util.spec_from_file_location("root_env", HELPER)
    mod = importlib.util.module_from_spec(spec)
    dwb, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = dwb
    return mod


# A fake key, built at run time so no credential-shaped literal sits in the source.
KEY_NAME = "PALACE_API_KEY"
FAKE = "-".join(("fake", "value", "built", "for", "this", "test"))
SECRET = f"{KEY_NAME}={FAKE}\nPALACE_CHECKS_DIR=/srv/checks\n"


class RootEnvCopy(unittest.TestCase):
    def setUp(self):
        self.re = _load_helper()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / "home" / ".config" / "palace-daemon" / "env"
        self.src.parent.mkdir(parents=True)
        self.src.write_text(SECRET)
        self.etc = self.tmp / "etc"
        self.etc.mkdir()
        self.dest = self.etc / "palace-daemon" / "env"
        self.me = (os.getuid(), os.getgid())

    def ensure(self, src=None, uid=None):
        return self.re.ensure(src or self.src, self.dest, os.getuid() if uid is None else uid, owner=self.me)

    def test_an_absent_copy_is_made_0600_in_a_0700_dir_with_the_same_bytes(self):
        self.assertEqual(self.ensure(), "created")
        self.assertEqual(self.dest.read_text(), SECRET)
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.dest.parent.stat().st_mode), 0o700)
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["env"])  # no temp file left

    def test_an_existing_copy_is_never_overwritten(self):
        self.ensure()
        self.src.write_text(f"{KEY_NAME}={FAKE[::-1]}\n")  # rotated in the home copy only
        self.assertEqual(self.ensure(), "kept")
        self.assertEqual(self.dest.read_text(), SECRET)

    def test_a_symlinked_source_is_refused(self):
        target = self.tmp / "elsewhere"
        target.write_text("ROOT_ONLY=1\n")
        link = self.src.with_name("link")
        link.symlink_to(target)
        with self.assertRaises(self.re.RootEnvError):
            self.ensure(src=link)
        self.assertFalse(self.dest.exists())

    def test_a_source_that_is_not_a_regular_file_is_refused(self):
        d = self.src.with_name("dir")
        d.mkdir()
        fifo = self.src.with_name("fifo")
        os.mkfifo(fifo)
        for bad in (d, fifo, self.src.with_name("missing")):
            with self.subTest(src=bad.name), self.assertRaises(self.re.RootEnvError):
                self.ensure(src=bad)
        self.assertFalse(self.dest.exists())

    def test_a_source_another_account_owns_is_refused(self):
        with self.assertRaises(self.re.RootEnvError):
            self.ensure(uid=os.getuid() + 1)
        self.assertFalse(self.dest.exists())

    def test_an_existing_copy_that_is_a_symlink_or_open_to_others_is_refused_untouched(self):
        self.dest.parent.mkdir(mode=0o700)
        target = self.tmp / "t"
        target.write_text("X=1\n")
        self.dest.symlink_to(target)
        with self.assertRaises(self.re.RootEnvError):
            self.ensure()
        self.assertTrue(self.dest.is_symlink())
        self.dest.unlink()
        self.dest.write_text("X=1\n")
        self.dest.chmod(0o644)
        with self.assertRaises(self.re.RootEnvError):
            self.ensure()
        self.assertEqual(self.dest.read_text(), "X=1\n")

    def test_a_dir_open_to_others_is_refused(self):
        self.dest.parent.mkdir(mode=0o755)
        self.dest.parent.chmod(0o755)
        with self.assertRaises(self.re.RootEnvError):
            self.ensure()
        self.assertFalse(self.dest.exists())

    def test_get_returns_only_an_allowlisted_key(self):
        self.ensure()
        self.assertEqual(self.re.get(self.dest, "PALACE_CHECKS_DIR"), "/srv/checks")
        with self.assertRaises(self.re.RootEnvError):
            self.re.get(self.dest, "PALACE_API_KEY")

    def test_the_cli_never_prints_a_value(self):
        for argv in (["ensure", "--src", str(self.src), "--dest", str(self.dest), "--src-uid", str(os.getuid()),
                      "--owner", f"{os.getuid()}:{os.getgid()}"],
                     ["ensure", "--src", str(self.src), "--dest", str(self.dest), "--src-uid", str(os.getuid()),
                      "--owner", f"{os.getuid()}:{os.getgid()}"],
                     ["get", "--dest", str(self.dest), "PALACE_API_KEY"]):
            with self.subTest(argv=argv[0]):
                r = subprocess.run([sys.executable, "-I", str(HELPER), *argv], capture_output=True, text=True,
                                   timeout=60)
                self.assertNotIn("fake-value", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 4)


class RootEnvLeavesNothingBehind(unittest.TestCase):
    """money r1 on pd#471, notes 3 and 6."""

    setUp = RootEnvCopy.setUp
    ensure = RootEnvCopy.ensure

    def test_get_on_a_file_that_is_not_utf8_is_refused_with_no_traceback_and_no_value(self):
        self.dest.parent.mkdir(mode=0o700)
        self.dest.write_bytes(f"{KEY_NAME}={FAKE}".encode() + b"\xff\xfe\nPALACE_CHECKS_DIR=/srv/checks\n")
        self.dest.chmod(0o600)
        r = subprocess.run([sys.executable, "-I", str(HELPER), "get", "--dest", str(self.dest), "PALACE_CHECKS_DIR"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 4)
        self.assertEqual(r.stdout, "")
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("fake-value", r.stderr)
        self.assertIn("UTF-8", r.stderr)

    def _stale(self, name=None):
        stale = self.dest.parent / (name or f".{self.dest.name}.{'0f' * 8}")
        stale.write_text(SECRET)
        stale.chmod(0o600)
        return stale

    def _near_misses(self):
        """Names a crash of this helper could not have left, and kinds it never makes: all must survive."""
        d = self.dest.parent
        target = self.tmp / "target"
        target.write_text("KEEP=1\n")
        made = {}
        for name in (f".{self.dest.name}.{'0f' * 4}", f".{self.dest.name}.{'0F' * 8}", f"{self.dest.name}.{'0f' * 8}",
                     f".{self.dest.name}x.{'0f' * 8}", f".{self.dest.name}.{'0f' * 8}.bak", "notes"):
            (d / name).write_text("KEEP=1\n")
            (d / name).chmod(0o600)
            made[name] = "file"
        (d / f".{self.dest.name}.{'1a' * 8}").symlink_to(target)
        made[f".{self.dest.name}.{'1a' * 8}"] = "link"
        (d / f".{self.dest.name}.{'2b' * 8}").mkdir(mode=0o700)
        made[f".{self.dest.name}.{'2b' * 8}"] = "dir"
        # Owner-private like a real temp copy, so only the name and the kind can save them, not the mode.
        for name, kind in made.items():
            if kind != "link":
                self.assertEqual(stat.S_IMODE(os.lstat(d / name).st_mode) & 0o077, 0, name)
        return made, target

    def _assert_survived(self, made, target):
        d = self.dest.parent
        for name, kind in made.items():
            with self.subTest(kept=name):
                p = d / name
                self.assertTrue(os.path.lexists(p))
                self.assertEqual(kind, "link" if p.is_symlink() else "dir" if p.is_dir() else "file")
        self.assertEqual(target.read_text(), "KEEP=1\n")

    def test_a_temp_copy_a_crash_left_is_removed_when_the_copy_is_made(self):
        self.dest.parent.mkdir(mode=0o700)
        stale = self._stale()
        made, target = self._near_misses()
        self.assertEqual(self.ensure(), "created")
        self.assertFalse(os.path.lexists(stale))
        self._assert_survived(made, target)
        self.assertEqual(self.dest.read_text(), SECRET)

    def test_a_temp_copy_a_crash_left_is_removed_when_the_copy_is_kept(self):
        self.ensure()
        stale = self._stale()
        made, target = self._near_misses()
        self.assertEqual(self.ensure(), "kept")
        self.assertFalse(os.path.lexists(stale))
        self._assert_survived(made, target)

    def test_a_kept_copy_never_reads_the_home_file(self):
        """Once /etc holds the copy, a rerun keeps it even with the home file gone (as after the runbook's trim)."""
        self.ensure()
        self.src.unlink()
        self.assertEqual(self.ensure(), "kept")
        self.assertEqual(self.dest.read_text(), SECRET)

    def test_a_temp_name_another_owner_holds_is_left_alone(self):
        self.dest.parent.mkdir(mode=0o700)
        stale = self._stale()
        swept = self.re._sweep_stale_temps(self.dest, (os.getuid() + 1, os.getgid()))
        self.assertEqual(swept, 0)
        self.assertTrue(stale.exists())


class BackupCheckNamesTheFileItLoads(unittest.TestCase):
    """money r1 on pd#471, note 7: the system unit loads /etc/palace-checks/env, so that is the file to fix."""

    def test_an_unset_backup_dir_names_the_root_env_file(self):
        spec = importlib.util.spec_from_file_location("check_palace_backup", ROOT / "scripts/checks/palace_backup.py")
        pbk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pbk)
        lines = []
        env = {k: v for k, v in os.environ.items() if k != "PALACE_BACKUP_DIR"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(pbk, "emit", side_effect=lambda _n, text: lines.append(text)):
            pbk.body(False)
        self.assertEqual(len(lines), 1)
        self.assertIn("/etc/palace-checks/env", lines[0])
        self.assertNotIn("~/.config/palace-checks/env", lines[0])


class DaemonInstallerMakesTheRootCopy(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("install_daemon_unit", SYS / "install_daemon_unit.py")
        self.idu = importlib.util.module_from_spec(spec)
        dwb, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            spec.loader.exec_module(self.idu)
        finally:
            sys.dont_write_bytecode = dwb
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        (self.root / "etc/systemd/system").mkdir(parents=True)
        self.src = self.tmp / "home-env"
        self.src.write_text(SECRET)
        fake = self.tmp / "systemctl"
        fake.write_text("#!/bin/sh\necho \"$@\" >> \"$0.calls\"\n[ \"$1\" = show ] && echo NeedDaemonReload=no\nexit 0\n")
        fake.chmod(0o755)
        self.fake = fake

    def main(self, *extra):
        argv = ["--root", str(self.root), "--systemctl", str(self.fake), "--backup-root", str(self.tmp / "b"),
                "--env-source", str(self.src), "--env-src-uid", str(os.getuid()),
                "--env-owner", f"{os.getuid()}:{os.getgid()}", *extra]
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = self.idu.main(argv)
        return rc, out.getvalue() + err.getvalue()

    def test_install_makes_the_root_copy_before_the_unit(self):
        rc, out = self.main()
        dest = self.root / "etc/palace-daemon/env"
        self.assertIn(rc, (0, 3), out)  # 3: the fake show reports no keys after, an effective change is fine here
        self.assertEqual(dest.read_text(), SECRET)
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        self.assertNotIn("fake-value", out)

    def test_a_symlinked_source_stops_the_install_before_anything_changes(self):
        link = self.tmp / "link"
        link.symlink_to(self.src)
        self.src = link
        rc, out = self.main()
        self.assertEqual(rc, 7, out)
        self.assertFalse((self.root / "etc/palace-daemon").exists())
        self.assertFalse((self.root / "etc/systemd/system/palace-daemon.service").exists())

    def test_an_already_installed_unit_still_gets_its_root_copy(self):
        unit = self.root / "etc/systemd/system/palace-daemon.service"
        unit.write_bytes(self.idu.REPO_UNIT.read_bytes())
        rc, out = self.main()
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.root / "etc/palace-daemon/env").read_text(), SECRET)


if __name__ == "__main__":
    unittest.main()
