#!/usr/bin/env python3
"""CHECK palace-key-exposure: is ~/.mempalace (the vault-hash key and list, the redaction config, mine checkpoints)
inside anything that copies it off this host?

~/.mempalace holds the key that turns a vault value into the hash the palace's redactor looks for, the list of those
hashes, and (mempalace#698) mine checkpoints that can hold transcript text. Its mode and owner are enforced where it
is read; nothing said whether a sync or backup set took the directory with it (Sen 2026-12-12 19:00, Flow d9beede7).

What is read, every run:
- Syncthing's LIVE folders, from its REST API on this host (``/rest/config/folders``; the API key is read from its
  config.xml into memory and sent only to that local address). Not the config file's ``<folder>`` elements: its
  ``<defaults>`` template holds a folder with path ``~`` that is not a folder at all.
- the realm-offsite include lists of both of this host's sets: the user run's ``hosts/<host>.include`` beside
  ``~/.local/lib/realm-offsite/realm-offsite-backup``, and the root run's ``hosts/<host>-root.include`` under
  ``/usr/local/lib/realm-offsite-root``. A ``sqlite <path>`` line counts as its path.

A folder or include entry exposes the directory when the directory is that path, inside it, or contains it (an entry
naming one file inside ~/.mempalace exposes that file). Paths are compared after ``~`` expansion and realpath. An
exclude list or ``.stignore`` is NOT credited: a sync or backup set that reaches the directory is red even if a pattern
should keep it out, because the patterns are easy to break and the set is not.

Positive control (the row's): every run also judges a synthetic include list naming ``~/.mempalace``; if the matcher
does not call that an exposure, the line is a fail, not an ok.

- **fail**: the directory is exposed (named: Syncthing folder ids, offsite sets), or the check cannot see (Syncthing
  API unreadable, an include list missing or unreadable, the control not seen).
- **ok**: ``~/.mempalace in 0 of N Syncthing folders and 0 of M offsite include entries (sets …); control seen``.
Paths of folders and sets are named; no file content and no key ever reaches the line.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import checks_dir, emit, label, line

NAME = "palace-key-exposure"
NEXT = "next daily 06:35 · owner palace lane (palace-daemon scripts/checks/key_exposure.py)"
HOME = Path.home()
TARGET = HOME / ".mempalace"
SYNCTHING_CONFIG = HOME / ".local" / "state" / "syncthing" / "config.xml"
USER_OFFSITE = HOME / ".local" / "lib" / "realm-offsite" / "hosts"
ROOT_OFFSITE = Path("/usr/local/lib/realm-offsite-root/hosts")


class Blind(Exception):
    """The check cannot see one of its sources; the message names which (never any content)."""


def resolve(p: str | Path) -> str:
    s = str(p)
    if s == "~" or s.startswith("~/"):
        s = str(HOME) + s[1:]
    return os.path.realpath(s)


def exposes(entry: str | Path, target: str | Path) -> bool:
    """The entry is the target, an ancestor of it, or a path inside it."""
    e, t = resolve(entry), resolve(target)
    return (
        e == t or t.startswith(e.rstrip("/") + "/") or e.startswith(t.rstrip("/") + "/")
    )


def include_entries(path: Path) -> list[str]:
    """The paths an include list declares: blank and # lines skipped, ``sqlite <path>`` (or ``sqlite? <path>``) is its
    path. A missing or unreadable list is Blind."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise Blind(f"include list {path} unreadable ({type(exc).__name__})") from None
    out = []
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^sqlite\??\s+(.+)$", s)
        out.append(m.group(1).strip() if m else s)
    return out


