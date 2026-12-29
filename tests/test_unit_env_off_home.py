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


# Where a system unit may load a credential from: root's own config, or systemd's credential stores. An allowlist, not
# a list of homes: an account's home can be anywhere (/srv/jp, /var/home/jp), CodeRabbit 5086390635 on pd#471.
CRED_DIRS = ("/etc/", "/run/credstore/", "/run/credstore.encrypted/")


def cred_path_ok(key: str, value: str) -> bool:
    """A system unit's credential setting names no file outside CRED_DIRS (EnvironmentFile: under /etc/ only)."""
    if key == "SetCredentialEncrypted":  # ID:DATA, the data inline: no file
        return True
    if key == "ImportCredential":  # a glob of credential names, never a path
        return "/" not in value
    if key == "EnvironmentFile":
        path, dirs = value.lstrip("-"), ("/etc/",)
    else:  # LoadCredential[Encrypted]=ID[:PATH]; a bare ID is looked up in the credential stores
        _cid, sep, path = value.partition(":")
        if not sep:
            return True
        dirs = CRED_DIRS
    return path.startswith("/") and os.path.normpath(path).startswith(dirs)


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

    def test_every_system_credential_path_is_under_etc_or_the_credstore(self):
        # CodeRabbit 5086390635 on pd#471: a home outside HOME_LIKE's prefixes (/srv/jp) is caught by an allowlist
        for p in system_units():
            for k, v in keyed(p, CRED_KEYS):
                with self.subTest(unit=p.name, key=k):
                    self.assertTrue(cred_path_ok(k, v), f"{p.name}: {k}={v}")

    def test_the_credential_allowlist_sees_a_nonstandard_home(self):  # its positive and negative controls
        for k, v in (("LoadCredential", "k:/srv/jp/secret"), ("EnvironmentFile", "/srv/jp/.config/env"),
                     ("EnvironmentFile", "-/var/home/jp/env"), ("LoadCredentialEncrypted", "k:/opt/jp/k.cred"),
                     ("LoadCredential", "k:relative/k"), ("LoadCredential", "k:/etc/../srv/jp/k")):
            with self.subTest(bad=f"{k}={v}"):
                self.assertFalse(cred_path_ok(k, v))
        for k, v in (("LoadCredential", "k:/etc/credstore/k"), ("EnvironmentFile", "-/etc/palace-checks/env"),
                     ("LoadCredential", "k"), ("LoadCredentialEncrypted", "k:/run/credstore.encrypted/k"),
                     ("ImportCredential", "palace.*"), ("SetCredentialEncrypted", "k:AAAA")):
            with self.subTest(ok=f"{k}={v}"):
                self.assertTrue(cred_path_ok(k, v))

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


# A command root runs must never write under the account's home: root follows a symlinked parent the account
# planted there, so the write lands wherever the account points it (money r2 on pd#471).
WRITERS = {"install", "cp", "mv", "tee", "rm", "ln", "mkdir", "chmod", "chown", "touch", "rsync", "dd", "truncate"}
SHELLS = {"sh", "bash", "dash"}
# Run another command with root's rights (CodeRabbit 5086390646 on pd#471): the scanner looks through the wrappers
# and flags a shell, eval, xargs or a find that acts, when the line names the account's paths.
WRAPPERS = {"env", "nice", "ionice", "timeout", "nohup", "command", "exec", "stdbuf", "setsid"}
FIND_ACTIONS = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
DOC_HOME = re.compile(r"(?<![\w/.])~|\$HOME\b|\$\{HOME\}|/home/|@HOME@|%h/")
# The installer's names for a path under the account's home, or in a directory the account owns (money r3).
SCRIPT_HOME = re.compile(r"\$\{?(home|userdir|checks|envfile|outside|res|marker|cleanup_files)\b")
SCRIPT_REDIRECT = re.compile(r">>?\s*\"?" + SCRIPT_HOME.pattern)
READERS = {"cat"}  # root reads the file and the script prints what it read
# A simple command starts at the line start, after && || ; | and inside $( ) or backticks.
_SEGMENT = re.compile(r"&&|\|\||[;|]|\$\(|`")
_LEAD = {"if", "then", "else", "elif", "do", "while", "until", "!", "local", "time"}


