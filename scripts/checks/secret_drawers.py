#!/usr/bin/env python3
"""CHECK secret-drawers: did a new secret reach the palace in the last day?

Every write is redacted (mempalace.redact), so a credential printed into a session arrives as
``[redacted <kind> sha256:<8 hex>]``. Transcripts are mined again as they grow, so one secret
recurs in many drawers; what matters is a hash the palace has never held before.

- **fail**: text the current rules would still redact, in a drawer filed after the rules last
  loaded (palace-daemon's start): a writer skipped redaction. The line names wings (``label``:
  [A-Za-z0-9_.-], at most 48 characters) and kinds and counts; no drawer text, fragment or hash.
- **warn**: a hashed placeholder whose first appearance anywhere in the palace is inside the
  last ``WINDOW_HOURS``: a secret printed into a session was mined (wings and kinds named; the
  owner judges and rotates). "First mined" is not "first printed": the palace keeps no
  reliable print time (``authored_at`` is the mining time too), so an old transcript mined
  late shows here (2026-11-14: three of four were older lines mined after a reboot). Hashes
  of known-public values are listed in ``SECRET_CHECK_IGNORE`` (``kind:sha8`` items, local
  config; never the value) and skipped. Also warn: raw text in drawers filed *before* the
  rules last loaded, which a rule added since now matches (sweep candidates; 2026-11-14 the
  litellm shape matched 4).
- **ok** otherwise; the line still counts the window's unhashed redactions (``assignment``,
  ``code``, ``custom``: guessable values carry no hash, so they cannot be told apart).

Which drawers the line counts is in ``palace-secret-drawers.ids`` beside it (0600, replaced each run): one
tab-separated line per drawer and reason (raw, older, straddle, ambiguous, unscanned) with the table, the drawer
id (a split drawer's parent id), the wing and the kinds. Ids only: no text, fragment, offset or hash.

A run that reaches its deadline keeps what it left of the window; the next run judges that first (``Window``).

The miss behind it (2026-11-14): a LiteLLM key fragment printed into a transcript was found by
a person reading the transcript, not by anything watching the palace.
"""

from __future__ import annotations

import bisect
import collections
import contextlib
import datetime as dt
import hashlib
import http.client
import json
import multiprocessing
import multiprocessing.connection
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import checks_dir, emit, exc_reason, label, line, read_var, run

NAME = "palace-secret-drawers"
WINDOW_HOURS = 24
# A kind may be several words ("[redacted vault listed]"); one-word-only patterns reported those as "unknown".
PLACEHOLDER = re.compile(r"\[redacted ([a-z]+(?: [a-z]+)*)(?: sha256:[0-9a-f]{8})?\]")
HASHED_SQL = r"\[redacted ([a-z]+(?: [a-z]+)*) sha256:([0-9a-f]{8})\]"
TABLES = ("mempalace_drawers", "mempalace_private_drawers")


def filed(stamp: str | None) -> dt.datetime | None:
    """A drawer's filed_at: "…Z" is UTC, a naive stamp is local time (both are written)."""
    if not stamp:
        return None
    try:
        when = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        # A naive stamp the platform cannot convert (year 1, say) is unreadable too, not an error that
        # replaces the whole line (CodeRabbit on dbef7d26).
        return when if when.tzinfo else when.astimezone()
    except (ValueError, OverflowError, OSError):
        return None


def ignored(spec: str) -> set[tuple[str, str]]:
    """``kind:sha8`` items (space separated) → {(kind, sha8)}; anything else is skipped. A multi-word
    kind is written with underscores (``vault_listed:sha8`` for "vault listed"), since spaces separate items."""
    out = set()
    for item in spec.split():
        kind, _, digest = item.partition(":")
        if re.fullmatch(r"[a-z]+(?:_[a-z]+)*", kind) and re.fullmatch(r"[0-9a-f]{8}", digest):
            out.add((kind.replace("_", " "), digest))
    return out


def new_secrets(
    rows: Iterable[tuple[str, str, str, str]],
    since: dt.datetime,
    ignore: set[tuple[str, str]] = frozenset(),
) -> list[tuple[str, list[str]]]:
    """[(kind, wings)] for each hash whose earliest drawer anywhere was filed at or after
    ``since``, from (kind, hash, wing, filed_at) rows. The minimum is taken over parsed times,
    never as text ("…Z" and naive local stamps do not sort together). A hash none of whose
    stamps parse is not called new: its first appearance is unknown."""
    first: dict[tuple[str, str], dt.datetime] = {}
    wings: dict[tuple[str, str], set] = collections.defaultdict(set)
    for kind, digest, wing, stamp in rows:
        if (kind, digest) in ignore:
            continue
        when = filed(stamp)
        key = (kind, digest)
        wings[key].add(wing)
        if when is not None and (key not in first or when < first[key]):
            first[key] = when
    return sorted(
        (kind, sorted(wings[(kind, digest)]))
        for (kind, digest), when in first.items()
        if when >= since
    )


# Metadata is scanned by default: every string anywhere in it (nested lists and maps included), so a
# field that copies drawer text (aaak_source: the verbatim diary line; entities: names taken from the
# text) is covered, and so is one a writer adds later. No field is exempt here: each value is judged by
# the write path's own function (mempalace.redact.redact_metadatas), under the key it is stored under,
# so a digest or an id a write keeps (source_key, a bundle's content_hash) is never a raw run, and a
# rule a write gains is not one this file can forget. Keys, which a write leaves alone, are judged by redact().
# Field names the line may print: fixed here, never taken from the data (a key is the writer's text
# and can itself be secret-shaped; xreview r1 of #386). A hit anywhere else is "other_metadata".
_NAMED_META = frozenset({"aaak_source", "entities"})
# Bounds on one drawer's metadata: levels, nodes visited (any type: a key, a string, a number, a
# container), and characters of text, in total and in one string (also the most a metadata value may
# hold to be fetched at all: the query sends a larger one as NULL with a flag). Past any of them the
# drawer is reported as not fully scanned (UNSCANNED), never taken as clean (xreview r2/r3 of #386).
_META_DEPTH = 8
_META_NODES = 20_000
_META_TEXT_MAX = 1_000_000
_META_TEXT_TOTAL = 4_000_000
UNSCANNED = "other_metadata.unscanned"
# A value the query did not send: metadata over _META_TEXT_MAX, or a split drawer over SPLIT_MAX_CHARS. Ellipsis,
# since it is told by identity and must stay itself when it is sent to a worker; JSON has no such value.
TOO_BIG = ...


class _Pairs(list):
    """A JSON object decoded as its (key, value) pairs, every one kept: json.loads keeps only the
    last of two equal keys, which would drop a value the walk must scan (xreview r3/r4 of #386)."""


def _pairs(pairs):
    return _Pairs(pairs)


# A write keeps a whole hex value under any ``*_id`` key. Under one of these names that value can be the credential
# itself (a webhook id is a bearer credential, #692), so the check does not take the write's word for it. The names are
# the redactor's own (mempalace#835); this copy stands in while the installed one has none. "author", "tokenizer" and
# "secretary" only start like one.
_CREDENTIAL_KEY = re.compile(
    r"(?i:webhook|passw|passphrase|credential|bearer|(?:api|private|access)[-_]?key)"
    r"|(?i:secret)(?!ar|(?<=SECRET)AR)"
    r"|(?i:token)(?!i[sz]|(?<=TOKEN)I[SZ])"
    r"|(?i:auth)(?!or(?!i[sz])|(?<=AUTH)OR(?!I[SZ]))"
)
# A digest OF a credential is not one: under these names the write's judgement stands.
_DIGEST_KEY = re.compile(r"(?i)(?:^|[_-])(?:hash|sha\d*|digest|checksum|etag|fingerprint)\Z")
# At any depth inside a key that names a credential, an id is taken for one of its ids; a deeper digest is not.
_ID_KEY = re.compile(r"(?i)(?:^|_)ids?\Z")


def credential_key(redactor) -> re.Pattern:
    """The pattern of keys that name a credential: the ``redactor`` module's, else this file's copy."""
    theirs = getattr(redactor, "_CREDENTIAL_KEY", None)
    return theirs if isinstance(theirs, re.Pattern) else _CREDENTIAL_KEY


