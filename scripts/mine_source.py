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
    if not isinstance(doc, dict):
        return status, None
    # The callers print the daemon's fields through str(), whatever their type: a key echoed back anywhere in the
    # answer, nested or not, stops here (xreview r1 and r2 on #382).
    return status, _scrub(doc, key)


def _scrub(v, key: str):
    """``v`` with ``key`` replaced in every string inside it: dict keys and values, list items, at any depth."""
    if isinstance(v, str):
        return v.replace(key, "[PALACE_API_KEY]")
    if isinstance(v, dict):
        return {_scrub(k, key): _scrub(x, key) for k, x in v.items()}
    if isinstance(v, list):
        return [_scrub(x, key) for x in v]
    # numbers and booleans: callers render them with str(), so the check is on exactly that text (xreview r3 on #382)
    if v is not None and key in str(v):
        return str(v).replace(key, "[PALACE_API_KEY]")
    return v


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: mine_source.py <directory> <adapter>", file=sys.stderr)
        return 2
    directory = os.path.abspath(os.path.expanduser(argv[1]))
    status, doc = post_mine(directory, argv[2])
    if status == 0:
        return 1
    if status != 200 or doc is None:
        detail = (doc or {}).get("detail", "")
        print(f"mine_source: daemon answered {status} {str(detail)[:200]}".rstrip(), file=sys.stderr)
        return 1
    if doc.get("skipped"):
        print(f"mine_source: skipped by the daemon: {str(doc.get('reason', ''))[:200]}")
        return 0
    rc = doc.get("returncode")
    if type(rc) is not int:  # bool is an int subclass: JSON false is not an exit code (xreview r1 on #382)
        print("mine_source: the daemon's answer has no returncode", file=sys.stderr)
        return 1
    for name in ("stdout", "stderr"):
        text = str(doc.get(name) or "").strip()
        if text:
            print(text[-TAIL:], file=sys.stdout if name == "stdout" else sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
