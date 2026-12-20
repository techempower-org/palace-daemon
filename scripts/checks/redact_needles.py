#!/usr/bin/env python3
"""CHECK redact-needles: can the palace still write, and did a vault needle stop it?

mempalace.redact (mempalace #619) can load vault items as needles: the config lists item ids and
labels (``secret_vault_items``), the values are fetched in process, and a value is redacted on word
boundaries. An item that cannot be fetched (a locked vault) fails every write CLOSED: mining stops
rather than store the password again. That is the intended trade (a stale palace is visible and
recoverable, a re-mined password is not), and this check is what makes it visible.

Two instruments:
- a probe: ask the daemon (GET /redact/needles) whether the patterns its writes use load now, from
  the values its refresher keeps (no vault call here; 2026-11-28, row c81d2860); a failure, or a
  daemon that cannot answer, is a write that would be refused now;
- the daemon's journal over the last ``WINDOW_MIN`` minutes: writes refused with
  ``SecretPatternsUnavailable``, by needle label.

- **fail**: the probe raises, or writes were refused in the window. The line names the label
  only ("mining stopped: vault item <label>: vault answered rc 1, empty"), never a value.
- **warn**: no needle configured while the config asks for one (``REDACT_NEEDLES_EXPECT``), or the
  journal could not be read.
- **ok**: n needle(s) loaded (labels), 0 refused writes in the window.

The miss behind it (2026-11-15): a password with no secret shape matched no rule and reached the
palace; the needle that now catches such a value can stop all mining when the vault locks, and nobody
would know without a line on the Watch.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, label, line, read_var, run

NAME = "palace-redact-needles"
WINDOW_MIN = 20
_REFUSED = re.compile(r"SecretPatternsUnavailable|secret patterns? (?:unavailable|does not)|vault item [a-z0-9-]+:")
_LABEL = re.compile(r"vault item ([a-z0-9-]+)")


def reason(error: str) -> str:
    """An allowlisted reason code for a probe or journal error. Never any text of the error itself:
    sanitising does not make arbitrary exception text safe (xreview 2026-11-15)."""
    e = error.lower()
    # The probe passes the daemon's code (or its own) as the last word: taken only if allowlisted.
    last = e.rsplit(" ", 1)[-1]
    if last in PROBE_CODES:
        return last
    for code, needle in (
        ("daemon-unreachable", "daemon unreachable"),
        ("daemon-error", "daemon answered"),
        ("vault-locked-or-empty", "empty"),
        ("vault-unreachable", "unreachable"),
        ("vault-error", "answered rc"),
        ("value-too-short", "too short"),
        ("too-many-items", "more than"),
        ("config-invalid", "secret_vault_items"),
        ("config-unreadable", "config"),
    ):
        if needle in e:
            return code
    return "unavailable"


def refused_writes(journal: list[str], configured: list[str]) -> tuple[int, list[str]]:
    """(refused-write lines, the CONFIGURED needle labels named in them). A label not in the
    configured set is never echoed: journal text is not trusted to be a label."""
    n, labels = 0, []
    for row in journal:
        if _REFUSED.search(row):
            n += 1
            for m in _LABEL.finditer(row):
                if m.group(1) in configured and m.group(1) not in labels:
                    labels.append(m.group(1))
    return n, labels


def assess(probe_error: str | None, needles: list[str], journal: list[str] | None, expect: int) -> tuple[str, str]:
    """State and fact from the probe's error (None = loaded), the configured labels, the window's
    journal (None = unreadable) and how many needles the host expects."""
    names = ", ".join(label(x) for x in needles) or "none"
    if probe_error is not None and reason(probe_error) in DAEMON_SIDE:
        # the check could not ask the daemon (no answer in time, a bad answer, or no key here): that is all it
        # measured. Refused writes in the journal are still a fail; otherwise it says only what it saw
        # (2026-12-17 08:43: a 35 s stall on /redact/needles read as a locked vault)
        if journal is None:   # neither instrument read: say so, never a count of 0
            return "warn", f"needles not measured: the probe could not ask the daemon ({reason(probe_error)}); the daemon journal could not be read either"
        n, labels = refused_writes(journal, needles)
        if n:
            who = ", ".join(labels) or "patterns"
            return "fail", f"{n} palace write(s) refused in the last {WINDOW_MIN} min ({who}); the needles probe could not ask the daemon ({reason(probe_error)})"
        return "warn", f"needles not measured: the probe could not ask the daemon ({reason(probe_error)}); refused writes in the journal: 0 in {WINDOW_MIN} min"
    if probe_error is not None:
        m = _LABEL.search(probe_error)
        who = f"vault item {m.group(1)}" if m and m.group(1) in needles else "redaction patterns"
        return "fail", f"mining stopped: {who} cannot load now ({reason(probe_error)}); every palace write is refused until it loads"
    if journal is None:
        return "warn", f"{len(needles)} needle(s) loaded ({names}); the daemon journal could not be read"
    if not journal:
        # palace-daemon logs on every request; an empty window means this instrument is blind
        return "warn", f"{len(needles)} needle(s) loaded ({names}); the daemon journal returned 0 lines in {WINDOW_MIN} min (blind?)"
    n, labels = refused_writes(journal, needles)
    if n:
        who = ", ".join(labels) or "patterns"
        return "fail", f"{n} palace write(s) refused in the last {WINDOW_MIN} min ({who}); needles load now, so it recovered or is intermittent"
    if expect and len(needles) < expect:
        return "warn", f"{len(needles)} needle(s) configured, {expect} expected ({names})"
    return "ok", f"{len(needles)} needle(s) loaded ({names}); 0 palace writes refused in the last {WINDOW_MIN} min"


JOURNAL_CMD = ["journalctl", "-u", "palace-daemon", "--since", f"-{WINDOW_MIN}min", "--no-pager", "-o", "cat"]
# palace-daemon is a SYSTEM unit (User=jp), so -u, not --user -u; the user running the check reads
# its journal through the systemd-journal group.


def _probe() -> tuple[str | None, list[str]]:
    """Ask the daemon (GET /redact/needles) whether the patterns its writes use load now, from the values
    its refresher keeps. This makes no vault call. Loading the patterns here instead fetched every needle
    in this process: 5 CLI calls a run, 30 an hour, the vault's top consumer on 2026-11-28 (row c81d2860).
    Labels come from the local config, never from the response."""
    from mempalace.config import MempalaceConfig

    items = MempalaceConfig()._file_config.get("secret_vault_items", []) or []
    labels = [str(it.get("label", "?")) for it in items if isinstance(it, dict)]
    env_file = Path(os.environ.get("PALACE_CHECKS_DSN_FILE") or "~/.config/palace-daemon/env").expanduser()
    key = read_var(env_file, "PALACE_API_KEY")
    if not key:  # missing or empty: refuse rather than ask an open daemon (lead ruling #361)
        return "key-missing", labels
    base = _daemon_base(read_var(env_file, "PALACE_DAEMON_URL") or "http://127.0.0.1:8085")
    if base is None:  # the key goes to this host's daemon on loopback only
        return "daemon-error", labels
    got = _fetch(base + "/redact/needles", key)
    if got == "unreachable":
        return "daemon-unreachable", labels
    status, raw = got
    try:
        doc = json.loads(raw) if status == 200 else None
    except ValueError:
        doc = None
    if not _valid(doc):
        return "daemon-error", labels
    if doc["ok"]:
        return None, labels
    code = doc["error"] if doc["error"] in PROBE_CODES else "daemon-error"
    lbl = doc["label"]
    return (f"vault item {lbl}: {code}" if lbl in labels else code), labels


PROBE_CODES = frozenset({
    "daemon-unreachable", "daemon-error", "key-missing", "vault-locked-or-empty", "vault-unreachable",
    "vault-error", "value-too-short", "too-many-items", "config-invalid", "config-unreadable",
    "max-keep-passed", "unavailable",
})
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
OP_TIMEOUT = 5.0  # connect, and each read
TOTAL_DEADLINE = 10.0  # the whole call


def _daemon_base(raw: str) -> str | None:
    """http://<loopback>[:port] from the daemon's own PALACE_DAEMON_URL, else None (refused)."""
    try:
        u = urllib.parse.urlsplit(raw.strip())
        port = u.port
    except ValueError:
        return None
    if u.scheme != "http" or u.hostname not in _LOOPBACK or u.path not in ("", "/") or u.query or u.username:
        return None
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    return f"http://{host}" + (f":{port}" if port else "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a 3xx comes back as an HTTPError: daemon-error
        return None


def _fetch(url: str, key: str):
    """(status, body) or "unreachable" (connect failure, a timeout, or the total deadline). No proxy,
    no redirect followed; the key goes to this URL only."""
    out: dict = {}

    def work() -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        req = urllib.request.Request(url, headers={"X-API-Key": key})
        try:
            with opener.open(req, timeout=OP_TIMEOUT) as r:
                out["got"] = (r.status, r.read(1 << 16))
        except urllib.error.HTTPError as exc:
            out["got"] = (exc.code, b"")
        except (urllib.error.URLError, OSError):
            out["got"] = "unreachable"

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(TOTAL_DEADLINE)
    return out.get("got", "unreachable")


def _valid(doc) -> bool:
    """Exactly the /redact/needles shape: ok, error, label, refresher, needles[{label, age_s}]."""
    if not isinstance(doc, dict) or set(doc) != {"ok", "error", "label", "refresher", "needles"}:
        return False
    if not isinstance(doc["ok"], bool) or not isinstance(doc["refresher"], bool) or not isinstance(doc["needles"], list):
        return False
    if doc["ok"] != (doc["error"] is None) or not (doc["error"] is None or isinstance(doc["error"], str)):
        return False
    if not (doc["label"] is None or isinstance(doc["label"], str)):
        return False
    for n in doc["needles"]:
        if not (isinstance(n, dict) and set(n) == {"label", "age_s"} and isinstance(n["label"], str)):
            return False
        age = n["age_s"]
        if not (age is None or (isinstance(age, (int, float)) and not isinstance(age, bool))):
            return False
    return True


def _journal() -> list[str] | None:
    try:
        out = subprocess.run(JOURNAL_CMD, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.splitlines() if out.returncode == 0 else None


def body() -> None:
    err, labels = _probe()
    expect = int(os.environ.get("REDACT_NEEDLES_EXPECT", "0") or 0)
    state, fact = assess(err, labels, _journal(), expect)
    emit(NAME, line(NAME, state, fact, next_step(state, err)))


DAEMON_SIDE = frozenset({"daemon-unreachable", "daemon-error", "key-missing"})
VAULT_SIDE = frozenset({"vault-locked-or-empty", "vault-unreachable", "vault-error", "unavailable"})


def next_step(state: str, probe_error: str | None) -> str:
    """The step for the cause the check measured: the vault only for a vault cause (or refused writes,
    which the journal names by vault item); a configuration or value cause names itself."""
    code = reason(probe_error) if probe_error is not None else None
    if code in DAEMON_SIDE:
        return "owner palace lane: check palace-daemon (journal, GET /health); the vault was not asked"
    if state != "fail":
        return "owner palace lane"
    if code is None or code in VAULT_SIDE:
        return "owner palace lane: unlock the vault (bw), then the next write loads the needles"
    return f"owner palace lane: fix the cause the line names ({code}: secret_vault_items config or the item value), not the vault"


if __name__ == "__main__":
    sys.exit(run(NAME, body))