def _meta_leaves(meta, names: re.Pattern = _CREDENTIAL_KEY) -> tuple[list[tuple[str, str, tuple | None]], bool]:
    """([(label, text, place)], complete) for the strings in a drawer's metadata: values and keys, at any
    depth. ``label`` is the top-level field when it is in ``_NAMED_META``, else "other_metadata" (a
    key is always "other_metadata"). ``place`` is (key, whether it is a top-level one, whether the key
    that holds its map names a credential, whether any key above it does) for a value that sits directly under a
    key, else None (a key itself, a list's item): a write judges the first kind by its key. ``names`` tells a
    credential's key; a list hands on what is above it.
    Metadata given as text is decoded keeping every pair of a repeated
    key; text that is not JSON is scanned as it is, and JSON nested too deep to decode is UNSCANNED.
    The walk holds one iterator per level and spends budgets of nodes and characters, so its work and
    memory are bounded whatever the shape."""
    if meta is TOO_BIG:
        return [], False
    if isinstance(meta, str):
        if len(meta) > _META_TEXT_MAX:
            return [], False
        try:
            meta = json.loads(meta, object_pairs_hook=_pairs)
        except RecursionError:
            # JSON nested too deep to decode: its strings stay escaped ("\uXXXX" can hide a key from
            # the redactor), so scanning the text would claim coverage it does not have.
            return [], False
        except json.JSONDecodeError:
            return [("other_metadata", meta, None)], True  # not JSON: the text is the value
        except ValueError:
            # valid JSON the decoder refuses (an integer past Python's digit limit, xreview r5):
            # still escaped, so not scanned as text either
            return [], False
    out: list[tuple[str, str, tuple | None]] = []
    budget = _META_NODES
    chars = _META_TEXT_TOTAL

    def take(field: str, text: str, place: tuple | None = None) -> bool:
        """Keep one string to scan; False when it is over a character budget."""
        nonlocal chars
        chars -= len(text)
        if len(text) > _META_TEXT_MAX or chars < 0:
            return False
        out.append((field, text, place))
        return True

    def visit(
        value, top: str | None, depth: int, stack: list, above: tuple[bool, bool], place: tuple | None = None
    ) -> bool:
        """Take one node; False when the walk must stop (out of a budget or too deep). ``above``: whether the
        nearest key above what the node holds names a credential, and whether any does."""
        nonlocal budget
        budget -= 1
        if budget < 0:
            return False
        if isinstance(value, str):
            return take(top if top in _NAMED_META else "other_metadata", value, place)
        elif isinstance(value, (dict, list, tuple)):
            if depth >= _META_DEPTH:
                return False
            is_map = isinstance(value, (dict, _Pairs))
            it = iter(value.items()) if isinstance(value, dict) else iter(value)
            stack.append((it, is_map, top, depth + 1, above))
        return True

    stack: list = []
    if not visit(meta, None, 0, stack, (False, False)):
        return out, False
    while stack:
        it, is_map, top, depth, above = stack[-1]
        nxt = next(it, _END)
        if nxt is _END:
            stack.pop()
            continue
        if not is_map:
            if not visit(nxt, top, depth, stack, above):
                return out, False
            continue
        key, child = nxt
        if isinstance(key, str):
            budget -= 1
            if budget < 0 or not take("other_metadata", key):
                return out, False
        field = key if depth == 1 else top
        named = isinstance(key, str) and not isinstance(child, str) and names.search(key) is not None
        if not visit(child, field, depth, stack, (named, named or above[1]), (key, depth == 1, *above)):
            return out, False
    return out, True


_END = object()

# The whole run stops this long after the process started (Flow da26f153). The unit's TimeoutStartSec is
# 15 min, and a killed check writes no line at all: over a 24 h window of 192,742 drawers the check took 1727 s
# (12-27). The deadline is checked between rows: on every row the window count and the window scan fetch,
# before the window cut, and before each drawer is judged; the split pass's own deadline is cut to it
# (_deadlines). Past it the run stops reading, still writes its line, and says how far it got (WindowProgress):
# a warn at least, never ok. It is best-effort, a rule for the verdict and not a hard bound: it cannot interrupt
# a fetch already in flight (the server's next page, bounded by the 150 s statement_timeout) or one redaction.
# The 3 min left of the unit's 15 cover one statement timeout and the queries before the scan.
RUN_DEADLINE_S = 12 * 60
PROCESS_STARTED = time.monotonic()  # at import: the unit runs this file as __main__, so the process's start
DEADLINE_STEP = "palace lane: the window outgrew the run deadline; judge the rest of it"
KEPT_STEP = "palace lane: the window outgrew the run deadline; the next run judges the rest first"


def _deadlines(process_started: float, body_started: float) -> tuple[float, float]:
    """(run deadline, split-pass deadline) as ``time.monotonic()`` values. The split pass's time comes out of
    the run's budget: its deadline never passes the run's."""
    run_deadline = process_started + RUN_DEADLINE_S
    return run_deadline, min(body_started + SPLIT_DEADLINE_S, run_deadline)


# What a cut run did not judge is carried: its window and a position in it go to CARRIED_FILE, and the next run reads
# the rest of that window before its own (Flow 74811eb2). Before, the next run's fresh 24 h was all it looked at, so
# those drawers could age out unjudged. Only a run that stopped at its deadline leaves one; a run that failed leaves
# the file as it found it, and its line says fail.
CARRIED_FILE = "palace-secret-drawers.carried.json"
STAMP_SLACK = dt.timedelta(hours=14)  # filed_at is text, "…Z" or naive local: read this much wider, then cut exactly


class Window(NamedTuple):
    """The drawers filed in [start, end), and how far they are judged. ``at``: (table, wing, filed_at, id) of a drawer
    up to which every one is judged, None for none. The tables are read in ``TABLES``' order, each by wing, filed_at
    and id, so this one position says it for every wing: those before it are finished, those after it not begun."""

    start: dt.datetime
    end: dt.datetime
    at: tuple[str, str, str, str] | None = None

    def rest(self):
        """(table, position or None) for each table that may still hold drawers to judge."""
        first = TABLES.index(self.at[0]) if self.at else 0
        for i, table in enumerate(TABLES[first:]):
            yield table, self.at if i == 0 else None


