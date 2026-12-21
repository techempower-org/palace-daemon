#!/usr/bin/env python3
"""CHECK palace-roadmap-sync: are this project's next steps in the palace as recent as its code?

CLAUDE.md asks every session to leave its next steps in wing ``palace_daemon``, room ``planning``, before it ends
("Roadmap Sync"). Until this check nothing measured it: on 2026-12-20 the newest drawer there was from 2026-05-29,
while main had moved every day since. This check compares the output (planning drawers) with the input (merges).

What it measures. Two instants:

- the newest ``filed_at`` among the shared drawers whose ``wing`` and ``room`` columns are ``PALACE_ROADMAP_WING``
  and ``PALACE_ROADMAP_ROOM`` (one indexed query on (wing, room), read-only session, ``QUERY_TIMEOUT_S`` statement
  timeout). ``filed_at`` comes in two shapes (mine_lag.py has the detail): ISO with an offset is maximised as an
  instant in SQL, naive local time as fixed-shape text and read as this host's local time; values of neither shape
  are counted and named on the line, never guessed. Private drawers are not read: a roadmap is shared by design;
- the committer time of the head of ``PALACE_ROADMAP_BRANCH`` in ``PALACE_ROADMAP_REPO`` on GitHub (one
  unauthenticated REST call, ``HTTP_TIMEOUT_S``, at most ``MAX_BODY`` bytes read). Merges here are squash merges, so
  the head's committer time is the newest merge.

- **fail**: invalid settings, no DSN, the database could not be read or the query ran past its timeout, or GitHub
  gave no usable answer (status, size, JSON, sha or date): the line names the class, never a body.
- **warn**: the head is more than ``PALACE_ROADMAP_LAG_DAYS`` newer than the newest planning drawer, or there is no
  planning drawer with a readable ``filed_at`` (blind: nothing to compare), or the newest drawer is in the future
  by more than ``FUTURE_SKEW_MIN`` (clock skew).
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
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, label, line, read_var, run
from mine_lag import AWARE_RX, NAIVE_RX, _lit, instant

NAME = "palace-roadmap-sync"
NEXT = ("owner palace lane: file the next steps to the planning room (mempalace CLI or the daemon's /memory),"
        " then rerun this check")
ENV_FILE = Path.home() / ".config" / "palace-daemon" / "env"
TABLE = "mempalace_drawers"
QUERY_TIMEOUT_S = 20
HTTP_TIMEOUT_S = 20
MAX_BODY = 1 << 20  # one commit object is a few KB; more is not an answer
FUTURE_SKEW_MIN = 10
USER_AGENT = "palace-checks-roadmap-sync"
_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_BRANCH = re.compile(r"^[A-Za-z0-9_./-]{1,100}$")
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")

# newest naive stamp as text (fixed shape sorts chronologically), newest offset stamp as an instant, and a count of
# stamps of neither shape; wing and room are the table's indexed columns
SQL = (
    f"SELECT count(*),"
    f" max(metadata->>'filed_at') FILTER (WHERE (metadata->>'filed_at') ~ {_lit(NAIVE_RX)}),"
    f" max((metadata->>'filed_at')::timestamptz) FILTER (WHERE (metadata->>'filed_at') ~ {_lit(AWARE_RX)}),"
    f" count(*) FILTER (WHERE NOT coalesce((metadata->>'filed_at') ~ {_lit(NAIVE_RX)}"
    f"   OR (metadata->>'filed_at') ~ {_lit(AWARE_RX)}, false))"
    f" FROM {TABLE} WHERE wing = %(wing)s AND room = %(room)s"
)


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
    if not (_REPO.match(s["repo"]) and _BRANCH.match(s["branch"]) and ".." not in s["branch"]
            and _NAME.match(s["wing"]) and _NAME.match(s["room"])):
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
    if not (isinstance(sha, str) and _SHA.match(sha)):
        raise NoAnswer("no commit sha")
    if not (isinstance(when, str) and re.match(AWARE_RX, when)):
        raise NoAnswer("no committer date")
    t = instant(when)
    if t is None:
        raise NoAnswer("no committer date")
    return sha, t


def fetch_head(repo: str, branch: str) -> tuple[str, dt.datetime]:
    url = f"https://api.github.com/repos/{repo}/commits/{urllib.request.quote(branch, safe='')}"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310 -- fixed https host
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


def newest_planning(conn, wing: str, room: str) -> tuple[int, dt.datetime | None, int]:
    """(drawers in the room, newest readable filed_at instant or None, drawers whose filed_at is of neither shape)."""
    total, naive, aware, other = conn.execute(SQL, {"wing": wing, "room": room}).fetchone()
    stamps = [t for t in (instant(naive) if naive else None, instant(aware) if aware else None) if t]
    return int(total or 0), (max(stamps) if stamps else None), int(other or 0)


def _day(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")


def assess(s: dict, total: int, newest: dt.datetime | None, other: int, sha: str, head: dt.datetime,
           now: dt.datetime) -> tuple[str, str]:
    where = f"wing {label(s['wing'])} room {label(s['room'])}"
    tip = f"{s['repo']} {s['branch']} head {sha[:8]} of {_day(head)}"
    odd = f"; {other} with a filed_at of neither shape not counted" if other else ""
    if newest is None:
        return "warn", f"no planning drawer with a readable filed_at in {where} ({total} drawers{odd}); {tip}: blind"
    if newest - now > dt.timedelta(minutes=FUTURE_SKEW_MIN):
        return "warn", f"newest drawer in {where} is in the future ({_day(newest)}): clock skew; {tip}{odd}"
    gap_d = (head - newest).total_seconds() / 86400
    fact = f"newest drawer in {where} {_day(newest)}, {total} drawers{odd}; {tip}"
    if gap_d > s["lag_days"]:
        return "warn", f"{fact}: the roadmap is {gap_d:.1f} d behind main (limit {s['lag_days']:g} d)"
    return "ok", f"{fact}: within {s['lag_days']:g} d of main"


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
            conn.read_only = True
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
