#!/usr/bin/env python3
"""Install palace-daemon.service from this repo over the host's, with every drop-in moved into a dated backup.

    sudo python3 scripts/systemd/install_daemon_unit.py [--backup-root DIR] [--expect KEY ...]
    sudo python3 scripts/systemd/install_daemon_unit.py --restore DIR

Run-book: docs/ops/palace-daemon-unit.md. Stdlib only. **It never restarts the daemon**; it runs
`systemctl daemon-reload` and nothing else, so a change that needs a restart waits for one you choose.

Install:
00. The unit loads its environment from ``/etc/palace-daemon/env`` (root:root 0600 in a 0700 dir), never from the
    account's home, which PID 1 would read as root through any symlink the account planted (Flow 01969745). When
    that file is absent it is made from the account's ``~/.config/palace-daemon/env`` by ``root_env.py`` (a regular
    file the account owns, never a symlink, read with O_NOFOLLOW; no value printed); an existing one is kept as it
    is, never overwritten. A refusal there changes nothing and exits 7. This runs before the "nothing to do" check,
    so a host whose unit already matches still gets the file it needs to start. ``--restore`` leaves it in place.
0. Refused before anything changes: an ``--expect`` key outside the allowlist (only ``Environment``; exit 2),
   and a unit or drop-in that is a symlink (a byte backup would restore it as a file; exit 3, naming it).
1. If the installed unit already equals the repo's byte for byte and no drop-in file exists in either drop-in
   directory, there is nothing to do: exit 0, no backup. If systemd still reports NeedDaemonReload, the reload is
   run then.
2. Otherwise make a new ``<backup-root>/palace-daemon-unit-YYYYmmdd-HHMMSS-<random>/`` (two runs in one second never
   share one) holding:
   - ``show-before.txt``, all of ``systemctl show``;
   - ``files/<original path>``: the old unit copied, and each drop-in **moved**, from
     ``/etc/systemd/system/palace-daemon.service.d/`` and ``/etc/systemd/system.control/palace-daemon.service.d/``
     (the latter is where ``systemctl set-property`` writes);
   - ``MANIFEST.tsv`` (action, original path, sha256), the listing. It records ``absent`` when there was no unit
     before, and each drop-in row is written before that file moves.
3. Write the repo unit in place (a private temp file in the same directory, mode 0644, then rename), then
   ``daemon-reload``. If the reload fails, everything is restored from that backup and the exit code is 5.
4. ``show-after.txt``, diffed against before. Only the unit's own source (FragmentPath, DropInPaths,
   NeedDaemonReload), Documentation and the counters that move on their own (CPU, memory, watchdog timestamps)
   may differ. Any other key, Environment included, is an effective change. ``--expect Environment`` (the only key
   it accepts) prints that change as expected; any other change is printed with the restore command, and the exit
   code is 3. The install itself stays in place.

Restore checks every manifest row first and changes nothing if one fails (exit 4): every ``copied`` and ``moved``
row's backup copy must exist as a file and match its recorded sha256, and a drop-in already back must have the
same bytes. Then it puts every file back (the unit from its copy, or removed
if it was ``absent``; drop-ins moved back) and runs one ``daemon-reload``. A drop-in already back with the same
bytes is skipped, so a rerun is safe.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

UNIT = "palace-daemon.service"
REPO_UNIT = Path(__file__).resolve().parents[2] / UNIT
ENV_REL = Path("etc/palace-daemon/env")
ACCOUNT_ENV = Path(".config/palace-daemon/env")  # under the unit's User= home: the account's own client copy


def _load_root_env():
    """root_env.py beside this file, by path: under ``python3 -I`` the script dir is not on sys.path. Loaded with
    bytecode writes off: ``-I`` does not imply ``-B``, and root must write no __pycache__ in the account's checkout
    (CodeRabbit 5084725486 on pd#471)."""
    spec = importlib.util.spec_from_file_location("root_env", Path(__file__).resolve().parent / "root_env.py")
    mod = importlib.util.module_from_spec(spec)
    dwb, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = dwb
    return mod


root_env = _load_root_env()
UNIT_REL = Path("etc/systemd/system") / UNIT
DROPIN_RELS = (Path("etc/systemd/system") / f"{UNIT}.d", Path("etc/systemd/system.control") / f"{UNIT}.d")
# The unit's own source and its docs link. Everything else, Environment included (it changes the next start), is
# compared; a change the operator intends is named with --expect KEY and still printed.
MAY_CHANGE = {"FragmentPath", "DropInPaths", "NeedDaemonReload", "Documentation"}
# The only keys --expect may name (Sen's #349 ruling): a cap or policy change must never be waved through.
EXPECTABLE = frozenset({"Environment"})
MOVES_ON_ITS_OWN = re.compile(r"^(CPUUsageNSec|Memory(Available|Current|SwapCurrent|ZSwapCurrent|Peak|SwapPeak)|"
                              r"Tasks(Current)?|IO\w+Bytes|IO\w+Operations|IP\w+(Bytes|Packets)|Watchdog\w*Timestamp\w*|"
                              r"StatusText|StatusErrno)$")


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def parse_show(text: str) -> dict[str, str]:
    """`systemctl show` output as key → value. A key printed more than once (one ExecStartPre line per command)
    keeps every value, joined by newlines in order, so no command drops out of the comparison."""
    props: dict[str, str] = {}
    for ln in text.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            props[k] = f"{props[k]}\n{v}" if k in props else v
    return props


def show(systemctl: str) -> dict[str, str]:
    out = subprocess.run([systemctl, "show", UNIT], capture_output=True, text=True, check=True, timeout=60).stdout
    return parse_show(out)


def reload(systemctl: str) -> None:
    subprocess.run([systemctl, "daemon-reload"], check=True, timeout=120)


# Dependency lists: systemd prints the same members in a different order after a reload (2026-11-21 deploy).
DEPENDENCY_KEYS = frozenset({
    "After", "Before", "Requires", "Wants", "BindsTo", "PartOf", "Conflicts", "Requisite", "Upholds",
    "RequiredBy", "WantedBy", "RequisiteOf", "BoundBy", "ConsistsOf", "UpheldBy", "ConflictedBy", "Triggers",
    "TriggeredBy", "OnFailure", "OnSuccess", "PropagatesReloadTo", "ReloadPropagatedFrom", "JoinsNamespaceOf",
    "RequiresMountsFor", "WantsMountsFor",
})
# An Exec* entry carries the last run's state, which a reload resets ("pid=0 ; code=(null)"); the command is
# path + argv[] + ignore_errors/flags, and only that is compared.
_EXEC_RUN_FIELDS = re.compile(r" ; (?:start_time|stop_time)=\[[^\]]*\]| ; (?:pid|code|status)=[^ ;}]*")


def comparable(key: str, value: str | None) -> object:
    if value is None:
        return None
    if key in DEPENDENCY_KEYS:
        return frozenset(value.split())
    if key.startswith("Exec"):
        return _EXEC_RUN_FIELDS.sub("", value)
    return value


def effective_changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    keys = sorted(set(before) | set(after))
    return [k for k in keys
            if comparable(k, before.get(k)) != comparable(k, after.get(k))
            and k not in MAY_CHANGE and not MOVES_ON_ITS_OWN.match(k)]


def dropins(root: Path) -> list[Path]:
    """Every drop-in entry, symlinks included (is_file() would follow one and hide that it is a link)."""
    return sorted(p for rel in DROPIN_RELS for p in (root / rel).glob("*.conf") if p.is_symlink() or p.is_file())


def symlinks(root: Path, found: list[Path]) -> list[Path]:
    """The unit or drop-ins that are symlinks: a byte copy would restore them as files, so they are refused."""
    return [p for p in [root / UNIT_REL, *found] if p.is_symlink()]


def write_atomic(dest: Path, data: bytes) -> None:
    """A private, unpredictable temp file in the destination's directory, mode 0644 before the rename."""
    fd = tempfile.NamedTemporaryFile(dir=dest.parent, prefix=f".{dest.name}.", delete=False)
    try:
        with fd:
            fd.write(data)
            fd.flush()
            os.fsync(fd.fileno())
        os.chmod(fd.name, 0o644)
        os.replace(fd.name, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(fd.name)
        raise


def ensure_env(root: Path, env: tuple) -> int | None:
    """Step 00: ``env`` is (source, the account's uid, (owner uid, gid)). None when the file is there; 7 refused."""
    src, src_uid, owner = env
    try:
        done = root_env.ensure(src, root / ENV_REL, src_uid, owner)
    except (root_env.RootEnvError, OSError) as exc:
        why = str(exc) if isinstance(exc, root_env.RootEnvError) else type(exc).__name__
        print(f"install: /{ENV_REL} could not be made ({why}); nothing changed", file=sys.stderr)
        return 7
    if done != "created":
        print(f"install: /{ENV_REL} exists; kept as it is")
        return None
    n = root_env.key_count(root / ENV_REL)  # names counted, no value read out: a trimmed source shows itself here
    print(f"install: /{ENV_REL} made from {src} ({n} key{'' if n == 1 else 's'})")
    return None


def install(root: Path, backup_root: Path, systemctl: str, now: dt.datetime | None = None,
            expect: frozenset = frozenset(), env: tuple | None = None) -> int:
    unit = root / UNIT_REL
    repo = REPO_UNIT.read_bytes()
    found = dropins(root)
    unknown = sorted(set(expect) - EXPECTABLE)
    if unknown:
        print(f"install: --expect may only name {', '.join(sorted(EXPECTABLE))}, not {', '.join(unknown)}; "
              f"nothing changed", file=sys.stderr)
        return 2
    links = symlinks(root, found)
    if links:
        print(f"install: symlink(s), refused (a backup would restore them as files): "
              f"{', '.join('/' + str(p.relative_to(root)) for p in links)}; nothing changed", file=sys.stderr)
        return 3
    if env is not None:
        rc = ensure_env(root, env)
        if rc is not None:
            return rc
    if unit.is_file() and unit.read_bytes() == repo and not found:
        if show(systemctl).get("NeedDaemonReload") == "yes":  # a reload that never happened (or failed) last time
            reload(systemctl)
            print(f"install: {UNIT} already matches the repo; the pending daemon-reload is done now")
            return 0
        print(f"install: {UNIT} already matches the repo and has no drop-ins; nothing to do")
        return 0
    stamp = (now or dt.datetime.now()).strftime("%Y%m%d-%H%M%S")
    backup_root.mkdir(parents=True, exist_ok=True)
    bdir = Path(tempfile.mkdtemp(prefix=f"palace-daemon-unit-{stamp}-", dir=backup_root))  # never collides
    before = show(systemctl)
    (bdir / "show-before.txt").write_text("".join(f"{k}={v}\n" for k, v in before.items()))
    rows = []
    if unit.is_file():
        dest = bdir / "files" / UNIT_REL
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(unit, dest)
        rows.append(("copied", "/" + str(UNIT_REL), sha(dest)))
    else:
        rows.append(("absent", "/" + str(UNIT_REL), "-"))  # restore removes the unit this install creates
    (bdir / "MANIFEST.tsv").write_text("".join("\t".join(r) + "\n" for r in rows))
    for p in found:
        rel = p.relative_to(root)
        dest = bdir / "files" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        digest = sha(p)
        rows.append(("moved", "/" + str(rel), digest))
        (bdir / "MANIFEST.tsv").write_text("".join("\t".join(r) + "\n" for r in rows))  # listed before it moves
        shutil.move(str(p), dest)
    write_atomic(unit, repo)
    try:
        reload(systemctl)
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"install: daemon-reload failed ({type(exc).__name__}); restoring from {bdir}", file=sys.stderr)
        rc = restore(root, bdir, systemctl)
        print(f"install: restore exit {rc} (0 = files back and reloaded; 6 = files back, reload failed again)",
              file=sys.stderr)
        return 5
    after = show(systemctl)
    (bdir / "show-after.txt").write_text("".join(f"{k}={v}\n" for k, v in after.items()))
    print(f"install: backup {bdir}")
    for action, path, digest in rows:
        print(f"  {action}\t{path}\t{digest[:12]}")
    changed = effective_changes(before, after)
    expected = [k for k in changed if k in expect]
    unexpected = [k for k in changed if k not in expect]
    if expected:
        print(f"install: expected change in {', '.join(expected)} (takes effect as systemd applies it; "
              f"an Environment change at the next start)")
    if unexpected:
        print(f"install: EFFECTIVE CHANGE in {', '.join(unexpected)}: see show-before/after.txt. "
              f"To undo: {sys.argv[0]} --restore {bdir}")
        return 3
    if not changed:
        print("install: no effective change (only the unit's source, Documentation and live counters)")
    return 0


def restore(root: Path, bdir: Path, systemctl: str) -> int:
    """Check every conflict first, then put every file back, then reload once."""
    rows = [ln.split("\t") for ln in (bdir / "MANIFEST.tsv").read_text().splitlines() if ln]
    plan = []
    for action, path, digest in rows:
        rel = Path(path.lstrip("/"))
        src, dest = bdir / "files" / rel, root / rel
        if action not in ("copied", "moved", "absent"):
            print(f"restore: unknown manifest action {action!r} for {path}; nothing restored", file=sys.stderr)
            return 4
        if action == "moved" and (dest.exists() or dest.is_symlink()):
            if not dest.is_symlink() and sha(dest) == digest:
                continue  # already back
            print(f"restore: {path} exists with different bytes; nothing restored", file=sys.stderr)
            return 4
        if action in ("copied", "moved"):
            # every backup copy must be there and be the bytes the manifest recorded, before anything is written
            if src.is_symlink() or not src.is_file():
                print(f"restore: {path} is missing from the backup; nothing restored", file=sys.stderr)
                return 4
            if sha(src) != digest:
                print(f"restore: the backup copy of {path} does not match its manifest sha256; nothing restored",
                      file=sys.stderr)
                return 4
        plan.append((action, src, dest))
    for action, src, dest in plan:
        if action == "copied":
            write_atomic(dest, src.read_bytes())
        elif action == "absent":
            with contextlib.suppress(FileNotFoundError):
                dest.unlink()
        elif action == "moved":
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), dest)
    try:
        reload(systemctl)
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"restore: files are back from {bdir}, but daemon-reload failed ({type(exc).__name__}): "
              f"run systemctl daemon-reload", file=sys.stderr)
        return 6
    print(f"restore: {len(rows)} manifest row(s) from {bdir}; daemon-reload done, no restart")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--restore", type=Path, help="a backup directory made by an install")
    ap.add_argument("--backup-root", type=Path, default=Path(os.environ.get(
        "PALACE_UNIT_BACKUP_ROOT", "/var/backups/palace-daemon-unit")))
    ap.add_argument("--expect", action="append", default=[], choices=sorted(EXPECTABLE),
                    help="a systemctl show key this install is meant to change; still printed")
    ap.add_argument("--root", type=Path, default=Path("/"), help=argparse.SUPPRESS)  # tests
    ap.add_argument("--systemctl", default="systemctl", help=argparse.SUPPRESS)  # tests
    ap.add_argument("--env-source", type=Path, help=argparse.SUPPRESS)  # tests
    ap.add_argument("--env-src-uid", type=int, help=argparse.SUPPRESS)  # tests
    ap.add_argument("--env-owner", help=argparse.SUPPRESS)  # tests: uid:gid of the copy (root's by default)
    a = ap.parse_args(argv)
    if a.restore:
        return restore(a.root, a.restore, a.systemctl)
    if a.env_source is not None and a.env_src_uid is not None:
        src, src_uid = a.env_source, a.env_src_uid
    else:
        account = pwd.getpwnam(unit_user(REPO_UNIT.read_text(encoding="utf-8")))
        src, src_uid = a.root / account.pw_dir.lstrip("/") / ACCOUNT_ENV, account.pw_uid
    owner = tuple(int(x) for x in a.env_owner.split(":")) if a.env_owner else (0, 0)
    return install(a.root, a.backup_root, a.systemctl, expect=frozenset(a.expect), env=(src, src_uid, owner))


def unit_user(text: str) -> str:
    """The unit's User= (the account whose copy the root file is made from)."""
    users = [ln.split("=", 1)[1].strip() for ln in text.splitlines() if ln.startswith("User=")]
    if len(users) != 1 or not users[0]:
        raise SystemExit(f"install: {UNIT} must have exactly one User= line")
    return users[0]


if __name__ == "__main__":
    sys.exit(main())
