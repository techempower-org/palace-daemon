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

import http.client
import json
import re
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
    """(HTTP status, JSON body or None); REFUSED = not sent (no key, or no loopback URL); 0 = sent, no answer."""
    return post_body({"dir": directory, "source": adapter})


def load_key(who: str = "mine_source") -> str | None:
    """The daemon's key, read quietly and REGISTERED for redaction before anything else is printed; None = refused.

    Each client calls this first thing in main() (xreview r6 on #382: a line printed before the first POST, such as
    a state path, could otherwise carry the key while it was not yet registered). Only a token-shaped key is
    accepted: the output guarantee rests on that shape (see the comment above _SENT_KEYS).
    """
    key = read_var(_env_file(), "PALACE_API_KEY")
    if not key:
        say(f"{who}: no PALACE_API_KEY in the daemon's env file; not asking", err=True)
        return None
    if not KEY_SHAPE.fullmatch(key):
        say(f"{who}: the daemon's PALACE_API_KEY is not token-shaped (20+ of A-Z a-z 0-9 _ -); not asking", err=True)
        return None
    if key not in _SENT_KEYS:
        _SENT_KEYS.append(key)
    return key


def post_body(body: dict, timeout: float = TIMEOUT_S, who: str = "mine_source") -> tuple[int, dict | None]:
    """POST ``body`` to this host's daemon /mine: the key read quietly, loopback only, no proxy, no redirect.

    (HTTP status, JSON body or None); REFUSED = not sent (no key, or no loopback URL); 0 = sent, no answer.
    Shared with mine_share.py, which posts {dir, mode, wing} for one transcript.
    """
    return _call("/mine", json.dumps(body).encode(), timeout, who)


def get_json(route: str, params: dict, timeout: float = 60.0, who: str = "mine_source") -> tuple[int, dict | None]:
    """GET ``route?params`` from this host's daemon, under post_body's rules (key read quietly, loopback only, no
    proxy, no redirect). mine_share.py asks /status/source how many drawers a transcript path already has."""
    from urllib.parse import urlencode

    return _call(f"{route}?{urlencode(params)}", None, timeout, who)


def daemon_url_ok(who: str = "mine_source") -> bool:
    """False (and one line) when PALACE_DAEMON_URL is not a loopback http URL: _call would refuse before sending.
    mine_share asks first, so a status 0 inside its loop means a request was sent and got no answer."""
    if _daemon_base(read_var(_env_file(), "PALACE_DAEMON_URL") or "http://127.0.0.1:8085") is None:
        say(f"{who}: PALACE_DAEMON_URL is not a loopback http URL; the key stays here", err=True)
        return False
    return True


# The status _call returns when it refused before sending anything (no usable key, or a daemon URL that is not a
# loopback http URL), as distinct from 0, a request sent that got no answer. mine_share records a check that went
# out and got no answer, and stops without recording anything on a refusal (xreview r2 #1 on pd#437: the env can
# change between its preflight and a later call).
REFUSED = -1


def _call(route: str, data: bytes | None, timeout: float, who: str) -> tuple[int, dict | None]:
    env = _env_file()
    key = load_key(who)
    if key is None:
        return REFUSED, None
    base = _daemon_base(read_var(env, "PALACE_DAEMON_URL") or "http://127.0.0.1:8085")
    if base is None:
        say(f"{who}: PALACE_DAEMON_URL is not a loopback http URL; the key stays here", err=True)
        return REFUSED, None
    headers = {"X-API-Key": key}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + route, data=data, method="POST" if data is not None else "GET",
                                 headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            status = r.status
            try:
                raw = r.read(1 << 20)
            except (OSError, http.client.HTTPException):  # a reset, a timeout or a truncated body after the
                raw = b""  # status arrived: an answer with no body, not "unreachable" (xreview r1 on pd#437)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:  # a reset or a truncated error body must not escape this clause (CodeRabbit on pd#437)
            raw = exc.read(1 << 16)
        except (OSError, http.client.HTTPException):
            raw = b""
    except (urllib.error.URLError, OSError) as exc:
        say(f"{who}: daemon unreachable ({type(exc).__name__})", err=True)
        return 0, None
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    return status, doc if isinstance(doc, dict) else None


# The output guarantee (xreview r1-r7 on #382): no line these clients print after load_key() contains the key it
# accepted. Both call it before any line that carries variable text (mine_share: first thing after argument parsing;
# mine_source: its only variable output follows post_body, which calls it).
#   - Every line goes out through say(), which redacts the final rendered text. That includes an uncaught exception:
#     guarded() wraps each main() and prints only the exception's type and raise site, never Python's traceback or
#     the exception's text. Redacting the parsed answer field by
#     field could not be complete: a key can sit in any field, at any depth, in any type, or only in a rendered repr.
#   - Every sent key matches KEY_SHAPE: 20+ characters of [A-Za-z0-9_-]. The marker's in-alphabet run is 14
#     characters between brackets, which are outside that alphabet. So after str.replace no key can remain: one
#     lying wholly outside the inserted markers would have been replaced, and one overlapping a marker would have to
#     contain a bracket. Replacing a second key cannot re-form the first for the same reason.
#   - shown() redacts BEFORE it cuts, so a cut never leaves part of a key; say() then redacts the whole line again.
_SENT_KEYS: list[str] = []
REDACTED = "[PALACE_API_KEY]"
KEY_SHAPE = re.compile(r"[A-Za-z0-9_-]{20,}")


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


def guarded(fn, argv: list[str], who: str) -> int:
    """Run ``fn(argv)``; an uncaught exception becomes one line of its TYPE and raise site, never its message.

    Python's own traceback printer writes to stderr around say(), and an exception's text can hold a path or a value
    (xreview r7 on #382: a state path holding the key, raised before or after load_key). The type name and a line
    number of this code carry no data, so this line is safe whatever has been registered. Exit 1; ^C exits 130.
    """
    try:
        return fn(argv)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 — the last resort; the specific errors are handled where they arise
        tb = exc.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        where = f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}" if tb is not None else "?"
        say(f"{who}: stopped by an unexpected {type(exc).__name__} at {where} (its text is not printed)", err=True)
        return 1


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: mine_source.py <directory> <adapter>", file=sys.stderr)
        return 2
    directory = os.path.abspath(os.path.expanduser(argv[1]))
    status, doc = post_mine(directory, argv[2])
    if status in (0, REFUSED):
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
    sys.exit(guarded(main, sys.argv, "mine_source"))
