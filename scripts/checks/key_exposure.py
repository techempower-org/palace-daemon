#!/usr/bin/env python3
"""CHECK palace-key-exposure: is ~/.mempalace (the vault-hash key and list, the redaction config, mine checkpoints)
inside anything that copies it off this host?

~/.mempalace holds the key that turns a vault value into the hash the palace's redactor looks for, the list of those
hashes, and (mempalace#698) mine checkpoints that can hold transcript text. Its mode and owner are enforced where it
is read; nothing said whether a sync or backup set took the directory with it (Sen 2026-12-12 19:00, Flow d9beede7).

What is read, every run:
- Syncthing's LIVE folders, from its REST API on this host (``/rest/config/folders``). Not the config file's
  ``<folder>`` elements: its ``<defaults>`` template holds a folder with path ``~`` that is not a folder at all. The
  API key is read from config.xml into memory and sent only to a NUMERIC loopback GUI address, with no proxy and no
  redirect followed (a redirect would carry the key header elsewhere).
- the realm-offsite include lists of both of this host's sets, read with realm-offsite-backup's own grammar: the user
  set ``hosts/<host>.include`` beside ``~/.local/lib/realm-offsite/realm-offsite-backup`` (a leading ``~`` is the
  user's home), and the root set ``hosts/<host>-root.include`` under ``/usr/local/lib/realm-offsite-root`` (absolute
  paths only, as the backup enforces). ``sqlite <path>`` and ``sqlite? <path>`` declare their path.

A folder or include entry exposes the directory when the directory is that path, inside it, or contains it (an entry
naming one file inside ~/.mempalace exposes that file). Paths are resolved strictly: the nearest existing ancestor
through ``realpath(strict=True)``, the rest appended. A form the source would read differently than this check does
(relative, ``~user``, ``~`` in the root set), a path that cannot be resolved (a component the check may not search, a
symlink loop) or a list that cannot be read or decoded is blind, never guessed. An exclude list or ``.stignore`` is
NOT credited: a set that reaches the directory is red even if a pattern should keep it out.

Positive control (the row's): every run writes temporary include lists naming ``~/.mempalace`` and a file inside it,
reads them back through the same parser and judges them; both must come out exposed, or the line is a fail.

- **fail**: the directory is exposed (named: Syncthing folder ids, the offsite set "user" or "root"), the check
  cannot see (a source unreadable, an unsupported or unresolvable entry, the control not seen), or any error.
- **ok**: ``~/.mempalace in 0 of N Syncthing folders and M offsite include entries (sets root, user); control seen``.
Folder ids and the fixed set labels only: no host name, no path from a list, no file content and no key in the line.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import checks_dir, emit, label, line, unit_argv

NAME = "palace-key-exposure"
NEXT = "next daily 06:35 · owner palace lane (palace-daemon scripts/checks/key_exposure.py)"
HOME = Path.home()
TARGET = HOME / ".mempalace"
SYNCTHING_CONFIG = HOME / ".local" / "state" / "syncthing" / "config.xml"
USER_OFFSITE = HOME / ".local" / "lib" / "realm-offsite" / "hosts"
ROOT_OFFSITE = Path("/usr/local/lib/realm-offsite-root/hosts")


class Blind(Exception):
    """The check cannot see one of its sources; the message names which (never any content)."""


def resolve(p: str | Path, tilde: bool = True) -> str:
    """The canonical path, resolved strictly. Only an absolute path, or (where the source expands it) "~" or "~/...",
    is accepted; anything else, or a path that cannot be resolved, is Blind: an unresolved name compared as text could
    read "ok" for a path the real reader reaches. A path that does not exist yet resolves through its nearest existing
    ancestor."""
    s = str(p)
    if tilde and (s == "~" or s.startswith("~/")):
        s = str(HOME) + s[1:]
    if not s.startswith("/"):
        raise Blind("an entry is neither absolute nor a supported ~ form")
    head, rest = s, []
    try:
        # lstat, not os.path.lexists: lexists reads "permission denied" as "absent", and walking up past a directory
        # the check may not search would compare an unresolved name as text. Only "not there" walks up.
        while True:
            try:
                os.lstat(head)
                break
            except FileNotFoundError:
                head, tail = os.path.split(head)
                rest.append(tail)
        real = os.path.realpath(head, strict=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise Blind(
            f"a declared path cannot be resolved ({type(exc).__name__})"
        ) from None
    return os.path.join(real, *reversed(rest)) if rest else real


def exposes(entry: str | Path, target: str | Path, tilde: bool = True) -> bool:
    """The entry is the target, an ancestor of it, or a path inside it."""
    e, t = resolve(entry, tilde), resolve(target)
    return (
        e == t or t.startswith(e.rstrip("/") + "/") or e.startswith(t.rstrip("/") + "/")
    )


def include_entries(
    path: Path, set_label: str = "the", absolute_only: bool = False
) -> list[str]:
    """The paths an include list declares, with realm-offsite-backup's grammar: a line that is empty or whitespace, or
    starts with "#", is skipped; ``sqlite <path>`` / ``sqlite? <path>`` declares that path; any other line is a tree.
    A tree or path must be absolute, or (the user set only) "~" or "~/..."; any other form is Blind, never guessed.
    A missing, unreadable or undecodable list is Blind."""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Blind(
            f"the {set_label} set's include list is unreadable ({type(exc).__name__})"
        ) from None
    out = []
    # records end at "\n" only, as bash's mapfile reads them (str.splitlines also splits at \v, \f, \x1c... which a
    # file name may hold: xreview #389 r2); a line holding any other control character is blind, never reinterpreted
    for raw in text.split("\n"):
        if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", raw):
            raise Blind(f"the {set_label} set lists a line with a control character")
        if not raw.strip() or raw.startswith("#"):
            continue
        m = re.match(r"^(sqlite\??)[ \t]+(.+)$", raw)
        entry = m.group(2) if m else raw
        if absolute_only and not entry.startswith("/"):
            raise Blind(f"the {set_label} set lists an entry that is not absolute")
        if not (entry == "~" or entry.startswith(("/", "~/"))):
            raise Blind(
                f"the {set_label} set lists an entry in a form this check does not read"
            )
        out.append(entry)
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Blind("the Syncthing API answered with a redirect; not followed")


def syncthing_folders(
    config: Path = SYNCTHING_CONFIG, timeout: float = 10
) -> list[tuple[str, str]]:
    """(id, path) of every live folder, from the local REST API. Blind when the config or the API can't be read."""
    try:
        xml = config.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Blind(
            f"the Syncthing config is unreadable ({type(exc).__name__})"
        ) from None
    key = re.search(r"<apikey>([^<]+)</apikey>", xml)
    gui = re.search(r"<gui\b[^>]*>(.*?)</gui>", xml, re.DOTALL)
    addr = re.search(r"<address>([^<]+)</address>", gui.group(1)) if gui else None
    tls = bool(gui and re.search(r'<gui\b[^>]*\btls="true"', xml))
    if not key or not addr:
        raise Blind("the Syncthing config names no API key or GUI address")
    host = addr.group(1).strip()
    # a numeric loopback address only: "localhost" is a name a resolver could send elsewhere
    if not re.fullmatch(r"(127\.0\.0\.1|\[::1\]):\d{1,5}", host):
        raise Blind(
            "the Syncthing GUI is not on a numeric loopback address; the key is not sent"
        )
    url = f"{'https' if tls else 'http'}://{host}/rest/config/folders"
    req = urllib.request.Request(url, headers={"X-API-Key": key.group(1)})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    # One total deadline over the whole exchange (connect, headers, framing, body): the fetch runs in a daemon thread
    # and is abandoned when the deadline passes; a socket timeout alone bounds each read, not the sum (xreview #389
    # r2, r3). An abandoned thread dies with this short-lived process.
    box: dict = {}

    def fetch() -> None:
        try:
            with opener.open(req, timeout=timeout) as r:
                box["body"] = r.read((4 << 20) + 1)
        except BaseException as exc:  # noqa: BLE001 -- carried to the caller as Blind below
            box["exc"] = exc

    worker = threading.Thread(target=fetch, name="syncthing-api", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise Blind("the Syncthing API did not answer within its deadline")
    exc = box.get("exc")
    if isinstance(exc, Blind):
        raise exc
    if exc is not None:
        raise Blind(f"the Syncthing API is unreadable ({type(exc).__name__})")
    body = box.get("body", b"")
    if len(body) > 4 << 20:
        raise Blind("the Syncthing API answer is over 4 MiB")
    try:
        data = json.loads(body)
    except ValueError as e:
        raise Blind(f"the Syncthing API is unreadable ({type(e).__name__})") from None
    if not isinstance(data, list) or not all(
        isinstance(f, dict) and isinstance(f.get("path"), str) for f in data
    ):
        raise Blind("the Syncthing API answered without a folder list")
    return [(str(f.get("id", "?")), f["path"]) for f in data]


def offsite_sets(host: str) -> list[tuple[str, Path, bool]]:
    """(label, list, absolute_only) of this host's two sets. The labels are fixed, so no host name reaches the line."""
    return [
        ("user", USER_OFFSITE / f"{host}.include", False),
        ("root", ROOT_OFFSITE / f"{host}-root.include", True),
    ]


def control_seen(target: Path = TARGET, where: Path | None = None) -> bool:
    """The row's positive control, through the same path the real lists take: a temporary include list naming the
    directory (as ``~/...`` when it is under the home) and one naming a file inside it are written, read back by
    include_entries and judged; both must come out exposed. Any error is "not seen"."""
    try:
        d = where or checks_dir()
        d.mkdir(parents=True, exist_ok=True)
        t, h = resolve(target), resolve(HOME)
        named = "~/" + os.path.relpath(t, h) if t.startswith(h + "/") else t
        seen = []
        for body in (f"# control\n{named}\n", f"sqlite {t}/control.db\n"):
            with tempfile.NamedTemporaryFile(
                "w",
                dir=d,
                prefix=".key-exposure-control.",
                suffix=".include",
                delete=True,
            ) as f:
                f.write(body)
                f.flush()
                entries = include_entries(Path(f.name), "control")
            seen.append(judge_sets([], {"control": entries}, target)[0] == "fail")
        return all(seen)
    except (OSError, ValueError, Blind):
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
    """A set labelled "root" is read as the backup reads it: no ~ expansion (include_entries already refused one)."""
    hit_folders = [fid for fid, p in folders if exposes(p, target)]
    hit_sets = sorted(
        {
            name
            for name, entries in sets.items()
            for e in entries
            if exposes(e, target, tilde=(name != "root"))
        }
    )
    n_entries = sum(len(v) for v in sets.values())
    where = (
        f"{len(folders)} Syncthing folders and {n_entries} offsite include entries "
        f"(sets {', '.join(label(s) for s in sorted(sets))})"
    )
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


def stopped() -> int:
    """ExecStopPost (xreview #389 r2): systemd runs this after every run with SERVICE_RESULT set. When the run did not
    end in success (a timeout, a signal, a crash before its line), the line becomes a fail, so an old ok never stands;
    after a successful run the run's own line is left as it is."""
    result = (
        re.sub(r"[^a-z-]", "", os.environ.get("SERVICE_RESULT", ""))[:32] or "unknown"
    )
    if result == "success":
        return 0
    fact = f"the run did not finish (SERVICE_RESULT={result}); the last line is not current at {time.strftime('%H:%M')}"
    emit(NAME, line(NAME, "fail", fact, NEXT))
    return 0


USAGE = """\
usage: key_exposure.py             the check: is ~/.mempalace in a Syncthing folder or an offsite set; one CHECK line
       key_exposure.py --stopped   ExecStopPost: a fail line if the run did not end in success
       key_exposure.py --help | -h this text
"""


def main() -> int:
    gate = unit_argv("key_exposure.py", sys.argv[1:], USAGE)
    if gate is not None:  # --help, or an argument the unit never passes: nothing starts
        return gate
    if sys.argv[1:] == ["--stopped"]:
        return stopped()
    try:
        host = socket.gethostname().split(".")[0]
        folders = syncthing_folders()
        sets = {
            name: include_entries(path, name, absolute_only)
            for name, path, absolute_only in offsite_sets(host)
        }
        state, fact = judge(folders, sets, TARGET)
    except Blind as exc:
        state, fact = "fail", f"cannot see: {exc}"
    except Exception as exc:  # noqa: BLE001 -- never leave an old ok standing: any surprise is a fail line, named by its class only
        state, fact = "fail", f"check error ({type(exc).__name__})"
    emit(NAME, line(NAME, state, f"{fact} at {time.strftime('%H:%M')}", NEXT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