def _save_json(path: Path, data) -> None:
    """Replace ``path`` by ``data`` in one step, readable by the owner only. Raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")  # its own name: overlapping runs never share one
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(json.dumps(data))
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def load_carried(path: Path) -> list[Window] | None:
    """The windows cut runs left, oldest first; None when there is a file that cannot be read as such."""

    def instant(text) -> dt.datetime:
        when = dt.datetime.fromisoformat(text)
        if when.tzinfo is None:
            raise ValueError("no time zone")
        return when

    try:
        out = []
        for item in json.loads(path.read_text(encoding="utf-8"))["windows"]:
            at = item["at"]
            if at is not None:
                table, wing, stamp, key = at
                if table not in TABLES or not all(isinstance(v, str) for v in (wing, stamp, key)):
                    raise ValueError("not a position")
                at = (table, wing, stamp, key)
            out.append(Window(instant(item["start"]), instant(item["end"]), at))
        return sorted(out, key=lambda w: w.start)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save_carried(path: Path, took: list[Window], left: list[Window]) -> bool:
    """Put ``left`` in the place of the windows this run ``took`` from the file; False when it cannot be written. The
    file is read again first, so a window that another run added meanwhile stays."""
    now = load_carried(path)
    keep = [w for w in now or [] if w not in took] + left
    try:
        if keep:
            rows = [{"start": w.start.isoformat(), "end": w.end.isoformat(), "at": w.at} for w in keep]
            _save_json(path, {"windows": rows})
        elif now != []:
            path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


class WindowProgress:
    """How far the run got in its ``windows``: the carried ones, oldest first, then its own, the last. ``late``: the
    scan stopped at the deadline. ``judged``: drawers judged, by wing. ``totals``: the windows' drawers by wing, counted
    before the scan (None when the count itself was cut). ``carried`` and ``carried_total``: the drawers of the carried
    windows among them. ``kept``: whether what is left was saved for the next run (None: nothing was)."""

    def __init__(self, windows: list[Window] | None = None) -> None:
        self.late = False
        self.judged: collections.Counter = collections.Counter()
        self.totals: collections.Counter | None = None
        self.windows = windows or []
        self.carried = self.carried_total = 0
        self.kept: bool | None = None
        self._next = 0  # the first drawer handed out that has no answer, by its number in the stream
        self._handed = 0
        self._out: dict[int, tuple[Window, tuple]] = {}  # number -> its window and position, from _next on
        self._answered: set[int] = set()  # the numbers past _next that have one: workers answer in any order
        self._reached: tuple[Window, tuple] | None = None  # the last drawer before _next

    def handed(self, window: Window, at: tuple) -> None:
        """The next drawer of the stream: called for each, in its order, before the drawer is given to a judge."""
        self._out[self._handed] = (window, at)
        self._handed += 1

    def answered(self, number: int, wing: str) -> None:
        """Drawer ``number`` of the stream was judged."""
        self.judged[wing] += 1
        if number not in self._out:
            return  # a caller that keeps no positions
        self.carried += self._out[number][0] is not self.windows[-1]
        self._answered.add(number)
        while self._next in self._answered:
            self._answered.remove(self._next)
            self._reached = self._out.pop(self._next)
            self._next += 1

    def left(self) -> list[Window]:
        """What the next run must judge: nothing unless the run was cut. A drawer judged after one that was not is
        judged again."""
        if not self.late:
            return []
        if self._reached is None:
            return list(self.windows)
        window, at = self._reached
        i = next(i for i, w in enumerate(self.windows) if w is window)
        return [window._replace(at=at), *self.windows[i + 1 :]]


def _close(rows) -> None:
    close = getattr(rows, "close", None)
    if close:
        close()


def count_window(rows: Iterable[tuple], deadline: float | None):
    """The window's drawers by wing, from (wing, filed_at) rows already cut to the window; None when the
    deadline passed before the count was done (the stream is then closed)."""
    totals: collections.Counter = collections.Counter()
    for row in rows:
        if deadline is not None and time.monotonic() > deadline:
            _close(rows)
            return None
        totals[row[0]] += 1
    return totals


def _as_judged(text: str, place: tuple | None, redact, redact_metadatas, names: re.Pattern = _CREDENTIAL_KEY) -> str:
    """One metadata string as a write would store it at its place (see _meta_leaves), or as the full ``redact``
    leaves it when the write keeps it under a key that names a credential, directly inside one, or as an id at any
    depth inside one (the write is asked without the keys above, so it cannot say)."""
    if place is None or redact_metadatas is None:
        return redact(text)
    key, top, parent, inside = place
    if top:
        out = redact_metadatas([{key: text}])[0][key]
    else:
        out = redact_metadatas([{"": {key: text}}])[0][""][key]  # nested: a write's top-level rules do not apply
    if out != text:
        return out
    if parent or (
        isinstance(key, str)
        and ((names.search(key) and not _DIGEST_KEY.search(key)) or (inside and _ID_KEY.search(key)))
    ):
        return redact(text)
    return out


# One run judges a metadata string once for each place it stands in (_judge_once). Every call of the write path's
# functions costs about 0.2 ms however short the text (they look at the rules' files first), and a drawer holds some
# thirty strings, nearly all of them the last drawer's: judged one by one they cost nine times what an 800-character
# drawer's own text does, and took the check past its unit's 15 min (Flow da26f153). The last _KEEP_ENTRIES
# used are kept. Of a string longer than _KEEP_CHARS with its key only a sha256 is kept, and only when it is clean: the
# whole text of a split diary entry is copied onto each of its chunks (aaak_source, some 24,000 characters at 54 ms), and
# judging it for every chunk was 252 s of a 614 s scan (12-27). One with a hit is judged each time, so what is kept stays
# small.
_KEEP_ENTRIES = 1 << 16
_KEEP_CHARS = 512


def _judge_once(redact, redact_metadatas, names: re.Pattern):
    """``_as_judged`` for one run, as ``judge(text, place)``. The whole place is part of what is looked up: the same
    value can be clean under one key and a hit under another. A value is judged by the rules of the moment it is
    first seen, so a vault value that changes during the run is not looked for in the strings already judged."""

    seen: dict = {}  # least recently used first: (text, place) to its judgement, or the digest of a long pair to None

    def judge(text: str, place: tuple | None) -> str:
        asked = (text, place)
        long = len(text) + len(str(place[0]) if place else "") > _KEEP_CHARS
        key = hashlib.sha256(repr(asked).encode()).digest() if long else asked
        if key in seen:
            out = seen[key] = seen.pop(key)  # now the last one used
            return text if long else out
        out = _as_judged(text, place, redact, redact_metadatas, names)
        if not long or out == text:
            seen[key] = None if long else out
            if len(seen) > _KEEP_ENTRIES:
                del seen[next(iter(seen))]
        return out

    return judge


# The redactions are nearly all of the run and need no database, so body() gives them to WORKERS processes (4: about
# 2.9 times one process's speed, measured on made-up drawers). A page is one message to a worker: at most PAGE_JOBS
# jobs, closed early at PAGE_CHARS characters of document, so one worker is not handed a page of large drawers.
WORKERS = 4
PAGE_JOBS = 100
PAGE_CHARS = 200_000
LATE = "late"  # the answer to a job the deadline passed before: it was not judged


class WorkerFailed(Exception):
    """A worker raised or died: some drawers have no answer, so the run has no verdict."""


def judges(redact, redact_metadatas=None, names: re.Pattern = _CREDENTIAL_KEY) -> dict:
    """The two kinds of job, by name, as the parent or a worker runs them. ``drawer``: (document, *metadata) to
    (unhashed redactions, {label: runs}). ``runs``: (runs of a split drawer's documents, deadline) to one
    ``_straddles`` answer for each, or LATE. What was judged once is kept for as long as this dict is."""
    judge = _judge_once(redact, redact_metadatas, names)

    def runs(docs: list[list[str]], deadline: float | None) -> list:
        def late() -> bool:
            return deadline is not None and time.monotonic() > deadline

        out = []
        for d in docs:
            try:
                out.append(LATE if late() else _straddles(d, redact, late))
            except _Late:
                out.append(LATE)
        return out

    return {"drawer": lambda *job: _judge_drawer(redact, judge, names, *job), "runs": runs}


def _judge_drawer(redact, judge, names: re.Pattern, doc: str | None, meta=None):
    found: collections.Counter = collections.Counter()
    doc = doc or ""
    unhashed = sum(1 for m in PLACEHOLDER.finditer(doc) if "sha256:" not in m.group(0))
    texts = [("", doc, redact(doc))]
    if meta is not None:
        leaves, complete = _meta_leaves(meta, names)
        texts += [(field, text, judge(text, place)) for field, text, place in leaves]
        if not complete:
            found[UNSCANNED] += 1
    for field, text, cleaned in texts:
        if cleaned == text:
            continue
        # a change that adds no placeholder is still a change: "unknown", never a miss
        added = collections.Counter(PLACEHOLDER.findall(cleaned)) - collections.Counter(PLACEHOLDER.findall(text))
        for kind, k in (added or {"unknown": 1}).items():
            found[f"{field}.{kind}" if field else kind] += k
    return unhashed, dict(found)


def _serve(conn, others, work: dict) -> None:
    """A worker: answer pages until the parent closes its end. An error goes back as its class name and, for the
    vault's, its allowlisted reason (exc_reason), never as text, which could hold a drawer's."""
    for other in others:
        other.close()  # the parent's ends, copied by the fork: held here, they would keep the pipes open
    with contextlib.suppress(EOFError, BrokenPipeError, ConnectionResetError, KeyboardInterrupt):
        while True:
            kind, page = conn.recv()
            try:
                answer = (True, [work[kind](*job) for job in page])
            except Exception as exc:  # noqa: BLE001 -- the parent reports it
                answer = (False, exc_reason(exc))
            conn.send(answer)


def _other_threads() -> int:
    """The live Python threads besides this one. A fork copies only the caller, so a lock another holds would stay
    locked in the worker: body() forks only at 0. That is the case when the unit runs this file (a process of its own,
    not the daemon). A thread that C code started is not counted."""
    return threading.active_count() - 1


class Workers:
    """``count`` processes that run ``judges`` jobs. Forked, so they hold the rules the parent loaded; made before
    the parent opens its database connection or starts a thread, since a fork must copy neither (body() asks
    _other_threads() first). Each has one page at a time, over its own pipe, so a worker that dies is seen at once (its
    pipe ends) and nothing can deadlock. They hold no state worth saving: close() kills them."""

    def __init__(self, count: int, work: dict) -> None:
        ctx = multiprocessing.get_context("fork")
        self.procs, self.conns = [], []
        try:
            for _ in range(count):
                ours, theirs = ctx.Pipe()
                self.conns.append(ours)
                with theirs:  # the worker holds its own copy
                    proc = ctx.Process(target=_serve, args=(theirs, list(self.conns), work), daemon=True)
                    proc.start()
                self.procs.append(proc)
        except BaseException:
            self.close()  # no one else can: the caller has no object
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        for proc in self.procs:
            proc.kill()
        for proc in self.procs:
            proc.join()
        for conn in self.conns:
            conn.close()

    def map(self, kind: str, jobs: Iterable[tuple], deadline: float | None):
        """``judged`` over the workers: the answers come in any order. Past the deadline no answer is waited for:
        every job without one is LATE. A run is over then, or after a failure: the pages out are not collected."""
        idle, out = list(self.conns), {}

        def collect(timeout: float | None):
            for conn in multiprocessing.connection.wait(list(out), timeout):
                try:
                    good, answer = conn.recv()
                except (EOFError, ConnectionResetError):
                    raise WorkerFailed("a worker process died") from None
                if not good:
                    raise WorkerFailed(f"a worker raised {answer}")
                idle.append(conn)
                yield from zip(out.pop(conn), answer)

        def left() -> float | None:
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        def late() -> bool:
            return deadline is not None and time.monotonic() > deadline

        for page in _pages(jobs):
            while not idle and not late():
                yield from collect(left())
            if late():
                yield from ((keep, LATE) for keep, _job in page)
                continue
            conn = idle.pop()
            try:
                conn.send((kind, [job for _keep, job in page]))
            except (BrokenPipeError, ConnectionResetError):
                raise WorkerFailed("a worker process died") from None
            out[conn] = [keep for keep, _job in page]
        while out and not late():
            yield from collect(left())
        for keeps in out.values():
            yield from ((keep, LATE) for keep in keeps)


def _pages(jobs: Iterable[tuple]):
    page, chars = [], 0
    for keep, job in jobs:
        page.append((keep, job))
        docs = job[0] or ""
        chars += len(docs) if isinstance(docs, str) else sum(len(d) for run in docs for d in run)
        if len(page) >= PAGE_JOBS or chars >= PAGE_CHARS:
            yield page
            page, chars = [], 0
    if page:
        yield page


def judged(kind: str, jobs: Iterable[tuple], deadline: float | None, work: dict, workers: Workers | None = None):
    """(what the caller keeps of a job, its answer or LATE) for each (keep, job) of ``jobs``: here, one after
    another, or on ``workers``. The deadline is checked before each job here, before each page there."""
    if workers is not None:
        yield from workers.map(kind, jobs, deadline)
        return
    for keep, job in jobs:
        late = deadline is not None and time.monotonic() > deadline
        yield keep, LATE if late else work[kind](*job)


def scan_window(
    rows: Iterable[tuple],
    redact,
    rules_since: dt.datetime | None,
    skew: bool = False,
    redact_metadatas=None,
    names: re.Pattern = _CREDENTIAL_KEY,
    deadline: float | None = None,
    progress: WindowProgress | None = None,
    workers: Workers | None = None,
    ids: list | None = None,
):
    """(raw hits since the rules loaded, raw hits in older drawers, unhashed redactions, rows)
    from (wing, filed_at, document[, metadata[, (table, drawer id)]]); the hits by (wing, kind), a metadata hit as
    ``<field>.<kind>`` (field from ``_NAMED_META`` or "other_metadata"), and a metadata walk cut short
    as ``other_metadata.unscanned``. ``redact_metadatas`` is the write path's function for metadata values;
    without it (a test of the walk alone) they are judged by ``redact``. ``names`` tells a key that names a
    credential (see credential_key). With ``rules_since`` unknown every raw hit
    counts as current. With ``skew`` (the daemon runs another redactor than the disk's) every hit is older, timed or
    not (CodeRabbit on #458). Past ``deadline`` (a ``time.monotonic()`` value, checked before each drawer is
    judged) the stream is closed and ``progress.late`` set; ``progress.judged`` counts the drawers judged, by wing.
    With ``workers`` the drawers are judged there, by the functions they were made with. With ``ids`` (a list)
    each drawer counted is appended to it (see ``_note_window``)."""
    raw: dict[tuple[str, str], int] = collections.Counter()
    older: dict[tuple[str, str], int] = collections.Counter()
    unhashed = 0
    n = 0
    jobs = (((i, wing, stamp, rest[1:2]), (doc, *rest[:1])) for i, (wing, stamp, doc, *rest) in enumerate(rows))
    work = judges(redact, redact_metadatas, names)
    for (i, wing, stamp, ref), answer in judged("drawer", jobs, deadline, work, workers):
        if answer == LATE:
            if progress is not None:
                progress.late = True
            _close(rows)
            break
        n += 1
        if progress is not None:
            progress.answered(i, wing)
        when = filed(stamp)
        bucket = older if skew or (rules_since and when and when < rules_since) else raw
        unhashed += answer[0]
        for label, k in answer[1].items():
            bucket[(wing, label)] += k
        if ids is not None and answer[1]:
            _note_window(ids, "raw" if bucket is raw else "older", (ref or [None])[0], wing, answer[1])
    return raw, older, unhashed, n


# The ids file: which drawers the line counts, so a fail needs no hand probe to find them (Flow da60fb92). One
# tab-separated line per drawer and reason: reason, table, drawer id (a split drawer's parent id), wing, kinds.
# Never text, a fragment, an offset into text or a hash: the file holds names the palace gave, nothing it was given.
IDS_FILE = f"{NAME}.ids"
_PLAIN_ID = re.compile(r"[A-Za-z0-9_.:@+-]{1,200}")


def _note_window(ids: list, reason: str, ref, wing: str, found: dict) -> None:
    """A window drawer's entries: its hits under ``reason`` (raw or older), and "unscanned" when its metadata
    walk was cut short. ``ref`` is (table, drawer id), or None when the row carried none."""
    table, ident = ref if ref else (None, None)
    kinds = sorted(k for k in found if k != UNSCANNED)
    if kinds:
        ids.append((reason, table, ident, wing, ",".join(kinds)))
    if UNSCANNED in found:
        ids.append(("unscanned", table, ident, wing, UNSCANNED.split(".")[0]))


def ids_text(entries: Iterable[tuple], note: str) -> str:
    """The ids file's text: a header with ``note``, then one line per entry. An id that is not a plain name is
    written as ``?`` (it could carry text); a wing as the line writes it (``label``)."""
    out = [f"# {NAME} {note}: reason, table, drawer id (a split drawer's parent id), wing, kinds; ids only"]
    for reason, table, ident, wing, kinds in entries:
        plain = ident if isinstance(ident, str) and _PLAIN_ID.fullmatch(ident) else "?"
        out.append("\t".join((reason, table or "-", plain if ident is not None else "-", label(wing),
                              re.sub(r"[^A-Za-z0-9_., -]", "?", kinds)[:200])))
    return "\n".join(out) + "\n"


def save_ids(entries: Iterable[tuple], note: str) -> str:
    """Replace the ids file: written aside, 0600 from its creation (the mode is the open's, never a chmod after),
    then renamed over the old one. "" when saved, else the words the line carries to say it was not."""
    tmp = None
    try:
        out = checks_dir()
        out.mkdir(parents=True, exist_ok=True)
        tmp = out / f"{IDS_FILE}.{os.getpid()}.tmp"
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(ids_text(entries, note))
        os.replace(tmp, out / IDS_FILE)
        return ""
    except OSError as exc:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()
        return f" [ids not saved: {type(exc).__name__}]"


# A drawer above chunk_size is stored as chunks, and each stored row was redacted on its own: a secret
# across a cut reached the redactor as two fragments, each possibly too short for its rule, and was
# stored (techempower-org/mempalace#667). A per-row scan cannot see it. Each split drawer is joined
# whole and redacted once: source text the whole hides and its chunks, redacted one by one, leave raw is a
# straddle. Whole, not a window either side of each cut, so a needle longer than any window, a secret across
# three chunks, and a join that extends or merges a match already in one chunk are all seen (xreview r1).
STRADDLE = "straddle"
SPLIT_MAX_CHARS = 1 << 20  # characters (str length, as Postgres length()); a longer split drawer is not joined
# Why a split drawer, or part of one, was not judged; each is counted in chunk boundaries.
UNJOINED = ("bad_index", "gap", "too_big", "ambiguous", "out_of_time", "lone")
# The pass stops this long after the check started, so a palace that grows past the unit's
# TimeoutStartSec=15min still writes a line. It is checked on every row the stream delivers, before each run
# of chunks, inside a run after each redaction (xreview r2), and after a run's placement and comparison
# (xreview r4), so a run the deadline passes inside is never published as judged. That is a rule for the
# verdict, not a bound on the time: the work between two clock reads (a redaction of up to SPLIT_MAX_CHARS,
# or a placement and comparison) is not interrupted. Waiting for the server's next row is bounded by the statement_timeout
# the query sets, not by this. Past it the stream is closed, not read to its end: the boundaries reached are
# counted as out_of_time and the rest is said unread. The run deadline cuts it (_deadlines): split time
# comes out of the run's budget.
SPLIT_DEADLINE_S = 12 * 60
SPLIT_UNREAD = "unread"  # key in the not-joined counter: 1 when the stream was closed at the deadline


def _place(src: str, out: str):
    """Where each placeholder in ``out`` (``src`` redacted) stands in ``src``: a list of (certain start, certain
    end, possible start, possible end, kind), or None when the text between placeholders is not ``src``'s own.

    Redaction copies the text between placeholders verbatim and in order, and each placeholder stands for at
    least one character. So the segments are placed twice, leftmost and rightmost (``str.find``, ``str.rfind``);
    every valid placement lies between the two. A placeholder certainly hides what lies between the latest end
    of the segment before it and the earliest start of the one after, and possibly hides what lies between the
    earliest end and the latest start. Where the two placements agree the two spans are one (most text); where
    they differ (periodic text around a placeholder) the caller judges with both bounds. No alignment search,
    so the work is bounded by the text's length (CodeRabbit on b070e32a: difflib's was not, and could align
    repeats to the wrong place)."""
    marks = list(PLACEHOLDER.finditer(out))
    if not marks:
        return [] if out == src else None
    segs, kinds, prev = [], [], 0
    for m in marks:
        segs.append(out[prev : m.start()])
        kinds.append(m.group(1))
        prev = m.end()
    segs.append(out[prev:])
    n, k = len(src), len(segs) - 1
    if not (src.startswith(segs[0]) and src.endswith(segs[-1])) or len(segs[0]) + len(segs[-1]) + k > n:
        return None
    left, at = [0], len(segs[0])
    for s in segs[1:-1]:
        i = src.find(s, at + 1)
        if i < 0:
            return None
        left.append(i)
        at = i + len(s)
    last = n - len(segs[-1])
    if last < at + 1:
        return None
    left.append(last)
    right, nxt = [last], last
    for s in reversed(segs[1:-1]):
        i = src.rfind(s, 0, nxt - 1)
        if i < 0:
            return None
        right.append(i)
        nxt = i
    if nxt - 1 < len(segs[0]):
        return None
    right.append(0)
    right.reverse()
    return [
        (right[j] + len(segs[j]), left[j + 1], left[j] + len(segs[j]), right[j + 1], kinds[j]) for j in range(k)
    ]


class _Late(Exception):
    """The deadline passed inside a run: the run is counted as out_of_time, never judged."""


def _union(spans: list[tuple[int, int]]):
    """The sorted, merged union of half-open spans, as (starts, intervals) for :func:`_gap`."""
    merged: list[list[int]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [a for a, _b in merged], merged


def _gap(union, a: int, b: int) -> bool:
    """True when some position of [a, b) lies outside ``union``. Merged intervals do not touch, so [a, b) is
    covered only when one interval holds all of it: one bisect, whatever the text's length."""
    starts, merged = union
    i = bisect.bisect_right(starts, a) - 1
    return i < 0 or merged[i][1] < b


def _straddles(docs: list[str], redact, late=None):
    """(kinds, uncertain) for one run of chunks. ``kinds`` counts the placeholders that the drawer redacted
    whole certainly puts over source text its chunks, redacted one by one, certainly leave raw (a placeholder
    already stored in the text is not raw text); ``uncertain`` is True when some placeholder might, and the
    placements cannot say (the run is then counted as not judged, never as clean), or None when the text
    between placeholders is not the source's own. The other direction, a chunk that alone matches a rule the
    whole does not (a long run cut mid-way, its fragment token-shaped), leaks nothing and is not counted; a
    repair that re-splits a drawer can leave such chunks, and the line must not stay red over them. Counted per
    placeholder of the whole, so a match only a chunk has, elsewhere, takes nothing off the count.

    Equal redacted text is not taken as equal coverage: with unhashed placeholders the whole and the chunks
    can render the same string while the whole hides a character the chunks leave raw (xreview r2: chunks
    xaa|aay, whole xPaPy, chunks xPa + Py), so placement always runs once the whole hides anything. Coverage
    is kept as merged span unions queried by bisect (:func:`_union`, :func:`_gap`), so the work after the
    redactions grows with the number of placeholders, not with the text times the placeholders. ``late`` is
    called after each redaction; when it says the deadline passed, :class:`_Late` is raised."""
    whole = "".join(docs)
    cleaned = redact(whole)
    # Checked before the no-change answer too: a run the deadline passed inside is out_of_time, never
    # joined, whatever its redaction found (xreview r3).
    if late is not None and late():
        raise _Late
    if cleaned == whole:
        # The whole hides nothing, so nothing the chunks leave raw is hidden by it; the chunks need no
        # redaction of their own (most drawers).
        return collections.Counter(), False
    # Placeholders already stored in the text are not raw text: covered for both bounds.
    stored = [(m.start(), m.end()) for m in PLACEHOLDER.finditer(whole)]
    sure, maybe = list(stored), list(stored)  # spans the chunks certainly / possibly hid
    at = 0
    for d in docs:
        spans = _place(d, redact(d))
        if late is not None and late():
            raise _Late
        if spans is None:
            return None
        for ca, cb, pa, pb, _kind in spans:
            if cb > ca:
                sure.append((at + ca, at + cb))
            if pb > pa:
                maybe.append((at + pa, at + pb))
        at += len(d)
    spans = _place(whole, cleaned)
    if spans is None:
        return None
    sure_u, maybe_u = _union(sure), _union(maybe)
    found, uncertain = collections.Counter(), False
    for ca, cb, pa, pb, kind in spans:
        if cb > ca and _gap(maybe_u, ca, cb):
            found[kind] += 1  # hides a character the chunks certainly left raw
        elif pb > pa and _gap(sure_u, pa, pb):
            uncertain = True  # might hide one: the placements cannot say
    # Once more after the placement and the comparison, before anything is published: a run the deadline
    # passed inside is out_of_time, wherever in the run it passed (xreview r4).
    if late is not None and late():
        raise _Late
    return found, uncertain


def scan_split_drawers(
    rows: Iterable[tuple],
    redact,
    rules_since,
    raw,
    older,
    deadline: float | None = None,
    skew: bool = False,
    workers: Workers | None = None,
    ids: list | None = None,
):
    """Join each split drawer and scan it. Returns (drawers joined, chunk boundaries joined, not joined).

    ``rows`` are (parent, chunk_index, wing, filed_at, document[, table]) for every chunk row of both tables, in ONE
    stream ordered by parent then index: a drawer's chunks can sit in both tables (2 drawers did, 12-19), so
    the tables are not scanned apart. ``chunk_index`` is None when it was not a plain number; ``document``
    is ``TOO_BIG`` when the query found the drawer over ``SPLIT_MAX_CHARS`` and did not send its text. A
    drawer is joined in runs of consecutive indices; the boundaries no run covers are counted in ``not
    joined`` by reason (``bad_index``: a missing or repeated index, so the order is unknown; ``gap``: an
    index missing between two others; ``too_big``: the drawer is over ``SPLIT_MAX_CHARS``; ``ambiguous``: the
    redactions could not be placed in the text for certain; ``out_of_time``: reached after ``deadline``, a
    ``time.monotonic()`` value). Past the deadline the stream is closed, and ``not joined[SPLIT_UNREAD]`` is
    1. Hits go to ``raw`` or ``older`` as ``(wing, "straddle.<kind>")``; every run of a drawer is dated by
    the drawer's latest chunk, from all its chunks, against ``rules_since``; with ``skew`` every run is older.
    With ``workers`` the runs are judged there. With ``ids`` (a list) each drawer with a straddle or an ambiguous
    run is appended to it, by its parent id and the tables its chunks are in."""
    unjoined: collections.Counter = collections.Counter()
    drawers = joined = 0

    def late() -> bool:
        return deadline is not None and time.monotonic() > deadline

    def flush(chunks, size, ref=None):
        """The drawer's job, at most one: ((its bucket, its runs' (wing, boundaries)), (its runs' documents, deadline))."""
        if not chunks:
            return
        if len(chunks) < 2:
            # A split drawer is two chunks or more: one seen alone has its others missing, so it is not
            # judged and is said, never left out of every count (xreview r3).
            unjoined["lone"] += 1
            return
        if late():
            unjoined["out_of_time"] += len(chunks) - 1
            return
        idx = [i for i, *_ in chunks]
        if any(i is None for i in idx) or len(set(idx)) != len(idx):
            unjoined["bad_index"] += len(chunks) - 1
            return
        if size > SPLIT_MAX_CHARS:
            unjoined["too_big"] += len(chunks) - 1
            return
        stamps = [filed(s) for _i, _w, s, _d in chunks]
        # The latest chunk dates the drawer, every run of it; a chunk with no readable filed_at dates it as new.
        when = None if any(s is None for s in stamps) else max(stamps)
        bucket = older if skew or (rules_since and when and when < rules_since) else raw
        chunks = sorted(chunks, key=lambda c: c[0])
        runs, run = [], [chunks[0]]
        for c in chunks[1:]:
            if c[0] == run[-1][0] + 1:
                run.append(c)
            else:
                unjoined["gap"] += 1
                runs.append(run)
                run = [c]
        runs.append(run)
        # No declared total is checked: the split writer records none, and a ``chunk_total`` on a split chunk is
        # the miner's count of drawers per source file, copied from the drawer before it was split (12-19: the
        # one split drawer that carries one holds both its chunks of an exchange in a 2,382-exchange transcript).
        # A trailing chunk that was never filed is not visible here.
        runs = [r for r in runs if len(r) > 1]
        if runs:
            keep = [(r[-1][1], len(r) - 1) for r in runs]
            yield (bucket, keep, ref), ([[d or "" for *_x, d in r] for r in runs], deadline)

    def jobs():
        current, chunks, size, tables = None, [], 0, set()
        for parent, idx, wing, stamp, doc, *table in rows:
            if parent is None:
                continue
            if late():
                # Checked on every row, so a drawer still arriving is not read on past the deadline either. The
                # rows read so far (this one too, when it is the same drawer's) count as out_of_time (flush), the
                # stream is closed rather than read to its end, and the rest is said unread, not counted.
                if parent == current:
                    chunks.append((idx, wing, stamp, None))
                yield from flush(chunks, size)
                unjoined[SPLIT_UNREAD] = 1
                _close(rows)
                return
            if parent != current:
                yield from flush(chunks, size, (current, tables))
                current, chunks, size, tables = parent, [], 0, set()
            tables.update(t for t in table[:1] if t)
            if doc is TOO_BIG:
                size = SPLIT_MAX_CHARS + 1
            elif size <= SPLIT_MAX_CHARS:
                size += len(doc or "")
            # Past the cap the text is not kept: the rows are still counted, so too_big reports their boundaries.
            chunks.append((idx, wing, stamp, doc if size <= SPLIT_MAX_CHARS else None))
        yield from flush(chunks, size, (current, tables))

    # Here the job itself reads the clock, before each run and inside it; workers.map must also stop waiting.
    for (bucket, runs, ref), answer in judged("runs", jobs(), deadline if workers else None, judges(redact), workers):
        scanned = False
        noted: dict = {}  # (reason, wing) -> kinds, for the ids
        for (wing, cuts), found in zip(runs, [LATE] * len(runs) if answer == LATE else answer):
            if found == LATE:
                unjoined["out_of_time"] += cuts
                continue
            kinds, uncertain = found if found is not None else ({}, True)
            # A certain straddle counts even in a run that is otherwise uncertain: a leak is never hidden
            # behind "ambiguous".
            for kind, k in kinds.items():
                bucket[(wing, f"{STRADDLE}.{kind}")] += k
                noted.setdefault((STRADDLE, wing), set()).add(kind)
            if uncertain:
                unjoined["ambiguous"] += cuts
                noted.setdefault(("ambiguous", wing), set())
                continue
            scanned = True
            joined += cuts
        drawers += scanned
        if ids is not None and ref:
            parent, tables = ref
            for (reason, wing), kinds in noted.items():
                ids.append((reason, "+".join(sorted(tables)), parent, wing, ",".join(sorted(kinds)) or "-"))
    return drawers, joined, unjoined


def _by_wing(counts: dict[tuple[str, str], int]) -> str:
    wings: dict[str, dict[str, int]] = collections.defaultdict(collections.Counter)
    for (wing, kind), k in counts.items():
        wings[wing][kind] += k
    parts = []
    for wing in sorted(wings, key=lambda w: (-sum(wings[w].values()), w)):
        kinds = ",".join(
            f"{label(kind)}×{k}" for kind, k in sorted(wings[wing].items())
        )
        parts.append(f"{label(wing)} ({kinds})")
    return "; ".join(parts[:6]) + (
        f"; +{len(parts) - 6} wings" if len(parts) > 6 else ""
    )


SKEW_WARN = "palace-daemon runs an older redactor than the disk (its writes were not judged by these rules)"
SKEW_STEP = "palace lane: restart palace-daemon at a boundary, then refile the window"
# A skew this old fails the line (Oracle r3 low on #458). Under skew every hit reads "older", so a real skipped
# redaction could stay a warn for days with nothing paging. 6 h: a restart at the next boundary and a refile are
# hours of lane work, and the check runs daily, so the second daily run that still sees the same skew fails.
SKEW_FAIL_AFTER = dt.timedelta(hours=6)
SKEW_STATE_FILE = "palace-secret-drawers.skew"


def _skew_for(age: dt.timedelta | None) -> str:
    if age is None:
        return "(age unknown)"
    minutes = int(age.total_seconds() // 60)
    return f"(for {minutes // 60} h {minutes % 60} min)"


def skew_age(state: Path, loaded: str | None, disk: str | None, now: dt.datetime) -> dt.timedelta | None:
    """How long this skew (the pair of shas) has lasted, from a small state file in the check's own line dir:
    {loaded, disk, since}, shas and a time, never a value. None when the shas agree or are unknown (the file is
    removed: the next skew starts at zero), and None when the file cannot be written (the age is then unknown).
    A different pair, or an unreadable file, starts at zero."""
    if loaded is None or disk is None:
        return None  # one unknown read (a slow or degraded /health) is not the end of a skew: leave the clock alone
    if loaded == disk:
        with contextlib.suppress(OSError):
            state.unlink()
        return None
    since = now
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
        if data.get("loaded") == loaded and data.get("disk") == disk:
            since = min(now, dt.datetime.fromisoformat(data["since"]))
            return now - since
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    try:
        _save_json(state, {"loaded": loaded, "disk": disk, "since": since.isoformat()})
    except OSError:
        return None
    return now - since


def assess(
    new,
    raw,
    older,
    unhashed: int,
    n: int,
    since: dt.datetime,
    split: tuple | None = None,
    skew: bool = False,
    skew_age: dt.timedelta | None = None,
    cut: WindowProgress | None = None,
    unreadable: bool = False,
    not_updated: bool = False,
) -> str:
    """``split`` is what ``scan_split_drawers`` returned: (drawers joined, boundaries joined, not joined).
    ``skew``: palace-daemon runs another redactor than the disk's (rules_since_for), said first, with its age
    (``skew_age``: since the check first saw this pair of shas; None when that cannot be known). Under skew every
    scanner puts its hits in ``older``, so ``raw`` is empty and the line could never fail: a skew older than
    SKEW_FAIL_AFTER fails instead, hits or not. ``cut``: how far the window got; when the run stopped at its
    deadline the line says so first and is a warn at least, never ok. ``unreadable``: there was a file of windows that
    cut runs left, and it could not be read, so what they hold is not judged: a warn at least.
    ``not_updated``: a run that was not cut could not take what it judged out of that file: a warn at least."""
    late = cut is not None and cut.late
    carried = cut.carried if cut else 0
    deadline = ""
    totals = cut.totals if cut else None

    def counted_of(k: int, total: int) -> str:
        return f"{k} of {'?' if totals is None else total}" if late else str(k)

    own_total = 0 if totals is None else sum(totals.values()) - cut.carried_total
    window = f"{counted_of(n - carried, own_total)} drawers filed since {since:%a %H:%M}"
    if cut and len(cut.windows) > 1:
        oldest = cut.windows[0].start.astimezone(since.tzinfo)
        window += f" and {counted_of(carried, cut.carried_total)} left by a cut run (filed since {oldest:%a %H:%M})"
    if late:
        wings = (
            "wings finished unknown"
            if totals is None
            else f"{sum(1 for w, k in totals.items() if cut.judged[w] >= k)} of {len(totals)} wings finished"
        )
        deadline = f"run deadline ({RUN_DEADLINE_S // 60} min) reached: {wings}, the rest of the window not judged"
        if cut.kept is not None:
            deadline += ", kept for the next run" if cut.kept else " and NOT kept for the next run (its file)"
        if split is None:
            deadline += " and the split drawers not joined"
    unjoined: collections.Counter = collections.Counter()
    if split is not None:
        drawers, joined, unjoined = split
        window += f" and {drawers} split drawers joined ({joined} chunk boundaries, any age)"
    # Split drawers that could not be joined are not known clean: coverage that is incomplete is said.
    unread = unjoined.get(SPLIT_UNREAD, 0)
    counted = sum(unjoined[why] for why in UNJOINED)
    not_joined = (
        f"{counted}{'+' if unread else ''} chunk boundaries not joined, so split-drawer coverage is incomplete ("
        + ", ".join(f"{why} {unjoined[why]}" for why in UNJOINED if unjoined[why])
        + ("; the rest of the split drawers unread at the deadline" if unread else "")
        + ")"
        if counted or unread
        else ""
    )
    # A metadata walk cut short proves no secret and no skipped redaction: it is its own warning,
    # never counted as a raw run (xreview r2 of #386).
    unscanned = collections.Counter()
    for bucket in (raw, older):
        for key in [k for k in bucket if k[1] == UNSCANNED]:
            unscanned[key] += bucket[key]
    raw = {k: v for k, v in raw.items() if k[1] != UNSCANNED}
    older = {k: v for k, v in older.items() if k[1] != UNSCANNED}
    partial = (
        f"{sum(unscanned.values())} drawer(s) whose metadata was too deep or too large to scan in full: "
        f"{_by_wing(unscanned)}"
        if unscanned
        else ""
    )
    lost = "what an earlier cut run left cannot be read, so it is not judged" if unreadable else ""
    stale = "the file of what cut runs left could not be updated, so the next run judges it again" if not_updated else ""
    deadline_step = KEPT_STEP if late and cut.kept else DEADLINE_STEP
    # A straddle is not a rule added since: it is a secret a split cut in two before redaction. An older
    # one gets its own words (xreview r1): the rules did not change, the drawer was stored in pieces.
    older_split = {k: v for k, v in older.items() if k[1].startswith(f"{STRADDLE}.")}
    older = {k: v for k, v in older.items() if not k[1].startswith(f"{STRADDLE}.")}
    raw_split = sum(v for (_w, k), v in raw.items() if k.startswith(f"{STRADDLE}."))
    gloss = f" ({STRADDLE}: cut in two by a chunk split, {raw_split})" if raw_split else ""
    if raw:
        # Coverage that was incomplete is said even when the line fails, and before the per-wing details,
        # so a long wing list cannot push it past the line's length (CodeRabbit on b070e32a).
        coverage = "".join(f" [{also}]" for also in (deadline, lost, stale, not_joined, partial) if also)
        fact = f"{sum(raw.values())} raw secret-shaped run(s) in {window}{coverage}: {_by_wing(raw)}{gloss}"
        nxt = "owner palace lane: redact those drawers in place and find the writer that skipped redaction"
        if late:
            nxt = f"{deadline_step}; {nxt}"
        if older_split:
            fact += (
                f"; also {sum(older_split.values())} secret run(s) cut in two by a chunk split in drawers "
                f"filed before the rules loaded: {_by_wing(older_split)}"
            )
        if partial:
            nxt += "; look at the unscanned drawers' metadata"
        return line(NAME, "fail", fact, nxt)
    warns = [also for also in (deadline, lost, stale, not_joined, partial) if also]  # coverage first, before the per-wing lists
    skew_failed = skew and skew_age is not None and skew_age >= SKEW_FAIL_AFTER
    if skew:
        why = f"; failing: skew for over {SKEW_FAIL_AFTER.total_seconds() / 3600:g} h" if skew_failed else ""
        warns.insert(0, f"{SKEW_WARN} {_skew_for(skew_age)}{why}")
    if new:
        tally = collections.Counter()
        for kind, wings in new:
            for w in wings:
                tally[(w, kind)] += 1
        warns.append(
            f"{len(new)} secret(s) first mined into the palace (not necessarily printed today): {_by_wing(tally)}"
        )
    if older:
        warns.append(
            f"{sum(older.values())} run(s) in older drawers match a rule added since: {_by_wing(older)}"
        )
    if older_split:
        warns.append(
            f"{sum(older_split.values())} secret run(s) cut in two by a chunk split in drawers filed before "
            f"the rules loaded: {_by_wing(older_split)}"
        )
    if warns:
        steps = [SKEW_STEP] if skew else []
        if late:
            steps.append(deadline_step)
        if lost:
            steps.append("palace lane: check the days before by hand (palace_secrets.py --refile --as-check --since)")
        if stale:
            steps.append(f"palace lane: see why {CARRIED_FILE} in the line dir cannot be changed")
        if (
            new or older or older_split
        ):  # the wording the line had before unscanned drawers were reported
            steps.append(
                "owner of each wing: rotate what was printed (palace lane names the drawers)"
            )
        if older:
            steps.append("palace lane: sweep the older drawers")
        if older_split:
            steps.append("palace lane: redact the split drawers whole")
        if unscanned:
            steps.append("palace lane: look at those drawers' metadata and its writer")
        if unjoined["ambiguous"]:  # its chunks are in order and complete: nothing to find in the indices
            steps.append("palace lane: for the ambiguous boundaries, redact those drawers whole")
        if unread or counted > unjoined["ambiguous"]:
            steps.append("palace lane: look at the split drawers' chunk indices and sizes")
        return line(NAME, "fail" if skew_failed else "warn", f"{'; '.join(warns)} ({window})", "; ".join(steps))
    return line(
        NAME, "ok", f"0 new secrets, 0 raw in {window}; {unhashed} unhashed redactions"
    )


_SHA_RE = re.compile(r"[0-9a-f]{64}")


def redact_source_sha(module) -> str | None:
    """sha256 of the redact source the check imported (``module.__file__``), or None."""
    try:
        return hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
    except (OSError, TypeError, AttributeError):
        return None


_HEALTH_MAX = 65536  # bytes: /health is a few hundred; more is not a health answer
_HEALTH_DEADLINE_S = 10.0  # one deadline for the whole read: urlopen's timeout is per socket operation


def _read_bounded(stream, deadline: float) -> bytes | None:
    """At most ``_HEALTH_MAX`` bytes of ``stream`` before ``deadline`` (``time.monotonic()``); None past either
    (Oracle r2 low and CodeRabbit on #458: a large or slow-dripping answer must not hold the check)."""
    buf = bytearray()
    # read1: one recv per call. read(4096) blocks until 4096 bytes or EOF, so a server dripping 1 byte every 2 s
    # (Content-Length 30) held the check 58 s past a 10 s deadline that is only looked at between calls (Oracle r3
    # on #458, Flow d1090708); each recv is itself bounded by urlopen's timeout.
    read = getattr(stream, "read1", None) or stream.read
    while True:
        if time.monotonic() > deadline:
            return None
        chunk = read(4096)
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > _HEALTH_MAX:
            return None


def _fetch_health(base: str, deadline: float) -> bytes | None:
    """The /health body (200, or a degraded 503's), at most ``_HEALTH_MAX`` bytes, or None. Runs on a worker
    thread; the caller bounds the WHOLE exchange (daemon_redact_sha)."""
    left = max(0.05, deadline - time.monotonic())
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=left) as r:
            return _read_bounded(r, deadline)
    except urllib.error.HTTPError as err:
        if err.code != 503:
            return None
        return _read_bounded(err, deadline)


def daemon_redact_sha() -> str | None:
    """The sha256 of the mempalace.redact source palace-daemon imported, from its /health (``redact_sha``,
    keyless); None for a daemon that does not say, or does not answer. A degraded daemon answers 503 with
    the same body, and its sha is read from it (Oracle r1 on #458); a truncated, oversized or slow answer is
    unknown (``_read_bounded``).

    The WHOLE exchange is bounded by one deadline (Oracle r1 on #466, M1): connect, status line, headers, the
    chunked framing and the body each block on their own recv, and a server dripping in any of them held the
    check past the deadline (every recv under the socket timeout, their total under nothing). The exchange runs
    on a daemon thread that is joined with the time left; a thread still running at the deadline is abandoned
    (against a drip it lives as long as the drip does: harmless, one call per run and process exit ends it), and nothing it later returns
    is read: the result is taken only from a thread that has ended, and the thread writes no line."""
    base = os.environ.get("PALACE_DAEMON_URL", "http://127.0.0.1:8085").rstrip("/")
    deadline = time.monotonic() + _HEALTH_DEADLINE_S
    out: dict = {}

    def work():
        try:
            out["text"] = _fetch_health(base, deadline)
        except (OSError, ValueError, http.client.HTTPException):  # the wire: the answer is unknown
            out["text"] = None
        except BaseException as exc:  # noqa: BLE001 -- a real bug: handed to the caller, raised there
            out["error"] = exc

    worker = threading.Thread(target=work, name="secret-drawers-health", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        return None
    if "error" in out:
        raise out["error"]
    text = out.get("text")
    if text is None:
        return None
    try:
        value = json.loads(text.decode("utf-8", "replace")).get("redact_sha")
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and _SHA_RE.fullmatch(value) else None


# Under skew every timed hit is older, a drawer filed while the check scans included (CodeRabbit on #458).
_SKEW_SINCE = dt.datetime.max.replace(tzinfo=dt.timezone.utc)


def rules_since_for(start, loaded: str | None, disk: str | None) -> tuple:
    """(rules_since, skew). The check judges with the redactor on disk (``disk``); the daemon's writes were
    redacted with the one it imported (``loaded``). The same rules: since the daemon started, as before.
    Other rules: the daemon has not loaded the disk's, so nothing it filed was judged by them: every hit is
    older (``_SKEW_SINCE``) and the line says so (row fee2d43c, 2026-12-26: 11573 runs read raw for that reason),
    an unknown start included. Either sha unknown: the daemon's start, as before."""
    if loaded is not None and disk is not None and loaded != disk:
        return _SKEW_SINCE, True
    return start, False


def daemon_start() -> dt.datetime | None:
    """When palace-daemon (whose writes are redacted with the rules it loaded) last started."""
    try:
        out = subprocess.run(
            [
                "systemctl",
                "show",
                "palace-daemon",
                "-p",
                "ActiveEnterTimestamp",
                "--timestamp=unix",
                "--value",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        ).stdout.strip()
        return (
            dt.datetime.fromtimestamp(int(out.lstrip("@")), dt.timezone.utc)
            if out.startswith("@")
            else None
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def body() -> None:
    run_deadline, split_deadline = _deadlines(PROCESS_STARTED, time.monotonic())
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(hours=WINDOW_HOURS)
    try:
        import psycopg
        from mempalace.redact import redact, redact_metadatas
    except ImportError as exc:
        _emit(
            NAME,
            line(
                NAME,
                "fail",
                f"cannot import {exc.name} (run with the palace-daemon venv)",
                "owner palace lane",
            ),
        )
        return
    # Only the DSN, read quietly from the daemon's env file: the unit never loads that file
    # (systemd logs a line it cannot parse in full, secrets included).
    dsn_file = Path(
        os.environ.get("PALACE_CHECKS_DSN_FILE") or "~/.config/palace-daemon/env"
    ).expanduser()
    dsn = read_var(dsn_file, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        _emit(
            NAME,
            line(
                NAME,
                "fail",
                "no MEMPALACE_POSTGRES_DSN in the DSN file",
                "owner palace lane: set PALACE_CHECKS_DSN_FILE",
            ),
        )
        return
    from mempalace import redact as _redact_mod

    names = credential_key(_redact_mod)
    with contextlib.suppress(Exception):  # an error comes again in a worker, which says why
        redact_metadatas(None)  # loads the rules, so the workers start with them
    others = _other_threads()  # counted after that load, the last thing before the fork
    if others and WORKERS > 1:
        print(f"{NAME}: {others} other thread(s) running, so no workers: judged in one process", file=sys.stderr)
    if others or WORKERS < 2:
        _check(now, since, run_deadline, split_deadline, psycopg, dsn, _redact_mod, None)
        return
    with Workers(WORKERS, judges(redact, redact_metadatas, names)) as workers:
        _check(now, since, run_deadline, split_deadline, psycopg, dsn, _redact_mod, workers)


def _emit(name: str, text: str, entries: Iterable[tuple] = (), note: str = "nothing judged: nothing listed") -> None:
    """Replace the ids file with ``entries`` (none: a run that judged nothing leaves no ids from the run before),
    then emit the line, which says when the ids file could not be saved."""
    emit(name, text + save_ids(entries, note))


def _check(now, since, run_deadline: float, split_deadline: float, psycopg, dsn: str, _redact_mod, workers) -> None:
    """The run itself, once its imports, its DSN and its ``workers`` (None: judge here) are there."""
    ids: list = []  # the drawers counted, for the ids file (Flow da60fb92)
    redact, redact_metadatas = _redact_mod.redact, _redact_mod.redact_metadatas
    loaded_sha, disk_sha = daemon_redact_sha(), redact_source_sha(_redact_mod)
    rules_since, skew = rules_since_for(daemon_start(), loaded_sha, disk_sha)
    age = skew_age(checks_dir() / SKEW_STATE_FILE, loaded_sha, disk_sha, now)
    carried_file = checks_dir() / CARRIED_FILE
    took = load_carried(carried_file)
    unreadable = took is None
    took = took or []
    # The run's own window is read without an upper end; its ``end`` is only what is saved when the run is cut. A clock
    # that was set back puts a carried end after now: the later one is kept, or what was filed between is lost.
    own = Window(since, max([now, *(w.end for w in took)]))
    # A carried window ends where this run's own begins: what lies in both is judged once, in its own. One that begins
    # there or later (the clock again) lies in the own window whole.
    windows = [w._replace(end=min(w.end, since)) for w in took if w.start < since] + [own]
    try:
        with psycopg.connect(dsn, connect_timeout=20) as conn:
            conn.read_only = True  # a check only reads
            conn.execute(
                "set statement_timeout = '150s'"
            )  # each statement; the split-drawer pass streams one sorted query (see scan_split_drawers)
            hashed = []
            for table in TABLES:
                cur = conn.execute(
                    f"select distinct m[1], m[2], wing, metadata->>'filed_at' from (select wing, metadata, "
                    f"regexp_matches(document, %s, 'g') m from {table} where document like '%%[redacted %%') x",
                    (HASHED_SQL,),
                )
                hashed += cur.fetchall()

            def asked_from(window: Window) -> str:
                return (window.start - STAMP_SLACK).strftime("%Y-%m-%dT%H:%M")

            def in_window(window: Window, stamp) -> bool:
                when = filed(stamp)
                if window is own:
                    return (when or now) >= since
                if when is None:  # its stamp sorts below what the own window asks for: only a carried one gets it
                    return str(stamp) < asked_from(own)
                return window.start <= when < window.end

            def bounds(window: Window, at) -> tuple[str, dict]:
                """The condition and its parameters for what is left of ``window`` in one table."""
                named = {"low": asked_from(window)}
                sql = "metadata->>'filed_at' >= %(low)s"
                if window is not own:
                    # "~" sorts after any fraction. At least up to where the own window's read begins, so a drawer with
                    # no readable time sorts into one of the two (in_window cuts the others by their time).
                    named["high"] = max((window.end + STAMP_SLACK).strftime("%Y-%m-%dT%H:%M:%S~"), asked_from(own))
                    sql += " and metadata->>'filed_at' < %(high)s"
                if at:
                    named.update(zip(("wing", "filed", "id"), at[1:]))
                    sql += " and (wing, metadata->>'filed_at', id) > (%(wing)s, %(filed)s, %(id)s)"
                return sql, named

            progress = WindowProgress(windows)

            def expired() -> bool:
                # Checked on every row a cursor hands out, BEFORE the window cut: the SQL fetches 14 h wider,
                # and rows the cut rejects would otherwise never meet the clock (CodeRabbit on #486). Expiry
                # ends the stream (the with-block closes the cursor) and is seen through progress.late.
                if time.monotonic() > run_deadline:
                    progress.late = True
                return progress.late

            def window_wings(window: Window):
                # The window's drawers by wing, without their text, so a run cut at the deadline can say
                # how far it got. The same rows the window scan reads, cut by the same rule.
                for table, at in window.rest():
                    with conn.cursor(name=f"secret_drawers_count_{table}") as cur:
                        cur.itersize = 5000
                        where, named = bounds(window, at)
                        cur.execute(f"select wing, metadata->>'filed_at' from {table} where {where}", named)
                        for row in cur:
                            if expired():
                                return
                            if in_window(window, row[1]):
                                yield row[0], row[1]

            totals: collections.Counter = collections.Counter()
            for w in windows:
                counted = count_window(window_wings(w), run_deadline)
                if counted is None or progress.late:
                    break
                totals += counted
                if w is not own:
                    progress.carried_total += sum(counted.values())
            else:
                progress.totals = totals

            def window():
                # Streamed (a server-side cursor), and a metadata value over _META_TEXT_MAX is sent
                # as NULL with a flag rather than fetched: memory holds a page, not the window. Ordered, so a run
                # that is cut can say up to which drawer every one is judged (Window.at).
                for w in windows:
                    for table, at in w.rest():
                        with conn.cursor(name=f"secret_drawers_{table}") as cur:
                            cur.itersize = 500
                            where, named = bounds(w, at)
                            cur.execute(
                                f"select wing, metadata->>'filed_at', document, "
                                f"case when octet_length(metadata::text) > %(max)s then null else metadata end, "
                                f"octet_length(metadata::text) > %(max)s, id "
                                f"from {table} where {where} order by wing, metadata->>'filed_at', id",
                                {"max": _META_TEXT_MAX, **named},
                            )
                            for wing, when, doc, meta, too_big, key in cur:
                                if expired():
                                    return
                                if in_window(w, when):
                                    progress.handed(w, (table, wing, when, key))
                                    yield wing, when, doc, TOO_BIG if too_big else meta, (table, key)

            if progress.totals is None:
                # The count itself ran into the deadline: the scan is not started (CodeRabbit on #486).
                progress.late = True
                raw, older, unhashed, n = collections.Counter(), collections.Counter(), 0, 0
            else:
                raw, older, unhashed, n = scan_window(
                    window(),
                    redact,
                    rules_since,
                    skew=skew,
                    redact_metadatas=redact_metadatas,
                    names=credential_key(_redact_mod),
                    deadline=run_deadline,
                    progress=progress,
                    workers=workers,
                    ids=ids,
                )

            def split_rows():
                # ONE stream over both tables, ordered by parent then index: a drawer's chunks can sit in
                # both. Streamed (a server-side cursor), so memory holds a page and one drawer.
                with conn.cursor(name="secret_drawers_split") as cur:
                    cur.itersize = 500
                    # A drawer over the cap is flagged by the database and its text not sent, so the client
                    # never holds it (length() counts characters, as the cap does).
                    cur.execute(
                        "select p, i, wing, f, case when big then null else document end, big, t from ("
                        "select metadata->>'parent_drawer_id' p, "
                        "case when metadata->>'chunk_index' ~ '^[0-9]{1,9}$' "
                        "then (metadata->>'chunk_index')::int end i, wing, metadata->>'filed_at' f, document, "
                        "sum(length(coalesce(document, ''))) over (partition by metadata->>'parent_drawer_id') "
                        "> %s big, t from ("
                        + " union all ".join(
                            f"select metadata, wing, document, '{table}' t from {table} "
                            f"where metadata ? 'parent_drawer_id'"
                            for table in TABLES
                        )
                        + ") x) y order by 1, 2",
                        (SPLIT_MAX_CHARS,),
                    )
                    for parent, idx, wing, stamp, doc, big, *table in cur:
                        yield parent, idx, wing, stamp, TOO_BIG if big else doc, *table[:1]

            if progress.late:
                # Past the run deadline already: the split query (a sort over every chunk) is not even sent,
                # and the line says so (assess).
                split = None
            else:
                split = scan_split_drawers(
                    split_rows(), redact, rules_since, raw, older, deadline=split_deadline, skew=skew, workers=workers,
                    ids=ids,
                )
    except Exception as exc:  # noqa: BLE001 -- a check reports, it never raises
        _emit(
            NAME,
            line(
                NAME,
                "fail",
                f"{exc}, so not every drawer was judged (read {now.astimezone():%H:%M})"
                if isinstance(exc, WorkerFailed)
                else f"query failed: {exc_reason(exc)} (read {now.astimezone():%H:%M})",
                "owner palace lane",
            ),
            note=f"{'workers' if isinstance(exc, WorkerFailed) else 'query'} failed: nothing listed",
        )
        return
    saved = save_carried(carried_file, took, progress.left())
    progress.kept = saved if progress.late else None
    _emit(
        NAME,
        assess(
            new_secrets(
                hashed, since, ignored(os.environ.get("SECRET_CHECK_IGNORE", ""))
            ),
            raw,
            older,
            unhashed,
            n,
            since.astimezone(),
            split,
            skew,
            age,
            cut=progress,
            unreadable=unreadable,
            not_updated=not (saved or progress.late or unreadable),
        ),
        ids,
        f"read {now.astimezone():%H:%M}",
    )


def main() -> int:
    return run(NAME, body)


if __name__ == "__main__":
    sys.exit(main())
