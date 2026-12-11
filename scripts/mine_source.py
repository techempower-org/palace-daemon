#!/usr/bin/env python3
"""Run a source-adapter mine through this host's palace daemon (POST /mine with ``source``).

    mine_source.py <directory> <adapter>        exit: the mine's own return code; 0 when the daemon
                                                skipped it (paused, rebuilding, low disk); 1 when the
                                                daemon could not be asked or answered badly

Why not ``mempalace mine --source`` directly: a mine outside the daemon gets no needle seed from its
spawn path, so it fetches every redaction needle from the vault itself. The hourly call-records timer
did that: 5 vault calls an hour, the palace's last regular vault consumer (2026-11-28, ledger
11:20-12:20). Through the daemon it inherits the seed like every other mine.

The key is read quietly from the daemon's env file (never through systemd's EnvironmentFile, never in
argv or output) and goes to this host's daemon on a loopback address only: no proxy, no redirect.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / "checks"))

from checklib import read_var  # noqa: E402
from redact_needles import _NoRedirect, _daemon_base  # noqa: E402

# The daemon waits up to SOURCE_MINE_WAIT_LOCK_S (600 s) for the palace lock, then mines.
TIMEOUT_S = 1800.0
TAIL = 600


def _env_file() -> Path:
    return Path(os.environ.get("PALACE_DAEMON_ENV_FILE") or "~/.config/palace-daemon/env").expanduser()


def post_mine(directory: str, adapter: str) -> tuple[int, dict | None]:
    """(HTTP status, JSON body or None); status 0 = not asked (refused before sending, or unreachable)."""
    return post_body({"dir": directory, "source": adapter})


def post_body(body: dict, timeout: float = TIMEOUT_S, who: str = "mine_source") -> tuple[int, dict | None]:
    """POST ``body`` to this host's daemon /mine: the key read quietly, loopback only, no proxy, no redirect.

    (HTTP status, JSON body or None); status 0 = not asked (refused before sending, or unreachable).
    Shared with mine_share.py, which posts {dir, mode, wing} for one transcript.
    """
    env = _env_file()
    key = read_var(env, "PALACE_API_KEY")
    if not key:
        print(f"{who}: no PALACE_API_KEY in the daemon's env file; not asking", file=sys.stderr)
        return 0, None
    base = _daemon_base(read_var(env, "PALACE_DAEMON_URL") or "http://127.0.0.1:8085")
    if base is None:
        print(f"{who}: PALACE_DAEMON_URL is not a loopback http URL; the key stays here", file=sys.stderr)
        return 0, None
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        base + "/mine", data=data, method="POST",
        headers={"X-API-Key": key, "Content-Type": "application/json"},
    )
    if key not in _SENT_KEYS:
        _SENT_KEYS.append(key)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            status, raw = r.status, r.read(1 << 20)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(1 << 16)
    except (urllib.error.URLError, OSError) as exc:
        print(f"{who}: daemon unreachable ({type(exc).__name__})", file=sys.stderr)
        return 0, None
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    return status, doc if isinstance(doc, dict) else None


# Every key post_body has sent in this process. The daemon's answer is printed, and a key it echoes back can sit in
# any field, at any depth, in any type, or only in the rendered form of a container. So redaction happens on the
# final text, never on the parsed answer (xreview r1-r4 on #382): shown() renders a value and redacts it BEFORE it
# is cut (a cut must not leave part of a key), and say() redacts the whole line on its way out.
_SENT_KEYS: list[str] = []
REDACTED = "[PALACE_API_KEY]"


def redact(text: str) -> str:
    for k in _SENT_KEYS:
        text = text.replace(k, REDACTED)
    return text


def shown(v, head: int = 0, tail: int = 0) -> str:
    """``str(v)`` redacted, then cut to its first ``head`` or last ``tail`` characters (0 = whole)."""
    text = redact(str(v)).strip()
    if head:
        return text[:head]
    if tail:
        return text[-tail:]
    return text


def say(line: str, err: bool = False) -> None:
    print(redact(line), file=sys.stderr if err else sys.stdout)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: mine_source.py <directory> <adapter>", file=sys.stderr)
        return 2
    directory = os.path.abspath(os.path.expanduser(argv[1]))
    status, doc = post_mine(directory, argv[2])
    if status == 0:
        return 1
    if status != 200 or doc is None:
        say(f"mine_source: daemon answered {status} {shown((doc or {}).get('detail', ''), head=200)}".rstrip(), err=True)
        return 1
    if doc.get("skipped"):
        say(f"mine_source: skipped by the daemon: {shown(doc.get('reason', ''), head=200)}")
        return 0
    rc = doc.get("returncode")
    if type(rc) is not int:  # bool is an int subclass: JSON false is not an exit code (xreview r1 on #382)
        say("mine_source: the daemon's answer has no returncode", err=True)
        return 1
    for name in ("stdout", "stderr"):
        text = shown(doc.get(name) or "", tail=TAIL)
        if text:
            say(text, err=name == "stderr")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
