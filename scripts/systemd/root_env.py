#!/usr/bin/env python3
"""Make a system unit's root-owned env file from the account's copy, once (raven 103 b, Flow 01969745).

    sudo python3 -I scripts/systemd/root_env.py ensure --src ~ACCOUNT/.config/palace-daemon/env \\
        --dest /etc/palace-daemon/env --src-uid UID
    sudo python3 -I scripts/systemd/root_env.py get --dest /etc/palace-checks/env PALACE_CHECKS_DIR
    sudo python3 -I -B scripts/systemd/root_env.py set --dest /etc/palace-daemon/env PALACE_API_KEY

A system unit's EnvironmentFile= is read by PID 1 as root before User= applies, so a file under the account's home is
one the account can swap for a symlink to anything root can read. The units name /etc/<name>/env instead, a root:root
0600 file in a root:root 0700 dir. Both installers (install_daemon_unit.py, install-system-checks.sh) call this.

ensure:
- an existing destination is kept as it is, never overwritten: it must be a regular file (not a symlink) owned by
  root with no group or other bits, in a dir of the same kind, else it is refused untouched (exit 4). A key rotation
  updates the /etc file by hand (and the account's copy, which the account's clients read);
- an absent one is made from the source: the source must be a regular file, not a symlink, owned by the account
  (``--src-uid``), opened with O_NOFOLLOW and checked again on the open descriptor; the copy is written to an
  exclusive temp file in the destination dir, mode 0600, fsynced, then hard-linked into place (which fails rather
  than replace a file that appeared meanwhile);
- either way, a temp copy an interrupted run left beside the destination (``.<name>.<16 hex>``, root's 0600 regular
  file) is removed first; no other name or kind of file is touched.
get: prints the value of one allowlisted, non-secret key (the checks' line dir), never any other. A file that is not
  UTF-8 is refused (exit 4) with its path only.
set: says whether a key holds a non-empty value, by exit code (0 set, 5 empty or not set), never printing it. An empty
  PALACE_API_KEY turns the daemon's auth off (auth.check_auth), so the move checks it before the restart (CodeRabbit
  5084725466 on pd#471). Read as systemd reads the file: the last ``KEY=`` line wins, quotes around the value are
  removed, and an ``export KEY=`` line sets nothing (systemd 255 ignores it).
No value is ever printed; messages name paths only. Stdlib only.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import stat
import sys
from pathlib import Path

GETTABLE = frozenset({"PALACE_CHECKS_DIR"})
MAX_BYTES = 1 << 20
TEMP_HEX = 16  # secrets.token_hex(8)


class RootEnvError(Exception):
    """A refusal; the message names paths, never a value."""


def _private(st: os.stat_result, owner: tuple[int, int]) -> bool:
    return (st.st_uid, st.st_gid) == owner and not stat.S_IMODE(st.st_mode) & 0o077


def _check_dir(d: Path, owner: tuple[int, int]) -> None:
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or not _private(st, owner):
        raise RootEnvError(f"{d} is not a root-owned 0700 directory; refused, nothing changed")


def _check_dest(dest: Path, owner: tuple[int, int]) -> None:
    _check_dir(dest.parent, owner)
    st = os.lstat(dest)
    if not stat.S_ISREG(st.st_mode) or not _private(st, owner):
        raise RootEnvError(f"{dest} is not a root-owned 0600 regular file; refused, left untouched")


def _read_source(src: Path, src_uid: int) -> bytes:
    try:
        st = os.lstat(src)
    except FileNotFoundError:
        raise RootEnvError(f"{src} does not exist; nothing to copy") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RootEnvError(f"{src} is not a regular file (a symlink?); refused")
    if st.st_uid != src_uid:
        raise RootEnvError(f"{src} is not owned by the account; refused")
    fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino) \
                or fst.st_uid != src_uid:
            raise RootEnvError(f"{src} changed while it was opened; refused")
        if fst.st_size > MAX_BYTES:
            raise RootEnvError(f"{src} is larger than an env file should be; refused")
        chunks, n = [], 0
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
            n += len(chunk)
            if n > MAX_BYTES:
                raise RootEnvError(f"{src} is larger than an env file should be; refused")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _temp_name(dest: Path) -> str:
    return f".{dest.name}.{secrets.token_hex(TEMP_HEX // 2)}"


def _sweep_stale_temps(dest: Path, owner: tuple[int, int]) -> int:
    """Remove temp copies an interrupted ``ensure`` left beside ``dest``; return how many.

    A crash between the temp file's create and its unlink leaves a copy of the secrets. Only a name this helper
    makes (``.<dest name>.<16 lower-case hex>``) that is a regular file of ``owner`` with no group or other bits is
    removed; anything else under such a name (a link, a dir, another owner's file) is left alone. Runs only after
    the dir has been checked as root's private dir, so only root could have put a file there.
    """
    pattern = re.compile(rf"\.{re.escape(dest.name)}\.[0-9a-f]{{{TEMP_HEX}}}")
    removed = 0
    for name in os.listdir(dest.parent):
        if not pattern.fullmatch(name):
            continue
        p = dest.parent / name
        st = os.lstat(p)
        if stat.S_ISREG(st.st_mode) and _private(st, owner):
            os.unlink(p)
            removed += 1
    return removed


def ensure(src: Path, dest: Path, src_uid: int, owner: tuple[int, int] = (0, 0)) -> str:
    """'kept' when ``dest`` already exists (checked, never written), 'created' when it was made from ``src``."""
    src, dest = Path(src), Path(dest)
    if os.path.lexists(dest):
        _check_dest(dest, owner)
        _sweep_stale_temps(dest, owner)
        return "kept"
    data = _read_source(src, src_uid)
    d = dest.parent
    if not os.path.lexists(d):
        os.mkdir(d, 0o700)
        os.chown(d, *owner)
        os.chmod(d, 0o700)
    _check_dir(d, owner)
    _sweep_stale_temps(dest, owner)
    tmp = d / _temp_name(dest)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            os.fchown(fd, *owner)
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, dest)
        except FileExistsError:
            _check_dest(dest, owner)  # made meanwhile: kept, never replaced
            return "kept"
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return "created"


def get(dest: Path, key: str) -> str:
    """One allowlisted key's value from ``dest`` (read without following a link); '' when it is not set."""
    if key not in GETTABLE:
        raise RootEnvError(f"{key} is not a key this helper prints")
    return _value(dest, key)


def is_set(dest: Path, key: str) -> bool:
    """Whether ``key`` holds a non-empty value in ``dest`` (read without following a link); the value never leaves."""
    return _value(dest, key) != ""


def _value(dest: Path, key: str) -> str:
    fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with os.fdopen(fd, encoding="utf-8") as f:
            value = ""
            for ln in f:
                name, eq, val = ln.strip().partition("=")
                if eq and name.strip() == key:
                    value = val.strip().strip('"').strip("'")
    except ValueError:  # UnicodeDecodeError: its text carries a byte and a position; say neither
        raise RootEnvError(f"{dest} is not valid UTF-8; refused") from None
    return value


KEY_LINE = re.compile(rb"^[ \t]*(?:export[ \t]+)?[A-Za-z_][A-Za-z0-9_]*=")


def key_count(dest: Path) -> int:
    """How many ``NAME=`` lines ``dest`` holds (read without following a link); no value leaves this function."""
    fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        return sum(1 for line in f if KEY_LINE.match(line))


def _owner(text: str) -> tuple[int, int]:
    u, _, g = text.partition(":")
    return int(u), int(g)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("ensure")
    e.add_argument("--src", type=Path, required=True)
    e.add_argument("--dest", type=Path, required=True)
    e.add_argument("--src-uid", type=int, required=True)
    e.add_argument("--owner", type=_owner, default=(0, 0), help=argparse.SUPPRESS)  # tests
    g = sub.add_parser("get")
    g.add_argument("--dest", type=Path, required=True)
    g.add_argument("key")
    t = sub.add_parser("set")
    t.add_argument("--dest", type=Path, required=True)
    t.add_argument("key")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "ensure":
            done = ensure(a.src, a.dest, a.src_uid, a.owner)
            if done == "created":
                n = key_count(a.dest)  # names counted, no value read out: a trimmed source shows itself here
                print(f"root_env: {a.dest} made from {a.src} ({n} key{'' if n == 1 else 's'})")
            else:
                print(f"root_env: {a.dest} exists; kept as it is")
        elif a.cmd == "set":
            if not is_set(a.dest, a.key):
                print(f"root_env: {a.key} is empty or not set in {a.dest}", file=sys.stderr)
                return 5
            print(f"root_env: {a.key} is set in {a.dest}")
        else:
            print(get(a.dest, a.key))
    except (RootEnvError, OSError) as exc:
        msg = str(exc) if isinstance(exc, RootEnvError) else f"{type(exc).__name__} on {exc.filename or a.dest}"
        print(f"root_env: {msg}", file=sys.stderr)
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