def _doc_lines(text: str) -> list[str]:
    """A doc's lines with quote markers and fences gone, each inline code span on one line."""
    lines = [re.sub(r"^\s*>\s?", "", ln) for ln in text.splitlines() if not ln.lstrip().startswith("```")]
    joined = re.sub(r"\\\n\s*", " ", "\n".join(lines))
    joined = re.sub(r"`[^`]*`", lambda m: m.group(0).replace("\n", " "), joined)
    return joined.splitlines()


def root_writes_in_doc(text: str) -> list[str]:
    """Each ``sudo`` command (up to the next pipe, ``;``, ``&&`` or code span end) that writes under a home."""
    found = []
    for line in _doc_lines(text):
        for m in re.finditer(r"(?<![\w-])sudo\s+([^`|;&\n]*)", line):
            words = m.group(1).split()
            while words and words[0].startswith("-"):
                if words[0] == "-u" and len(words) > 1 and words[1] != "root":
                    words = []  # runs as the account, not as root
                    break
                words = words[2:] if words[0] in ("-u", "-g") else words[1:]
            if not words:
                continue
            cmd = os.path.basename(words[0])
            writes = cmd in WRITERS or cmd in SHELLS or (cmd == "sed" and "-i" in words) or ">" in m.group(1)
            if writes and DOC_HOME.search(m.group(1)):
                found.append(m.group(0).strip())
    return found


def _commands(line: str):
    """The word lists of each simple command on a shell line, leading keywords, braces and assignments dropped."""
    for seg in _SEGMENT.split(line):
        words = seg.split()
        if words:
            words[0] = words[0].lstrip("({")
            if not words[0]:
                words = words[1:]
        while words and (words[0] in _LEAD or re.match(r"[A-Za-z_]\w*=", words[0])):
            words = words[1:]
        if words:
            yield words


def _unwrap(words: list[str]) -> list[str]:
    """The command a wrapper runs: ``timeout -k 5 60 rm …`` is ``rm …``, ``env A=1 nice -n 15 cp …`` is ``cp …``."""
    while words and os.path.basename(words[0]) in WRAPPERS:
        words = words[1:]
        while words and (words[0].startswith("-") or re.fullmatch(r"\d+(\.\d+)?[smhd]?", words[0])
                         or re.match(r"[A-Za-z_]\w*=", words[0])):
            words = words[1:]
    return words


def root_writes_in_script(text: str) -> list[str]:
    """Lines of a root-run shell script that write under the account's home, or read a file there that the script
    prints, other than through ``as_user``. Every command on the line counts, not only the first; a redirect counts
    even after ``as_user``, since root's shell opens it. A continued line is read whole; a command behind a wrapper
    is the command; a root shell or eval, a find that deletes or runs a command, or an xargs counts when it names
    the account's paths (an xargs takes them from its line)."""
    found = []
    for line in re.sub(r"\\\n\s*", " ", text).splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        # a single-quoted literal is text for another shell (the sandboxed probe, as_user's sh), not root's command
        for words in _commands(re.sub(r"'[^']*'", "''", s)):
            words = _unwrap(words) or words
            cmd, cmdline = os.path.basename(words[0]), " ".join(words)
            home = SCRIPT_HOME.search(cmdline)
            if SCRIPT_REDIRECT.search(cmdline) or (cmd != "as_user" and (
                    ((cmd in WRITERS or cmd in READERS or cmd in SHELLS or cmd == "eval") and home)
                    or (cmd == "find" and home and FIND_ACTIONS & set(words))
                    or (cmd == "xargs" and SCRIPT_HOME.search(s)))):
                found.append(s)
                break
    return found