def syncthing_folders(
    config: Path = SYNCTHING_CONFIG, timeout: float = 10
) -> list[tuple[str, str]]:
    """(id, path) of every live folder, from the local REST API. Blind when the config or the API can't be read."""
    try:
        xml = config.read_text(encoding="utf-8")
    except OSError as exc:
        raise Blind(f"Syncthing config unreadable ({type(exc).__name__})") from None
    key = re.search(r"<apikey>([^<]+)</apikey>", xml)
    gui = re.search(r"<gui\b[^>]*>(.*?)</gui>", xml, re.DOTALL)
    addr = re.search(r"<address>([^<]+)</address>", gui.group(1)) if gui else None
    tls = bool(gui and re.search(r'<gui\b[^>]*\btls="true"', xml))
    if not key or not addr:
        raise Blind("Syncthing config names no API key or GUI address")
    host = addr.group(1).strip()
    if not re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\]):\d{1,5}", host):
        raise Blind(
            "Syncthing GUI is not on a loopback address; the key is not sent elsewhere"
        )
    url = f"{'https' if tls else 'http'}://{host}/rest/config/folders"
    req = urllib.request.Request(url, headers={"X-API-Key": key.group(1)})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            data = json.loads(r.read(4 << 20))
    except (OSError, ValueError) as exc:
        raise Blind(f"Syncthing API unreadable ({type(exc).__name__})") from None
    if not isinstance(data, list) or not all(
        isinstance(f, dict) and isinstance(f.get("path"), str) for f in data
    ):
        raise Blind("Syncthing API answered without a folder list")
    return [(str(f.get("id", "?")), f["path"]) for f in data]


def offsite_sets(host: str) -> list[tuple[str, Path]]:
    return [
        (host, USER_OFFSITE / f"{host}.include"),
        (f"{host}-root", ROOT_OFFSITE / f"{host}-root.include"),
    ]


def control_seen(target: Path = TARGET, where: Path | None = None) -> bool:
    """The row's positive control, through the same path the real lists take: a temporary include list naming the
    directory (as ``~/.mempalace``) and one naming a file inside it are written, read back by include_entries and
    judged; both must come out exposed. Any error is "not seen"."""
    try:
        d = where or checks_dir()
        d.mkdir(parents=True, exist_ok=True)
        tilde = (
            "~/" + os.path.relpath(resolve(target), resolve(HOME))
            if resolve(target).startswith(resolve(HOME) + "/")
            else str(target)
        )
        seen = []
        for body in (f"# control\n{tilde}\n", f"sqlite {resolve(target)}/control.db\n"):
            with tempfile.NamedTemporaryFile(
                "w",
                dir=d,
                prefix=".key-exposure-control.",
                suffix=".include",
                delete=True,
            ) as f:
                f.write(body)
                f.flush()
                entries = include_entries(Path(f.name))
            seen.append(judge_sets([], {"control": entries}, target)[0] == "fail")
        return all(seen)
    except (OSError, Blind):
        return False


def judge(
    folders: list[tuple[str, str]],
    sets: dict[str, list[str]],
    target: Path = TARGET,
    control: bool | None = None,
) -> tuple[str, str]:
    """(state, fact) from the gathered sources, after the positive control."""
    if not (control_seen(target) if control is None else control):
        return (
            "fail",
            "the control was not seen: an include list naming ~/.mempalace did not read as exposed (blind)",
        )
    state, fact = judge_sets(folders, sets, target)
    return state, fact + ("; control seen" if state == "ok" else "")


def judge_sets(
    folders: list[tuple[str, str]], sets: dict[str, list[str]], target: Path = TARGET
) -> tuple[str, str]:
    hit_folders = [fid for fid, p in folders if exposes(p, target)]
    hit_sets = sorted(
        {name for name, entries in sets.items() for e in entries if exposes(e, target)}
    )
    n_entries = sum(len(v) for v in sets.values())
    where = f"{len(folders)} Syncthing folders and {n_entries} offsite include entries (sets {', '.join(sorted(sets))})"
    if hit_folders or hit_sets:
        parts = []
        if hit_folders:
            parts.append(
                "Syncthing folder(s) " + ", ".join(label(f) for f in hit_folders)
            )
        if hit_sets:
            parts.append("offsite set(s) " + ", ".join(label(s) for s in hit_sets))
        return (
            "fail",
            f"~/.mempalace (vault-hash key and list) is copied off this host by {'; '.join(parts)}, of {where}",
        )
    return "ok", f"~/.mempalace in 0 of {where}"


def main() -> int:
    host = socket.gethostname().split(".")[0]
    try:
        folders = syncthing_folders()
        sets = {name: include_entries(path) for name, path in offsite_sets(host)}
        state, fact = judge(folders, sets, TARGET)
    except Blind as exc:
        state, fact = "fail", f"cannot see: {exc}"
    from time import strftime

    emit(NAME, line(NAME, state, f"{fact} at {strftime('%H:%M')}", NEXT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
