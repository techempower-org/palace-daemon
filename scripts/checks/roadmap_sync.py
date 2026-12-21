#!/usr/bin/env python3
"""CHECK palace-roadmap-sync: are this project's next steps in the palace as recent as its code?

CLAUDE.md asks every session to leave its next steps in wing ``palace_daemon``, room ``planning``, before it ends
("Roadmap Sync"). Until this check nothing measured it: on 2026-12-20 the newest drawer there was from 2026-05-29,
while main had moved every day since. This check compares the output (planning drawers) with the input (merges).

What it measures. Two instants:

- the newest ``filed_at`` among the shared drawers whose ``wing`` and ``room`` columns are ``PALACE_ROADMAP_WING``
  and ``PALACE_ROADMAP_ROOM`` (one query on the indexed (wing, room) columns that reads only the stamps, in a session
  set ``default_transaction_read_only``, with a ``QUERY_TIMEOUT_S`` statement timeout). Each stamp is parsed here:
  ISO with an offset as that instant, naive local time (the miner's form) as this host's local time; a stamp of
  neither strict shape, or of the right shape but no real date, is counted as unreadable and named on the line, never
  guessed. Private drawers are not read: a roadmap is shared by design;
- the committer time of the head of ``PALACE_ROADMAP_BRANCH`` in ``PALACE_ROADMAP_REPO`` on GitHub (one
  unauthenticated GET, no redirect followed, ``HTTP_DEADLINE_S`` end to end, at most ``MAX_BODY`` bytes read). Merges here are squash merges, so
  the head's committer time is the newest merge.

- **fail**: invalid settings, no DSN, the database could not be read or the query ran past its timeout, or GitHub
  gave no usable answer (status, size, JSON, sha or date): the line names the class, never a body.
- **warn**: the head is more than ``PALACE_ROADMAP_LAG_DAYS`` newer than the newest planning drawer, or there is no
  planning drawer with a readable ``filed_at`` (blind: nothing to compare), or the newest drawer or the head is in
  the future by more than ``FUTURE_SKEW_MIN`` (clock skew).
- **ok**: the newest planning drawer is at most ``PALACE_ROADMAP_LAG_DAYS`` older than the head (or newer).

It is an activity heuristic, not proof of a useful roadmap: any drawer filed to that room resets it. The line carries
the wing, room, repository, branch, an 8-character sha, dates, day counts and drawer counts: never drawer text.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, label, line, read_var, run
from mine_lag import AWARE_RX, NAIVE_RX, instant

NAME = "palace-roadmap-sync"
NEXT = ("owner palace lane: file the next steps to the planning room (mempalace CLI or the daemon's /memory),"
        " then rerun this check")
ENV_FILE = Path.home() / ".config" / "palace-daemon" / "env"
TABLE = "mempalace_drawers"
QUERY_TIMEOUT_S = 20
HTTP_TIMEOUT_S = 20  # each socket operation
HTTP_DEADLINE_S = 20  # the whole fetch, end to end (a trickling answer counts)
MAX_BODY = 1 << 20  # one commit object is a few KB; more is not an answer
FUTURE_SKEW_MIN = 10
USER_AGENT = "palace-checks-roadmap-sync"
# matched with fullmatch: "$" alone would let a trailing newline through
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_BRANCH = re.compile(r"[A-Za-z0-9_./-]{1,100}")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SHA = re.compile(r"[0-9a-f]{40}")

# every stamp of the room, as text: parsed here, so a stamp of the right shape but no real date (February 30) is
# counted as unreadable instead of failing a SQL cast or out-sorting the valid stamps (xreview #426 r1.2). One room
# of one wing (147 drawers on 2026-12-20), on the indexed wing and room columns.
SQL = f"SELECT metadata->>'filed_at' FROM {TABLE} WHERE wing = %(wing)s AND room = %(room)s"
# psycopg's read_only applies to the transactions it starts, and under autocommit a SELECT starts none: the session
# default makes every statement read-only (xreview #426 r1.1)
READ_ONLY_SQL = "SET default_transaction_read_only = on"


class NoAnswer(Exception):
    """GitHub gave no usable answer; args[0] is a fixed reason, never response text."""


def settings() -> dict:
    s = {
        "repo": os.environ.get("PALACE_ROADMAP_REPO", "techempower-org/palace-daemon"),
        "branch": os.environ.get("PALACE_ROADMAP_BRANCH", "main"),
        "wing": os.environ.get("PALACE_ROADMAP_WING", "palace_daemon"),
        "room": os.environ.get("PALACE_ROADMAP_ROOM", "planning"),
        "lag_days": float(os.environ.get("PALACE_ROADMAP_LAG_DAYS", "7")),
    }
    if not (_REPO.fullmatch(s["repo"]) and _BRANCH.fullmatch(s["branch"]) and ".." not in s["branch"]
            and _NAME.fullmatch(s["wing"]) and _NAME.fullmatch(s["room"])):
        raise ValueError("bad PALACE_ROADMAP_REPO/BRANCH/WING/ROOM")
    if not 0 < s["lag_days"] <= 365:  # also false for nan
        raise ValueError("need 0 < PALACE_ROADMAP_LAG_DAYS <= 365")
    return s


def parse_head(body: bytes) -> tuple[str, dt.datetime]:
    """(sha, committer instant) from GitHub's commit object, or NoAnswer with a fixed reason."""
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise NoAnswer("not JSON") from None
    if not isinstance(obj, dict):
        raise NoAnswer("not a commit object")
    sha = obj.get("sha")
    commit = obj.get("commit")
    committer = commit.get("committer") if isinstance(commit, dict) else None
    when = committer.get("date") if isinstance(committer, dict) else None
    if not (isinstance(sha, str) and _SHA.fullmatch(sha)):
        raise NoAnswer("no commit sha")
    if not (isinstance(when, str) and re.fullmatch(AWARE_RX, when)):
        raise NoAnswer("no committer date")
    t = instant(when)
    if t is None:
        raise NoAnswer("no committer date")
    return sha, t


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not followed: urllib then raises the 3xx as an HTTPError, which is a fail line (r1.3)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch_head(repo: str, branch: str) -> tuple[str, dt.datetime]:
    """One GET with an end-to-end deadline: the socket timeout bounds each read, not a trickling answer, so the fetch
    runs in a daemon thread that is abandoned at HTTP_DEADLINE_S (the process then writes its fail line and exits)."""
    box: dict = {}

    def work():
        try:
            box["ok"] = _fetch_head(repo, branch)
        except NoAnswer as exc:
            box["err"] = exc
        except Exception as exc:  # noqa: BLE001 -- a class name only
            box["err"] = NoAnswer(type(exc).__name__)

    t = threading.Thread(target=work, name="roadmap-sync-fetch", daemon=True)
    t.start()
    t.join(HTTP_DEADLINE_S)
    if t.is_alive():
        raise NoAnswer(f"no answer in {HTTP_DEADLINE_S:g} s")
    if "err" in box:
        raise box["err"]
    return box["ok"]