class NoRootWriteIntoTheAccountsHome(unittest.TestCase):
    """money r2 on pd#471: root reads the account's files at most; any write there runs as the account."""

    DOCS = sorted([ROOT / "README.md", *ROOT.glob("docs/**/*.md")])
    ROOT_SCRIPTS = [SYS / "install-system-checks.sh"]

    def test_the_scanners_see_a_root_write_and_pass_the_account_run_form(self):
        bad = "> (for example `sudo install -o jp -g jp -m 0600 /etc/palace-daemon/env\n>   ~jp/.config/palace-daemon/env`)"
        self.assertEqual(len(root_writes_in_doc(bad)), 1)
        for b in ("`sudo cp /etc/x $HOME/.config/x`", "`sudo tee /home/jp/.config/x < /etc/x`",
                  "`sudo sh -c 'cat /etc/x > ~/.config/x'`", "`sudo -u root rm ~/.config/x`"):
            with self.subTest(bad=b):
                self.assertEqual(len(root_writes_in_doc(b)), 1)
        for ok in ("`sudo cat /etc/palace-daemon/env | (umask 077; cat > ~/.config/palace-daemon/env)`",
                   "`sudo -u jp install -m 0600 /tmp/x ~/.config/x`",
                   "`sudo python3 -I scripts/systemd/root_env.py ensure --src ~ACCOUNT/.config/x/env`",
                   "`sudo stat -c '%n' /etc/palace-daemon`"):
            with self.subTest(ok=ok):
                self.assertEqual(root_writes_in_doc(ok), [])
        self.assertEqual(len(root_writes_in_script('    rm -f -- "$userdir/$svc"\n')), 1)
        self.assertEqual(len(root_writes_in_script('echo x > "$checks/line"\n')), 1)
        self.assertEqual(root_writes_in_script('as_user mkdir -p -m 0700 "$checks"\n'), [])
        # money r3: a writer after && or ||, the probe's own paths, and a root read the script prints
        for b in ('[ ${#cleanup_files[@]} = 0 ] || rm -f -- "${cleanup_files[@]}"', 'rm -f -- "${outside[@]}" "$res"',
                  'rm -f -- "$marker"', '[ -d "$userdir" ] && rm -f -- "$userdir/x"',
                  'local got; got="$(cat -- "$marker" 2>/dev/null || true)"', 'as_user true > "$checks/x"'):
            with self.subTest(bad=b):
                self.assertEqual(len(root_writes_in_script(b + "\n")), 1)
        for ok in ('[ ${#cleanup_files[@]} = 0 ] || as_user rm -f -- "${cleanup_files[@]}"',
                   'local got; got="$(as_user cat -- "$marker" 2>/dev/null || true)"',
                   'if ! as_user /bin/sh -c \'for f; do : >> "$f" || exit 1; done\' sh "${outside[@]}" 2>/dev/null; then',
                   'rm -rf -- "${work:?}"', 'PROBE=\'res=$1; for f; do echo "w $f"; done > "$res"\''):
            with self.subTest(ok=ok):
                self.assertEqual(root_writes_in_script(ok + "\n"), [])
        # CodeRabbit 5086390646: a root write through a shell, eval, xargs, find or a wrapper, or continued on the
        # next line, and the same forms run as the account
        for b in ('sh -c "rm -f $userdir/x"', 'bash -c "cp /etc/x $home/y"', 'eval "rm -f $marker"',
                  'printf \'%s\\n\' "$userdir/x" | xargs rm -f', 'find "$userdir" -name x -delete',
                  'find "$checks" -type f -exec rm -f {} +', 'rm -f \\\n    "$userdir/x"',
                  'timeout -k 5 60 rm -f "$userdir/x"', 'env A=1 nice -n 15 cp /etc/x "$home/y"',
                  'sh -c \'rm -f "$1"\' sh "$userdir/x"'):
            with self.subTest(bad=b):
                self.assertEqual(len(root_writes_in_script(b + "\n")), 1)
        for ok in ('as_user sh -c "rm -f $userdir/x"', 'as_user find "$userdir" -name x -delete',
                   'printf \'%s\\n\' "$userdir/x" | as_user xargs rm -f', 'find "$userdir" -name x -print',
                   'as_user rm -f \\\n    "$userdir/x"', 'as_user timeout 5 rm -f "$userdir/x"',
                   'rw_paths() { grep -E \'^ReadWritePaths=\' "$1" | cut -d= -f2- | xargs -n1 printf \'%s\\n\'; }'):
            with self.subTest(ok=ok):
                self.assertEqual(root_writes_in_script(ok + "\n"), [])

    def test_no_doc_has_root_write_under_a_home(self):
        self.assertGreater(len(self.DOCS), 5)
        for doc in self.DOCS:
            with self.subTest(doc=str(doc.relative_to(ROOT))):
                self.assertEqual(root_writes_in_doc(doc.read_text()), [])

    def test_no_root_run_installer_line_writes_under_the_home_except_as_the_account(self):
        for script in self.ROOT_SCRIPTS:
            with self.subTest(script=script.name):
                self.assertEqual(root_writes_in_script(script.read_text()), [])

    def test_the_runbook_restores_the_full_home_file_as_the_account(self):
        text = (ROOT / "docs/ops/palace-daemon-unit.md").read_text()
        # root only reads; the account's own shell writes (money r2), and chmod 600 covers an existing file (money r3)
        self.assertIn("sudo cat /etc/palace-daemon/env | cat > ~/.config/palace-daemon/env.new", text)
        self.assertIn("chmod 600 ~/.config/palace-daemon/env.new", text)

    def test_the_runbook_compares_the_restored_count_with_a_command_it_names(self):
        text = (ROOT / "docs/ops/palace-daemon-unit.md").read_text()
        self.assertNotIn("count from step 3", text)  # money r3: step 3 prints no count
        self.assertIn("sudo grep -c '=' /etc/palace-daemon/env", text)


