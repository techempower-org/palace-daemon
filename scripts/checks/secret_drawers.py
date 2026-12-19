#!/usr/bin/env python3
"""CHECK secret-drawers: did a new secret reach the palace in the last day?

Every write is redacted (mempalace.redact), so a credential printed into a session arrives as
``[redacted <kind> sha256:<8 hex>]``. Transcripts are mined again as they grow, so one secret
recurs in many drawers; what matters is a hash the palace has never held before.

- **fail**: text the current rules would still redact, in a drawer filed after the rules last
  loaded (palace-daemon's start): a writer skipped redaction. Wings and kinds, never a value.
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

The miss behind it (2026-11-14): a LiteLLM key fragment printed into a transcript was found by
a person reading the transcript, not by anything watching the palace.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, exc_reason, label, line, read_var, run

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
    except ValueError:
        return None
    return when if when.tzinfo else when.astimezone()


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
# text) is covered, and so is one a writer adds later. Two fields are exempt, and only while their
# value has the shape that makes them noise: a content_hash that is 64 hex characters, and a
# source_file that is an absolute path with no blank (a week of drawers, 2026-12-13: 11,371 paths and
# 90 hashes match the shape rules by construction). A path that carries a credential is a blind spot
# this check accepts; any other value in those fields is scanned like the rest.
_EXEMPT_META = {
    "content_hash": re.compile(r"[0-9a-f]{64}"),
    "source_file": re.compile(r"/\S*"),
}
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
TOO_BIG = (
    object()
)  # a metadata value the query did not fetch because it is over _META_TEXT_MAX


class _Pairs(list):
    """A JSON object decoded as its (key, value) pairs, every one kept: json.loads keeps only the
    last of two equal keys, which would drop a value the walk must scan (xreview r3/r4 of #386)."""


def _pairs(pairs):
    return _Pairs(pairs)


def _meta_leaves(meta) -> tuple[list[tuple[str, str]], bool]:
    """([(label, text)], complete) for the strings in a drawer's metadata: values and keys, at any
    depth. ``label`` is the top-level field when it is in ``_NAMED_META``, else "other_metadata" (a
    key is always "other_metadata"). Metadata given as text is decoded keeping every pair of a repeated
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
            return [("other_metadata", meta)], True  # not JSON: the text is the value
        except ValueError:
            # valid JSON the decoder refuses (an integer past Python's digit limit, xreview r5):
            # still escaped, so not scanned as text either
            return [], False
    out: list[tuple[str, str]] = []
    budget = _META_NODES
    chars = _META_TEXT_TOTAL

    def take(field: str, text: str) -> bool:
        """Keep one string to scan; False when it is over a character budget."""
        nonlocal chars
        chars -= len(text)
        if len(text) > _META_TEXT_MAX or chars < 0:
            return False
        out.append((field, text))
        return True

    def visit(value, top: str | None, depth: int, stack: list) -> bool:
        """Take one node; False when the walk must stop (out of a budget or too deep)."""
        nonlocal budget
        budget -= 1
        if budget < 0:
            return False
        if isinstance(value, str):
            return take(top if top in _NAMED_META else "other_metadata", value)
        elif isinstance(value, (dict, list, tuple)):
            if depth >= _META_DEPTH:
                return False
            is_map = isinstance(value, (dict, _Pairs))
            it = iter(value.items()) if isinstance(value, dict) else iter(value)
            stack.append((it, is_map, top, depth + 1))
        return True

    stack: list = []
    if not visit(meta, None, 0, stack):
        return out, False
    while stack:
        it, is_map, top, depth = stack[-1]
        nxt = next(it, _END)
        if nxt is _END:
            stack.pop()
            continue
        if not is_map:
            if not visit(nxt, top, depth, stack):
                return out, False
            continue
        key, child = nxt
        if isinstance(key, str):
            budget -= 1
            if budget < 0 or not take("other_metadata", key):
                return out, False
        field = key if depth == 1 else top
        if depth == 1:
            rule = _EXEMPT_META.get(key)
            if (
                rule
                and isinstance(child, str)
                and len(child) <= 4096
                and rule.fullmatch(child)
            ):
                continue
        if not visit(child, field, depth, stack):
            return out, False
    return out, True


_END = object()


def scan_window(rows: Iterable[tuple], redact, rules_since: dt.datetime | None):
    """(raw hits since the rules loaded, raw hits in older drawers, unhashed redactions, rows)
    from (wing, filed_at, document[, metadata]); the hits by (wing, kind), a metadata hit as
    ``<field>.<kind>`` (field from ``_NAMED_META`` or "other_metadata"), and a metadata walk cut short
    as ``other_metadata.unscanned``. With ``rules_since`` unknown every raw hit counts as current."""
    raw: dict[tuple[str, str], int] = collections.Counter()
    older: dict[tuple[str, str], int] = collections.Counter()
    unhashed = 0
    n = 0
    for row in rows:
        wing, stamp, doc = row[:3]
        n += 1
        when = filed(stamp)
        bucket = older if rules_since and when and when < rules_since else raw
        doc = doc or ""
        unhashed += sum(
            1 for m in PLACEHOLDER.finditer(doc) if "sha256:" not in m.group(0)
        )
        texts = [("", doc)]
        if len(row) > 3 and row[3] is not None:
            leaves, complete = _meta_leaves(row[3])
            texts += leaves
            if not complete:
                bucket[(wing, UNSCANNED)] += 1
        for field, text in texts:
            cleaned = redact(text)
            if cleaned == text:
                continue
            # a change that adds no placeholder is still a change: "unknown", never a miss
            added = collections.Counter(
                PLACEHOLDER.findall(cleaned)
            ) - collections.Counter(PLACEHOLDER.findall(text))
            for kind, k in (added or {"unknown": 1}).items():
                bucket[(wing, f"{field}.{kind}" if field else kind)] += k
    return raw, older, unhashed, n


# A drawer above chunk_size is stored as chunks, and each stored row was redacted on its own: a secret
# across a cut reached the redactor as two fragments, each possibly too short for its rule, and was
# stored (techempower-org/mempalace#667). A per-row scan cannot see it; the joined boundary can.
STRADDLE_CHARS = 80
STRADDLE = "straddle"


def _gained(redact, text: str) -> collections.Counter:
    """The placeholder kinds redacting ``text`` adds (a placeholder already in it is not new)."""
    return collections.Counter(PLACEHOLDER.findall(redact(text))) - collections.Counter(PLACEHOLDER.findall(text))


def scan_straddles(rows: Iterable[tuple], redact, rules_since, raw, older) -> int:
    """Join each chunk boundary of a split drawer and scan it; returns the boundaries joined.

    ``rows`` are (parent, chunk_index, wing, filed_at, head, tail) ordered by parent then index,
    ``head``/``tail`` the first/last ``STRADDLE_CHARS`` of the chunk. A boundary counts when the
    joined text (the previous chunk's tail, then this chunk's head) gains placeholders beyond what
    the two pieces gain on their own: a hit inside one piece is that row's own, not a straddle, and
    a split secret beside such a hit still counts. Hits are added to ``raw``
    or ``older`` (by the later chunk's filed_at against ``rules_since``, as in ``scan_window``) as
    ``(wing, "straddle.<kind>")``. The drawers may be of any age: a straddle is never seen by the
    window's per-row scan, whenever it was written."""
    prev = None
    joined_n = 0
    for parent, idx, wing, stamp, head, tail in rows:
        head, tail = head or "", tail or ""
        if prev is not None and parent is not None and prev[0] == parent and idx == prev[1] + 1:
            joined_n += 1
            left, right = prev[2], head
            joined = left + right
            # Only what the join adds beyond the two pieces: a whole secret in either piece is that row's own,
            # and a second secret split across the same boundary still counts.
            extra = _gained(redact, joined) - _gained(redact, left) - _gained(redact, right)
            if not extra and redact(left) == left and redact(right) == right and redact(joined) != joined:
                extra = collections.Counter({"unknown": 1})  # redacted, with no placeholder kind to name
            if extra:
                when = filed(stamp)
                bucket = older if rules_since and when and when < rules_since else raw
                for kind, k in extra.items():
                    bucket[(wing, f"{STRADDLE}.{kind}")] += k
        prev = (parent, idx, tail)
    return joined_n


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


def assess(
    new, raw, older, unhashed: int, n: int, since: dt.datetime, boundaries: int | None = None
) -> str:
    window = f"{n} drawers filed since {since:%a %H:%M}"
    if boundaries is not None:
        window += f" and {boundaries} chunk boundaries joined (any age)"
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
    # A straddle is not a rule added since: it is a secret a split cut in two before redaction.
    straddles = sum(
        v for bucket in (raw, older) for (_w, k), v in bucket.items() if k.startswith(f"{STRADDLE}.")
    )
    gloss = f" ({STRADDLE}: cut in two by a chunk split, {straddles})" if straddles else ""
    if raw:
        fact = (
            f"{sum(raw.values())} raw secret-shaped run(s) in {window}: {_by_wing(raw)}{gloss}"
        )
        nxt = "owner palace lane: redact those drawers in place and find the writer that skipped redaction"
        if (
            partial
        ):  # coverage that was incomplete is said even when the line already fails
            fact += f"; also {partial}"
            nxt += "; look at the unscanned drawers' metadata"
        return line(NAME, "fail", fact, nxt)
    warns = []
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
            + gloss
        )
    if partial:
        warns.append(partial)
    if warns:
        steps = []
        if (
            new or older
        ):  # the wording the line had before unscanned drawers were reported
            steps.append(
                "owner of each wing: rotate what was printed (palace lane names the drawers)"
            )
        if older:
            steps.append("palace lane: sweep the older drawers")
        if unscanned:
            steps.append("palace lane: look at those drawers' metadata and its writer")
        return line(NAME, "warn", f"{'; '.join(warns)} ({window})", "; ".join(steps))
    return line(
        NAME, "ok", f"0 new secrets, 0 raw in {window}; {unhashed} unhashed redactions"
    )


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
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(hours=WINDOW_HOURS)
    try:
        import psycopg
        from mempalace.redact import redact
    except ImportError as exc:
        emit(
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
        emit(
            NAME,
            line(
                NAME,
                "fail",
                "no MEMPALACE_POSTGRES_DSN in the DSN file",
                "owner palace lane: set PALACE_CHECKS_DSN_FILE",
            ),
        )
        return
    rules_since = daemon_start()
    # filed_at is ISO text, "…Z" or naive local: fetch 14 h wide, then parse and cut exactly.
    stamp = (since - dt.timedelta(hours=14)).strftime("%Y-%m-%dT%H:%M")
    try:
        with psycopg.connect(dsn, connect_timeout=20) as conn:
            conn.read_only = True  # a check only reads
            conn.execute(
                "set statement_timeout = '150s'"
            )  # 6 statements fit the unit's 15 min (the straddle pass: 44 s on 40K boundaries, 12-18)
            hashed = []
            for table in TABLES:
                cur = conn.execute(
                    f"select distinct m[1], m[2], wing, metadata->>'filed_at' from (select wing, metadata, "
                    f"regexp_matches(document, %s, 'g') m from {table} where document like '%%[redacted %%') x",
                    (HASHED_SQL,),
                )
                hashed += cur.fetchall()

            def window():
                # Streamed (a server-side cursor), and a metadata value over _META_TEXT_MAX is sent
                # as NULL with a flag rather than fetched: memory holds a page, not the window.
                for table in TABLES:
                    with conn.cursor(name=f"secret_drawers_{table}") as cur:
                        cur.itersize = 500
                        cur.execute(
                            f"select wing, metadata->>'filed_at', document, "
                            f"case when octet_length(metadata::text) > %s then null else metadata end, "
                            f"octet_length(metadata::text) > %s "
                            f"from {table} where metadata->>'filed_at' >= %s",
                            (_META_TEXT_MAX, _META_TEXT_MAX, stamp),
                        )
                        for wing, when, doc, meta, too_big in cur:
                            if (filed(when) or now) >= since:
                                yield wing, when, doc, TOO_BIG if too_big else meta

            raw, older, unhashed, n = scan_window(window(), redact, rules_since)

            def boundaries():
                # Only each chunk's two ends are fetched: the join needs no more, and memory holds a page.
                for table in TABLES:
                    with conn.cursor(name=f"secret_drawers_straddle_{table}") as cur:
                        cur.itersize = 2000
                        cur.execute(
                            f"select metadata->>'parent_drawer_id', "
                            f"case when metadata->>'chunk_index' ~ '^[0-9]{{1,9}}$' "
                            f"then (metadata->>'chunk_index')::int end, wing, metadata->>'filed_at', "
                            f"left(document, %s), right(document, %s) "
                            f"from {table} where metadata ? 'parent_drawer_id' order by 1, 2",
                            (STRADDLE_CHARS, STRADDLE_CHARS),
                        )
                        yield from cur

            joined_n = scan_straddles(boundaries(), redact, rules_since, raw, older)
    except Exception as exc:  # noqa: BLE001 -- a check reports, it never raises
        emit(
            NAME,
            line(
                NAME,
                "fail",
                f"query failed: {exc_reason(exc)} (read {now.astimezone():%H:%M})",
                "owner palace lane",
            ),
        )
        return
    emit(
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
            joined_n,
        ),
    )


def main() -> int:
    return run(NAME, body)


if __name__ == "__main__":
    sys.exit(main())