def _fetch_head(repo: str, branch: str) -> tuple[str, dt.datetime]:
    url = f"https://api.github.com/repos/{repo}/commits/{urllib.request.quote(branch, safe='')}"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT})
    try:
        with _OPENER.open(req, timeout=HTTP_TIMEOUT_S) as resp:  # fixed https host, no redirect followed
            if resp.status != 200:
                raise NoAnswer(f"HTTP {resp.status}")
            body = resp.read(MAX_BODY + 1)
    except urllib.error.HTTPError as exc:
        raise NoAnswer(f"HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise NoAnswer(type(exc).__name__) from None
    if len(body) > MAX_BODY:
        raise NoAnswer("answer over 1 MiB")
    return parse_head(body)


def stamp(value) -> dt.datetime | None:
    """A filed_at of one of the two strict shapes that is also a real date and time, as an instant; else None."""
    if not isinstance(value, str) or not (re.fullmatch(NAIVE_RX, value) or re.fullmatch(AWARE_RX, value)):
        return None
    try:
        return instant(value)
    except (ValueError, OverflowError):  # a naive year 1 or 9999 has no local time at the range's edge
        return None


def newest_planning(conn, wing: str, room: str) -> tuple[int, dt.datetime | None, int]:
    """(drawers in the room, newest readable filed_at instant or None, drawers whose filed_at is unreadable: missing,
    of neither shape, or no real date)."""
    rows = conn.execute(SQL, {"wing": wing, "room": room}).fetchall()
    stamps = [stamp(r[0]) for r in rows]
    good = [t for t in stamps if t is not None]
    return len(rows), (max(good) if good else None), len(stamps) - len(good)


def _day(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")


def assess(s: dict, total: int, newest: dt.datetime | None, other: int, sha: str, head: dt.datetime,
           now: dt.datetime) -> tuple[str, str]:
    where = f"wing {label(s['wing'])} room {label(s['room'])}"
    tip = f"{s['repo']} {s['branch']} head {sha[:8]} of {_day(head)}"
    odd = f"; {other} with an unreadable filed_at not counted" if other else ""
    if head - now > dt.timedelta(minutes=FUTURE_SKEW_MIN):
        return "warn", f"{tip}: the head is in the future: clock skew, not compared{odd}"
    if newest is None:
        return "warn", f"no planning drawer with a readable filed_at in {where} ({total} drawers{odd}); {tip}: blind"
    if newest - now > dt.timedelta(minutes=FUTURE_SKEW_MIN):
        return "warn", f"newest drawer in {where} is in the future ({_day(newest)}): clock skew; {tip}{odd}"
    gap_d = (head - newest).total_seconds() / 86400
    fact = f"newest drawer in {where} {_day(newest)}, {total} drawers{odd}; {tip}"
    if gap_d > s["lag_days"]:
        return "warn", f"{fact}: the roadmap is {gap_d:.1f} d behind {s['branch']} (limit {s['lag_days']:g} d)"
    return "ok", f"{fact}: within {s['lag_days']:g} d of {s['branch']}"


def body() -> None:
    try:
        s = settings()
    except ValueError:
        emit(NAME, line(NAME, "fail", "invalid PALACE_ROADMAP_* settings", NEXT))
        return
    dsn = read_var(ENV_FILE, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        emit(NAME, line(NAME, "fail", "no MEMPALACE_POSTGRES_DSN in the daemon env file", NEXT))
        return
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
            conn.execute(READ_ONLY_SQL)
            conn.execute(f"SET statement_timeout = '{QUERY_TIMEOUT_S}s'")
            total, newest, other = newest_planning(conn, s["wing"], s["room"])
    except Exception as exc:  # noqa: BLE001 -- any database failure is a fail line
        why = (f"the planning lookup ran past {QUERY_TIMEOUT_S} s" if type(exc).__name__ == "QueryCanceled"
               else "the palace database could not be read")
        emit(NAME, line(NAME, "fail", f"{why} ({type(exc).__name__})", NEXT))
        return
    try:
        sha, head = fetch_head(s["repo"], s["branch"])
    except NoAnswer as exc:
        emit(NAME, line(NAME, "fail", f"GitHub gave no usable head for {s['repo']} {s['branch']}"
                                      f" ({exc.args[0]})", "owner palace lane: rerun; if it persists, check the"
                                                           " host's network and GitHub's status"))
        return
    state, fact = assess(s, total, newest, other, sha, head, dt.datetime.now(dt.timezone.utc))
    emit(NAME, line(NAME, state, fact, NEXT if state != "ok" else "owner palace lane"))


if __name__ == "__main__":
    sys.exit(run(NAME, body))