class RootEnvSaysHowManyKeysItCopied(unittest.TestCase):
    """money r2 on pd#471 (optional note): a copy made from a trimmed home file shows itself by its key count."""

    def test_created_prints_the_key_count_and_no_value(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "env"
            src.write_text(f"# comment\n{KEY_NAME}={FAKE}\nexport PALACE_CHECKS_DIR=/srv/checks\n\nBAD LINE\n")
            dest = Path(d) / "etc" / "env"
            r = subprocess.run([sys.executable, "-I", str(HELPER), "ensure", "--src", str(src), "--dest", str(dest),
                                "--src-uid", str(os.getuid()), "--owner", f"{os.getuid()}:{os.getgid()}"],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("(2 keys)", r.stdout)
            self.assertNotIn("fake-value", r.stdout + r.stderr)
            r = subprocess.run([sys.executable, "-I", str(HELPER), "ensure", "--src", str(src), "--dest", str(dest),
                                "--src-uid", str(os.getuid()), "--owner", f"{os.getuid()}:{os.getgid()}"],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("kept as it is", r.stdout)


class BackupCheckDocNamesTheRootEnvFile(unittest.TestCase):
    def test_the_module_doc_names_the_file_the_system_unit_loads(self):
        doc = (ROOT / "scripts/checks/palace_backup.py").read_text().split('"""')[1]
        self.assertIn("/etc/palace-checks/env", doc)
        self.assertNotIn("~/.config/palace-checks/env", doc)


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
        # money r3: the runbook says this installer reports how many keys it copied; a trimmed source shows here
        n = self.idu.root_env.key_count(dest)
        self.assertIn(f"made from {self.src} ({n} key{'' if n == 1 else 's'})", out)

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



RUNBOOK = ROOT / "docs/ops/palace-daemon-unit.md"
CLIENT_KEYS = ("PALACE_API_KEY", "PALACE_DAEMON_URL", "MEMPALACE_POSTGRES_DSN")
CLIENT_OVERRIDES = ("PALACE_MCP_MODE", "PALACE_MCP_TIMEOUT", "MEMPALACE_CONFIG")


class RootEnvSaysWhetherAKeyIsSet(unittest.TestCase):
    """CodeRabbit 5084725466 on pd#471 (Major): an empty PALACE_API_KEY turns auth off (auth.check_auth), so the move
    checks the root file holds a non-empty key before the restart, by exit code, never printing the value."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dest = self.tmp / "env"

    def run_set(self, text, key=KEY_NAME, dest=None):
        if text is not None:
            self.dest.write_text(text)
        r = subprocess.run([sys.executable, "-I", "-B", str(HELPER), "set", "--dest", str(dest or self.dest), key],
                           capture_output=True, text=True, timeout=60)
        self.assertNotIn("fake-value", r.stdout + r.stderr)
        return r.returncode, r.stdout + r.stderr

    def test_a_non_empty_key_is_set(self):
        for text in (SECRET, f'{KEY_NAME}="{FAKE}"\n', f"{KEY_NAME}=\n{KEY_NAME}={FAKE}\n"):
            with self.subTest(text=text.replace(FAKE, "<fake>")):
                rc, out = self.run_set(text)
                self.assertEqual(rc, 0, out)
                self.assertIn(f"{KEY_NAME} is set", out)

    def test_an_empty_or_missing_key_is_not_set(self):
        for text in (f"{KEY_NAME}=\n", f'{KEY_NAME}=""\n', f"{KEY_NAME}=''\n", f"{KEY_NAME}=   \n",
                     "PALACE_CHECKS_DIR=/srv/checks\n", f"{KEY_NAME}={FAKE}\n{KEY_NAME}=\n", f"# {KEY_NAME}={FAKE}\n",
                     f"export {KEY_NAME}={FAKE}\n"):  # systemd 255 ignores an export line: the daemon sees no key
            with self.subTest(text=text.replace(FAKE, "<fake>")):
                rc, out = self.run_set(text)
                self.assertEqual(rc, 5, out)
                self.assertIn(f"{KEY_NAME} is empty or not set", out)

    def test_a_symlinked_file_is_refused(self):
        real = self.tmp / "real"
        real.write_text(SECRET)
        self.dest.symlink_to(real)
        rc, out = self.run_set(None)
        self.assertEqual(rc, 4, out)

    def test_a_key_line_inside_another_keys_quotes_is_not_set(self):
        """CodeRabbit 5088370015 on pd#471 (Major): systemd reads a quoted value across lines, so a KEY= line inside
        another key's quotes, or joined onto it by a trailing backslash, gives the daemon no key at all."""
        line = f"{KEY_NAME}={FAKE}\n"
        for text, closed in ((f'OTHER="\n{line}"\n', True), (f"OTHER='\n{line}'\n", True),
                             (f"OTHER=x\\\n{line}", True), (f'OTHER="\n{line}', False)):
            with self.subTest(text=text.replace(FAKE, "<fake>")):
                rc, out = self.run_set(text)
                self.assertEqual(rc, 5, out)
                self.assertIn(f"{KEY_NAME} is empty or not set", out)
                # a genuine assignment after the value is read; after a quote never closed it is part of the value too
                rc, out = self.run_set(text + line)
                self.assertEqual(rc, 0 if closed else 5, out)

    def test_a_file_holding_a_nul_is_refused(self):
        """systemd stops reading at a NUL, so a key after one is not the daemon's: refused, not read past."""
        rc, out = self.run_set(f"A=1\n\0{KEY_NAME}={FAKE}\n")
        self.assertEqual(rc, 4, out)
        self.assertIn("NUL", out)

    def test_a_file_larger_than_an_env_file_is_refused(self):
        rc, out = self.run_set(f"{KEY_NAME}={FAKE}\n" + "#" * (1 << 20) + "\n")
        self.assertEqual(rc, 4, out)
        self.assertIn("larger than an env file", out)

    def test_the_move_checks_the_key_before_the_restart_and_refuses_a_keyless_request_after(self):
        text = RUNBOOK.read_text()
        check = "sudo python3 -I -B scripts/systemd/root_env.py set --dest /etc/palace-daemon/env PALACE_API_KEY"
        self.assertIn(check, text)
        self.assertLess(text.index(check), text.index("sudo systemctl restart palace-daemon"))
        self.assertIn('"method":"tools/list"', text)
        self.assertIn("answers `401`", text)


# Recorded from systemd 255 (255.4-1ubuntu8.19): each text loaded by a transient --user unit's EnvironmentFile= and
# read back with env -0, keeping the names K, OTHER, A and B (the probe is on pd#471, CodeRabbit 5088370015).
SYSTEMD_255 = [
    ('K=v\n', {'K': 'v'}),
    ('K=\n', {'K': ''}),
    ('K=""\n', {'K': ''}),
    ("K=''\n", {'K': ''}),
    ('K=   \n', {'K': ''}),
    ('K="  "\n', {'K': '  '}),
    ('export K=v\n', {}),
    ('# K=v\n', {}),
    ('; K=v\n', {}),
    ('OTHER="\nK=v\n"\n', {'OTHER': '\nK=v\n'}),
    ('OTHER="\nK=v\n"\nK=w\n', {'K': 'w', 'OTHER': '\nK=v\n'}),
    ("OTHER='\nK=v\n'\n", {'OTHER': '\nK=v\n'}),
    ('OTHER="\nK=v\n', {'OTHER': '\nK=v\n'}),
    ('OTHER=x\\\nK=v\n', {'OTHER': 'xK=v'}),
    ('K=v\\\n', {'K': 'v'}),
    ('K=v\\\nA=1\n', {'K': 'vA=1'}),
    ('# c\\\nK=v\n', {'K': 'v'}),
    ('K="a"b\n', {'K': 'ab'}),
    ('K="a" b c  \n', {'K': 'ab c'}),
    ('K=a\\ \n', {'K': 'a '}),
    ('K="a\\"\nK=v"\n', {'K': 'a"\nK=v'}),
    ('K="a\\\nb"\n', {'K': 'ab'}),
    ('K = v\n', {'K': 'v'}),
    (' K=v\n', {'K': 'v'}),
    ('K=v\r\nA=1\r\n', {'K': 'v', 'A': '1'}),
    ('OTHER=x\\\r\nK=v\n', {'K': 'v', 'OTHER': 'x'}),
    ('K=v\nK=\n', {'K': ''}),
    ('K=\nK=v\n', {'K': 'v'}),
    ('K=v', {'K': 'v'}),
    ('OTHER="', {'OTHER': ''}),
    ('K="v', {'K': 'v'}),
    ('A=1\n\nB="x y"\n', {'A': '1', 'B': 'x y'}),
    ('K=$HOME\n', {'K': '$HOME'}),
    ("K='a\\'\nK=v\n", {'K': 'v'}),
    ('K\nA=1\n', {'A': '1'}),
    ('1K=v\nK=w\n', {'K': 'w'}),
    ('K=\\ a\n', {'K': ' a'}),
    ('K=\\\nA=1\n', {'K': 'A=1'}),
    ('K="a\\b"\n', {'K': 'a\\b'}),
    ('# c\nK=v\n', {'K': 'v'}),
    ('K=v  ', {'K': 'v'}),
    ('K=a#b\n', {'K': 'a#b'}),
    ('K="a\\$"\n', {'K': 'a$'}),
    ('K=\tv\t\n', {'K': 'v'}),
    ('#a="\nK=v\n', {'K': 'v'}),
    (';a="\nK=v\n', {'K': 'v'}),
]


class RootEnvReadsTheFileAsSystemdDoes(unittest.TestCase):
    """root_env.parse_env gives the variables systemd gives a unit from the same file: quoted values that run over
    lines, backslash joins, comments, escapes, whitespace and the last assignment winning."""

    def test_parse_env_matches_systemd(self):
        parse = _load_helper().parse_env
        for text, want in SYSTEMD_255:
            with self.subTest(text=text):
                got = {k: v for k, v in parse(text).items() if k in ("K", "OTHER", "A", "B")}
                self.assertEqual(got, want)

    def test_a_value_with_a_control_character_counts_as_not_set(self):
        """Fail closed where the probe did not go: such a value is dropped, so a key is never read as set when systemd
        might drop it."""
        parse = _load_helper().parse_env
        self.assertEqual(parse("K=v\nK=a\x01b\n"), {})
        self.assertEqual(parse("K=a\tb\n"), {"K": "a\tb"})


class RunbookKeepsTheClientsSettings(unittest.TestCase):
    """CodeRabbit 5084725473 and 5086390630 on pd#471: the rollback never truncates the home file on a failed read,
    and the trim keeps the client's own overrides."""

    def test_the_restore_writes_a_temp_file_and_replaces_only_after_a_good_read(self):
        text = RUNBOOK.read_text()
        self.assertNotIn("| (umask 077; cat > ~/.config/palace-daemon/env &&", text)
        self.assertIn("(set -o pipefail; umask 077; sudo cat /etc/palace-daemon/env | cat > "
                      "~/.config/palace-daemon/env.new) && test -s ~/.config/palace-daemon/env.new && "
                      "chmod 600 ~/.config/palace-daemon/env.new && "
                      "mv ~/.config/palace-daemon/env.new ~/.config/palace-daemon/env || "
                      "rm -f ~/.config/palace-daemon/env.new", text)

    def test_the_restore_keeps_the_home_file_when_the_read_fails(self):
        """The runbook's command, run with a sudo that fails: the home file is untouched and no temp file is left."""
        text = RUNBOOK.read_text()
        cmd = re.search(r"`(\(set -o pipefail;[^`]*)`", text).group(1)
        with tempfile.TemporaryDirectory() as d:
            home, bin_ = Path(d) / "home", Path(d) / "bin"
            (home / ".config/palace-daemon").mkdir(parents=True)
            env = home / ".config/palace-daemon/env"
            env.write_text("PALACE_MCP_MODE=cli-only\n")
            bin_.mkdir()
            for name, body in (("sudo", "#!/bin/sh\nexit 1\n"), ("sudo-ok", '#!/bin/sh\nshift\nprintf "A=1\\n"\n')):
                (bin_ / name).write_text(body)
                (bin_ / name).chmod(0o755)
            run = {"HOME": str(home), "PATH": f"{bin_}:/usr/bin:/bin"}
            subprocess.run(["bash", "-c", cmd], env=run, capture_output=True, timeout=60)
            self.assertEqual(env.read_text(), "PALACE_MCP_MODE=cli-only\n")
            self.assertFalse((home / ".config/palace-daemon/env.new").exists())
            (bin_ / "sudo").unlink()
            (bin_ / "sudo-ok").rename(bin_ / "sudo")  # the positive control: a good read replaces it
            subprocess.run(["bash", "-c", cmd], env=run, capture_output=True, timeout=60)
            self.assertEqual(env.read_text(), "A=1\n")
            self.assertEqual(env.stat().st_mode & 0o777, 0o600)

    def test_the_trim_keeps_the_client_overrides(self):
        text = RUNBOOK.read_text()
        self.assertNotIn("is 3.", text)
        for key in CLIENT_KEYS + CLIENT_OVERRIDES:
            with self.subTest(key=key):
                self.assertIn(key, text.split("**Trim the home copy, last.**", 1)[1].split("\n7.", 1)[0])


class RunbookChecksEachNameAndSaysWhatACodeMeans(unittest.TestCase):
    """CodeRabbit 5088369993 and 5088370007 on pd#471, and the fix-diff notes on 8192422571: the intro names the
    client overrides the trim keeps, the trim checks each required name rather than a count, step 5 tells a daemon
    that is not listening from auth that is off, and a key count is not proof that a file is full."""

    def test_the_intro_keeps_the_client_overrides_too(self):
        intro = RUNBOOK.read_text().split("## The env file: two copies", 1)[1].split("**A key rotation", 1)[0]
        for key in CLIENT_KEYS + CLIENT_OVERRIDES:
            with self.subTest(key=key):
                self.assertIn(key, intro)

    def test_the_trim_check_finds_each_missing_name(self):
        text = RUNBOOK.read_text()
        self.assertNotIn("prints 3.", text)
        cmd = re.search(r"^ +(for k in PALACE_API_KEY [^\n]*done)$", text, re.M).group(1)
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".config/palace-daemon/env"
            env.parent.mkdir(parents=True)

            def missing(body):
                env.write_text(body)
                r = subprocess.run(["bash", "-c", cmd], env={"HOME": d, "PATH": "/usr/bin:/bin"},
                                   capture_output=True, text=True, timeout=60)
                return r.stdout.split()

            three = "".join(f"{KEY_NAME}={FAKE}\n" for _ in range(3))
            self.assertEqual(missing(three), ["missing:", "PALACE_DAEMON_URL", "missing:", "MEMPALACE_POSTGRES_DSN"])
            full = "".join(f"{k}=x\n" for k in CLIENT_KEYS + ("PALACE_MCP_MODE",))
            self.assertEqual(missing(full), [])

    def test_step_5_tells_not_listening_from_auth_off(self):
        step5 = RUNBOOK.read_text().split("5. **Health and auth.**", 1)[1].split("\n6.", 1)[0]
        self.assertIn("`000` means nothing answered: the daemon is not listening", step5)
        self.assertIn("Any other code means auth is off", step5)

    def test_a_key_count_is_not_called_proof_of_a_full_file(self):
        text = RUNBOOK.read_text()
        self.assertNotIn("3 to 6 is the trimmed copy.", text)
        self.assertIn("a count cannot prove a file full", text)


class DaemonInstallerWritesNoBytecode(unittest.TestCase):
    """CodeRabbit 5084725486 on pd#471: `sudo python3 -I` still writes bytecode; the installer's import of root_env.py
    must leave no root-owned __pycache__ in the account's checkout."""

    def test_loading_the_installer_writes_no_pycache(self):
        with tempfile.TemporaryDirectory() as d:
            sysdir = Path(d) / "repo/scripts/systemd"
            sysdir.mkdir(parents=True)
            for name in ("install_daemon_unit.py", "root_env.py"):
                shutil.copy2(SYS / name, sysdir / name)
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
            r = subprocess.run([sys.executable, "-I", str(sysdir / "install_daemon_unit.py"), "--help"], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            self.assertEqual([p.name for p in sysdir.iterdir() if p.name == "__pycache__"], [])
            # the positive control: a plain import of the same helper does write bytecode here
            subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import root_env",
                            str(sysdir)], env=env, capture_output=True, timeout=60)
            self.assertTrue((sysdir / "__pycache__").is_dir())


if __name__ == "__main__":
    unittest.main()
