"""Shared by the palace lane's checks: one line in a fixed shape, written where the lead reads it.

    CHECK <name> <ok|warn|fail> · <the measured fact, with its number and time> · <next / owner>

A check reports; it never gates: every check exits 0 and its state is in the line. The line goes
to stdout (the unit's journal) and to ``$PALACE_CHECKS_DIR/<name>.line`` (default
``~/.local/state/checks``, where the plan's Hearth › Checks reads it: FOR-AGENTS §24), written as
``<name>.line.tmp`` and renamed.
"""

from __future__ import annotations

import fcntl
import os
import re
from pathlib import Path

STATES = ("ok", "warn", "fail")
OWNER = "owner palace lane"


MAX_FIELD = 700
_SPACE = re.compile(r"\s+")


def clean(text: object, limit: int = MAX_FIELD) -> str:
    """One field of a line: whitespace (newlines too) collapsed, bounded."""
    text = _SPACE.sub(" ", str(text)).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def label(text: object) -> str:
    """A name from data (a wing, a kind): only [A-Za-z0-9_.-], bounded."""
    return re.sub(r"[^A-Za-z0-9_.-]", "?", str(text))[:48] or "?"


def line(name: str, state: str, fact: str, nxt: str = OWNER) -> str:
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")
    return f"CHECK {name} {state} · {clean(fact)} · {clean(nxt, 200)}"


def checks_dir() -> Path:
    default = Path.home() / ".local" / "state" / "checks"
    return Path(os.environ.get("PALACE_CHECKS_DIR") or default)


def emit(name: str, text: str) -> None:
    """Save the line, then print exactly one line (marked when the save failed). Never raises."""
    try:
        out = checks_dir()
        out.mkdir(parents=True, exist_ok=True)
        tmp = out / f"{name}.line.tmp"
        # One writer at a time per directory: the .tmp name is fixed by the plan's contract, so
        # two overlapping runs would otherwise write one inode, and the second could change the
        # .line after the first renamed it. The lock is the directory itself (no extra file).
        dfd = os.open(out, os.O_RDONLY)
        try:
            fcntl.flock(dfd, fcntl.LOCK_EX)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text + "\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, out / f"{name}.line")
            write_receipt(out, name)
        finally:
            os.close(dfd)
    except OSError as exc:
        text += f" [line not saved: {type(exc).__name__}]"
    try:
        print(text, flush=True)
    except OSError:
        pass


_UNIT = re.compile(r"/(palace-check-[a-z0-9-]+\.service)$")
_INVOCATION = re.compile(r"^[0-9a-f]{32}$")


def own_unit(cgroup: str) -> str | None:
    """The palace-check unit this process runs in, from its /proc/self/cgroup text (systemd puts every unit in a
    cgroup of its own name), else None."""
    for row in cgroup.splitlines():
        m = _UNIT.search(row.strip())
        if m:
            return m.group(1)
    return None


def write_receipt(out: Path, name: str, cgroup: str | None = None) -> None:
    """After the line is saved under a palace-check unit: ``<unit>.receipt`` = ``<$INVOCATION_ID> <name>.line``, so
    the installer can bind the line to the run it started (xreview #394 r3.5): a line alone could be left from
    another run, or by the other check that writes the same line (the backup and its integrity run). Keyed by the
    unit, not the line. Only under systemd, in a palace-check unit; called with the dir lock held."""
    inv = os.environ.get("INVOCATION_ID", "")
    if not _INVOCATION.match(inv):
        return
    try:
        unit = own_unit(cgroup if cgroup is not None else Path("/proc/self/cgroup").read_text(encoding="utf-8"))
    except OSError:
        return
    if unit is None:
        return
    tmp = out / f"{unit}.receipt.tmp"
    try:  # the line is saved: a receipt that cannot be written only means no proof for the installer
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"{inv} {name}.line\n")
        os.replace(tmp, out / f"{unit}.receipt")
    except OSError:
        pass


def exc_reason(exc: BaseException) -> str:
    """The exception's class name and, for the redactor's SecretPatternsUnavailable, its allowlisted reason code
    (redact_needles.reason: never any text of the error) and the action that clears it. 2026-12-04: after a reboot
    both secret checks read "SecretPatternsUnavailable" for two hours while the vault was simply locked."""
    name = type(exc).__name__
    if name != "SecretPatternsUnavailable":
        return name
    from redact_needles import reason  # the checks dir is on sys.path for every check

    code = reason(str(exc))
    if code == "vault-locked-or-empty":
        return f"{name} ({code}): unlock the vault (bw), then rerun this check"
    return f"{name} ({code})"


def run(name: str, body) -> int:
    """Run a check's body; anything it raises becomes its fail line. Always 0."""
    try:
        body()
    except Exception as exc:  # noqa: BLE001 -- a check reports, it never raises
        emit(
            name,
            line(
                name,
                "fail",
                f"the check itself raised {type(exc).__name__}",
                "owner palace lane: fix the check",
            ),
        )
    return 0


def read_var(path: Path, name: str) -> str:
    """One ``NAME=value`` (or ``export NAME=value``) from an env file, read quietly: the file is
    never handed to systemd, which logs a line it cannot parse in full (2026-11-14)."""
    try:
        for row in path.read_text(encoding="utf-8").splitlines():
            row = row.strip()
            if row.startswith("export "):
                row = row[7:].lstrip()
            if row.startswith(name + "="):
                return row.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""
