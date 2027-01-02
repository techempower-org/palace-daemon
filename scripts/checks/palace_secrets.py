#!/usr/bin/env python3
"""CHECK palace-secrets: does the palace hold a secret the miner's strong rules would take, and does the miner
still redact one on the way in?

Every write is redacted (mempalace.redact). This check measures both ends of that promise, daily:

1. **Miner positive control.** Fake credentials are built at run time (an AWS access key id, a GitHub token, an
   "sk-" key; never a literal in this file), written into a throwaway transcript, and mined through the daemon's
   own ``POST /mine`` into wing ``palace_probe``, the path every hook save takes. The check waits until the mine has
   filed every chunk (the drawers' ``chunk_total``), then judges THIS run's drawers only: none may hold a fake value,
   and each must have been replaced by exactly its own placeholder. Then the probe drawers and file are deleted, in a
   ``finally``, together with any a past run left; leftovers are reported. "miner redaction: ok | FAIL | not measured
   (<why>)": mining paused, or the probe not filed within ``PROBE_WAIT_S``, is not a pass.
2. **Scan.** Today's shard of the drawers (``md5(id)`` first byte mod ``PALACE_SECRETS_SHARDS`` = the UTC day mod
   SHARDS; shared, private and closets: document, metadata values AND keys), read by id up to ``SCAN_BUDGET_S``, and every
   graph Entity name are run through the STRONG passes only: the built-in provider shapes (aws, github, openai, litellm, digitalocean,
   jwt, pem, …), configured patterns, and vault needles. The broad shapes (token, hex, quoted, assignment) are not
   judged here: they redact identifiers too often to act on unseen (CHECK palace-secret-drawers counts them).
3. **Redact** (``PALACE_SECRETS_REDACT=1``): per table, one transaction locks the hit rows (``FOR UPDATE``), checks
   each is still the version the scan judged (md5 of document, metadata, embedding), writes those exact rows to a
   0600 backup, and updates them (re-embedded). Entity names are renamed, never deleted, after a 0600 backup of their
   properties, each by compare-and-set. Backups hold the secret and are pruned after ``BACKUP_DAYS`` days on every
   run. Without the switch the check only reports.

- **fail**: miner redaction FAIL, a hit that could not be redacted, the list of rows an earlier run left raw
  (``run/not-redacted.json``) not read or not saved, the scan could not run, or (ExecStopPost
  ``--stopped``) the service ended with no line from this run.
- **warn**: hits found (a secret reached the palace: its owner rotates it; wings and kinds are named, never a
  value), the positive control not measured, probe leftovers, or the shard not read to its end (budget).
- **ok**: 0 hits, today's shard read to its end, miner redaction ok, nothing left behind.

Why (2026-11-16, realmwatch findings #489): nothing measured whether the miner still redacts, and the palace
held 24 drawers of private-key text no rule caught.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import fcntl
import itertools
import json
import os
import re
import secrets as _secrets
import string
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checklib import emit, exc_reason, label, line, read_var, run

NAME = "palace-secrets"
PROBE_WING = "palace_probe"
PROBE_WAIT_S = int(os.environ.get("PALACE_SECRETS_PROBE_WAIT_S", "1200"))
PROBE_MIN_READS = 2  # probe_wait's stability rule needs two reads; it takes them even when the scan used up PROBE_WAIT_S
BACKUP_DAYS = 7
# The nightly write's second try, drawer by drawer: the unit's 120 min hold a 90 min scan, a 20 min probe wait and this.
# A soft limit: no drawer is started past it, and the one being written is finished.
RETRY_BUDGET_S = 300
# The scan may end with its budget spent. The rows an earlier run left raw are read after it, and then the rows
# linked to any hit: each of the two reads has at least this long, and starts no page past it.
LATE_READ_S = 60
OWED_NAME = "not-redacted.json"
PAGE = 2000


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """An integer setting: the default when missing or unreadable, clamped to [lo, hi]."""
    try:
        n = int(os.environ.get(name, default))
    except ValueError:
        n = default
    return min(max(n, lo), hi)


# Each run scans one shard of the drawers: those whose md5(id) first byte, mod SHARDS, is the UTC day number mod
# SHARDS, with no state kept between runs (Flow 49bccf86: the whole palace in one run outgrew the unit timeout and a
# killed run wrote no line from 12-11 on). Membership depends on the id alone, so a drawer present for a whole run
# of its shard is read in that run, once every SHARDS days. A traversal by id, not a snapshot: a drawer filed or
# changed during the run behind the read position waits for its shard's next turn (the 24 h CHECK
# palace-secret-drawers reads recent drawers meanwhile).
SHARDS = _env_int("PALACE_SECRETS_SHARDS", 2, 1, 64)
# A safety stop, not a schedule: a shard that outgrows it ends at a page boundary as a warn that says so (the rest
# of that shard waits for its next turn: raise SHARDS). Capped so the unit's TimeoutStartSec keeps 30 min after it.
SCAN_BUDGET_MAX_S = 5400


def scan_budget() -> int:
    return _env_int("PALACE_SECRETS_SCAN_BUDGET_S", SCAN_BUDGET_MAX_S, 600, SCAN_BUDGET_MAX_S)


SCAN_BUDGET_S = scan_budget()
# Every palace table that stores document text and an embedding. Closets (the search index layer) were left out
# until 2026-12-13: 1 of 3,246 closet rows held a vault-listed value no check read (Flow 49bccf86). Closets are
# written and queried through the same embedder as drawers (backends/postgres.py _embed, on write and on query),
# so redact_rows re-embeds them as they were written. They point at drawers by metadata.source_file (and drawer ids
# in their pointer lines): when a row's source_file is redacted, the rows of any table sharing that raw source_file
# are redacted in the same run (linked_rows), whatever their shard, within the same budget and at most LINK_ROWS_MAX
# rows (more is reported, and left to their own shards); strong redaction is deterministic per value, so the link
# stays equal: a side left raw is redacted to the same placeholder by a later scan of its own shard. Smallest tables first,
# so closets are read before the budget can run out (a priority, not a guarantee: a budget stop can still fall
# inside them).
TABLES = ("mempalace_closets", "mempalace_private_drawers", "mempalace_drawers")
LINK_ROWS_MAX = 5000
ROW_MD5 = "md5(coalesce(document, '')), md5(coalesce(metadata::text, '')), md5(coalesce(embedding::text, ''))"


# ---- the fakes (built at run time; this file holds no credential-shaped literal) ----


def make_fakes(rng=None) -> dict:
    """kind -> a fake value of that kind, random each run."""
    rng = rng or _secrets.SystemRandom()
    up = string.ascii_uppercase + string.digits
    an = string.ascii_letters + string.digits

    def pick(alphabet, n):
        return "".join(rng.choice(alphabet) for _ in range(n))

    return {
        "aws": "AK" + "IA" + pick(up, 16),
        "github": "gh" + "p_" + pick(an, 36),
        # mixed case and digits, so the litellm shape takes it whatever else is configured
        "litellm": "sk" + "-" + "Q7" + pick(an, 20) + "a1",
    }


def probe_transcript(fakes: dict, session: str) -> str:
    """A one-exchange Claude Code transcript (jsonl) that prints every fake."""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    said = "Here are the values: " + " ".join(
        f"{k}={v}" for k, v in sorted(fakes.items())
    )
    rows = [
        {
            "type": "user",
            "sessionId": session,
            "timestamp": now,
            "uuid": _secrets.token_hex(8),
            "message": {
                "role": "user",
                "content": "palace-secrets probe: print the test values",
            },
        },
        {
            "type": "assistant",
            "sessionId": session,
            "timestamp": now,
            "uuid": _secrets.token_hex(8),
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": said}],
            },
        },
    ]
    return "\n".join(json.dumps(r) for r in rows) + "\n"


def judge_probe(docs: list, fakes: dict, placeholder) -> tuple:
    """(state, detail) from THIS run's probe drawers' text (document + metadata). ok: no fake value anywhere, and
    each fake's own placeholder (its kind and the hash of its value) present. FAIL names kinds only."""
    if not docs:
        return "not measured", "no probe drawer"
    blob = "\n".join(docs)
    leaked = sorted(k for k, v in fakes.items() if v in blob)
    if leaked:
        return "FAIL", "raw " + ",".join(leaked)
    missing = sorted(k for k, v in fakes.items() if placeholder(k, v) not in blob)
    if missing:
        return "FAIL", "no placeholder for " + ",".join(missing)
    return "ok", f"{len(docs)} probe drawer(s)"


# ---- the strong passes ----


def strong_passes():
    """mempalace.redact's own passes: built-in provider shapes + configured patterns + vault needles. The broad
    #619 shapes, assignments and codes are separate steps of redact() and are not in here."""
    from mempalace import redact as R

    return R.patterns(), R._placeholder


def strong_redact(text, passes, placeholder) -> tuple:
    """(text with every strong run replaced, Counter of kinds replaced)."""
    kinds_hit = collections.Counter()
    if not text:
        return text, kinds_hit
    out = text
    for combined, kinds in passes:

        def sub(m, kinds=kinds):
            if m.group("_mprkeep") is not None:
                return m.group(0)
            kind = next(
                k for i, k in enumerate(kinds) if m.group(f"_mpr{i}") is not None
            )
            kinds_hit[kind] += 1
            return placeholder(kind, m.group(0))

        out = combined.sub(sub, out)
    return out, kinds_hit


def strong_redact_value(value, passes, placeholder) -> tuple:
    """A JSON value (metadata) with its strings strong-redacted at any depth, dict KEYS included; (value, Counter).
    A redacted key that collides with another key keeps both, the later one suffixed ``#2``, ``#3``…"""
    hit = collections.Counter()
    if isinstance(value, str):
        return strong_redact(value, passes, placeholder)
    if isinstance(value, dict):
        out = {}
        for key, v in value.items():
            nk, kk = (
                strong_redact(key, passes, placeholder)
                if isinstance(key, str)
                else (key, collections.Counter())
            )
            hit += kk
            if nk in out:
                n = 2
                while f"{nk}#{n}" in out:
                    n += 1
                nk = f"{nk}#{n}"
            out[nk], k = strong_redact_value(v, passes, placeholder)
            hit += k
        return out, hit
    if isinstance(value, list):
        out = []
        for v in value:
            nv, k = strong_redact_value(v, passes, placeholder)
            out.append(nv)
            hit += k
        return out, hit
    return value, hit


# ---- --refile: the full redact() over drawers filed by an older redactor (Flow da26f153) ----
# The strong passes above are the check's own. redact() also runs the broad #619 shapes, assignments and the
# PIN pass (mempalace #809/#812). A drawer filed while the daemon ran an older redactor keeps what the newer one
# takes: on 2026-12-26 the daemon had run a pre-#812 redactor since 12-24 10:13 while the disk had #812 from
# 12-25 20:44, and secret_drawers counted 11573 such runs in 9474 diary drawers. --refile judges the drawers
# of a window with redact() and re-files the changed ones in place through redact_rows (lock, md5
# compare-and-set, 0600 backup, re-embed). It prints counts only, and writes nothing without --commit.

REFILE_LOOKBACK_H = 14  # filed_at is ISO text, "...Z" or naive local: fetch this much wider, then cut exactly


def full_redactor():
    """mempalace.redact.redact: every pass, the PIN pass included."""
    from mempalace.redact import redact

    return redact


def meta_redactor():
    """mempalace.redact.redact_metadatas: a write's own rules for metadata VALUES (a 64-hex source_key kept, the broad
    shapes skipped on identity fields). The refile judges with it, never with rules of its own: a rule kept here
    called every drawer written since #815 changed, and --commit would have overwritten its source_key."""
    from mempalace.redact import redact_metadatas

    return redact_metadatas


def _sd():
    import secret_drawers

    return secret_drawers


def _added(old: str, new: str, other: str = "unknown") -> collections.Counter:
    """Placeholder kinds ``new`` holds beyond ``old``; a change that adds none counts once as ``other``."""
    if old == new:
        return collections.Counter()
    pat = _sd().PLACEHOLDER
    got = collections.Counter(m.group(1) for m in pat.finditer(new))
    got.subtract(m.group(1) for m in pat.finditer(old))
    got = +got
    return got or collections.Counter({other: 1})


def _keyed(old, new, redact) -> tuple:
    """(``new`` with its dict KEYS run through ``redact`` at any depth, Counter of the kinds ``new`` and its keys hold
    beyond ``old``). ``new`` is ``old`` with its strings redacted: the same shape, the same keys."""
    hit = collections.Counter()
    if isinstance(new, str):
        return new, _added(old, new)
    if isinstance(new, dict):
        out = {}
        for key, v in new.items():
            nk = redact(key) if isinstance(key, str) else key
            if isinstance(key, str):
                hit += _added(key, nk)
            if nk in out:
                n = 2
                while f"{nk}#{n}" in out:
                    n += 1
                nk = f"{nk}#{n}"
            out[nk], k = _keyed(old[key], v, redact)
            hit += k
        return out, hit
    if isinstance(new, list):
        out = []
        for was, v in zip(old, new):
            nv, k = _keyed(was, v, redact)
            out.append(nv)
            hit += k
        return out, hit
    return new, hit


def refile_meta(meta, redact) -> tuple:
    """(a row's metadata as a write would store it today, Counter of kinds). Values are judged by the write path's own
    function (meta_redactor). Keys are run through ``redact`` too: a write leaves them alone, so a secret in one is
    only ever taken out here or by the nightly scan. Metadata that is not an object (no writer stores one) is judged
    as one plain value."""
    whole = meta if isinstance(meta, dict) else {"": meta}
    new = meta_redactor()([whole])[0]
    out, hit = _keyed(whole, new, redact)
    return (out if isinstance(meta, dict) else out[""]), hit


def refile_split(docs: list, redact, crossed: list | None = None):
    """The chunks of one split drawer, re-filed: the whole is redacted once and each placeholder placed back on
    the chunks (secret_drawers._place), so a run across a cut is hidden in every chunk it touches: the chunk
    where it starts gets the placeholder, the others lose their part of it. Each chunk is then redacted on its own
    too (what a chunk alone matches). None when the whole's redaction cannot be placed, or a placeholder's place is
    ambiguous (periodic text: its possible span is wider than its certain one), so no text a redaction did not
    match is ever cut (refused, never guessed or widened; CodeRabbit on pd#457). When ``crossed`` is a list, the
    index of every chunk a replacement crossing a cut touches is appended to it, whatever else that chunk gains."""
    sd = _sd()
    whole = "".join(docs)
    cleaned = redact(whole)
    if cleaned == whole:
        return [redact(d) for d in docs]
    spans = sd._place(whole, cleaned)
    if spans is None:
        return None
    marks = list(sd.PLACEHOLDER.finditer(cleaned))
    if len(marks) != len(spans):
        return None
    hides = []
    for (ca, cb, pa, pb, _kind), m in zip(spans, marks):
        if pb > pa and (pa < ca or pb > cb):
            return None
        hides.append((ca, cb, m.group(0)))
    if crossed is not None:
        starts = [0]
        for d in docs:
            starts.append(starts[-1] + len(d))
        for a, b, _ph in hides:
            touched = [i for i in range(len(docs)) if a < starts[i + 1] and b > starts[i]]
            if len(touched) > 1:
                crossed.extend(touched)
    out, s = [], 0
    for d in docs:
        e = s + len(d)
        parts, pos = [], s
        for a, b, ph in hides:
            if b <= s or a >= e:
                continue
            if a > pos:
                parts.append(whole[pos:a])
            if s <= a < e:
                parts.append(ph)
            pos = max(pos, min(b, e))
        parts.append(whole[pos:e])
        out.append(redact("".join(parts)))
        s = e
    return out


def _parent(meta) -> str | None:
    """A split chunk's drawer: parent_drawer_id, or parent_entry_id alone (diary chunks written before both
    were stamped)."""
    if not isinstance(meta, dict):
        return None
    for key in ("parent_drawer_id", "parent_entry_id"):
        v = meta.get(key)
        if isinstance(v, str) and v:
            return v
    return None


PART_REDACTED = "part-redacted"  # a kind of its own: such a split is never "only code", and the count shows it


def _part_redacted(chunks: list, gains: list) -> bool:
    """True when a split's chunks sit in several tables, every chunk of one table gains nothing though one of them holds
    a placeholder, and another table's still gain. ``chunks`` are (table, row) pairs, ``gains`` their kinds. That is
    what redact_rows could leave while it committed table by table (before pd#477): in one table a split was always
    one transaction. Other writers can leave the same shape; it is then re-filed in full, which is safe."""
    raw, done = set(), set()
    for (table, row), kinds in zip(chunks, gains):
        if kinds:
            raw.add(table)
        elif _sd().PLACEHOLDER.search(row[2] or ""):
            done.add(table)
    return bool(raw and done - raw)


NOT_A_REASON = "short or known shape"  # refused: a change that takes out only what not_a_refile_reason names
_TIMESTAMP_ID = re.compile(r"([0-9]{8})-([0-9]{6})(?:-[0-9]{1,3})?")
_PATH_PART = re.compile(r"[A-Za-z0-9]{3,}")
INDEX_KEY = "aaak_source"  # the compressed index line: the one place a short code run is read as noise
CONTEXT = 120  # characters of the old text kept on each side of a span (the judge reads the cue near it)
# The words that, near a number, say it is a secret. Only a number with one near it is a reason to re-file: the PIN
# rule takes every digit run in a PIN word's window (dates, times, counts, flag values, pieces of ids).
CUES = ("pin", "otp", "code", "passcode", "passwd", "password", "pw", "pass", "account", "acct", "routing", "card",
        "cvv", "ssn", "member", "policy", "confirmation", "token", "secret", "key", "login", "wifi", "ssid")
CUE_WORDS_BEFORE = 4  # a cue with at most this many words between it and the number ("the PIN for the gate is 4821")
CUE_WORDS_AFTER = 3  # a cue among this many words after the number ("4821 is the pin")
_WORD = re.compile(r"[A-Za-z0-9]+(?:['\u2019][A-Za-z]+)?")  # a word; "door-pin" and "DB_PASSWORD" are two or three
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
# A sentence end: . or ! (closing quotes and brackets allowed) then a space or a line break; a ';'; or a blank line.
# A '?' ends none ("What's the PIN? 4821"), nor does a ':' ("PIN: 4821").
_SENTENCE_END = re.compile(r"""[.!]+["')\]]*\s+|;|\n[ \t]*\n""")
# What follows a cue that labels a value: '=' or ':' (after a closing quote, as in a JSON pair, escaped or not), then
# any spaces and an opening quote. The token after it is the label's value.
_LABEL = re.compile(r"""(?:\\?["'])?[ \t]*[=:]\s*(?:\\?["'])?""")
# The start of a label's value token up to the number: a part of two or more letters in it, and the number joined
# on by '-' or ':'.
_NAME_BEFORE = re.compile(r"""[^\s"'\\]*[A-Za-z]{2}[^\s"'\\]*[-:]""")
# Cues whose label names a value whatever its token looks like: "pin: gate-4821" is a PIN.
_VALUE_CUES = frozenset(("pin", "otp", "code", "passcode", "cvv"))
# What may follow a cue run together with it ("accountnumber", "acctno"), besides another cue ("pincode").
_RUN_TAILS = ("number", "numbers", "no")
# The ssn cue written out ("social security number", "social security no.", "social security:",
# socialSecurityNumber) or as "SS#" / "SS #": read as "ssn" (a label's ':' is kept).
_SSN_WORDS = re.compile(
    r"(?i)\bsocial[\s_-]*security(?:[\s_-]*(?:numbers?|nums?|nos?|nr|#)(?![A-Za-z])|(?=[ \t]*:))|\bss[ \t]*#"
)
# An HTML entity (&nbsp; &quot; &#39; &#x27;): read as a space, so its ';' ends no sentence and it is no word.
_ENTITY = re.compile(r"&(?:[A-Za-z][A-Za-z0-9]{1,31}|#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6});")
# A sentence that points on to what follows ("Your PIN is shown below.", "Your PIN:"): the window crosses the one
# sentence end or blank line after it.
_POINTER = re.compile(r"(?i)(?:(?<![A-Za-z])below|:)[ \t]*$")
_NOT_AN_END = ("no", "nr", "num")  # "account no. 4821": an abbreviation's period ends no sentence
_FLAG = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_([A-Z0-9]+)=$")  # CONSTANT_NAME= right before
_NUMERIC = re.compile(r"[0-9][0-9T:./ -]*")  # digits, or a date-time's characters (a date may use "/")
_GROUPED = re.compile(r"[0-9]{3,4}(?:[ ./-][0-9]{3,4})+")  # 4821-7734, 4821 7734, 1234/5678/9012, 1234.5678.9012


def _plain_cue(w: str):
    """The cue a lower-case word is, as it is or plural; None for no cue."""
    if w in CUES:
        return w
    if w.endswith("s") and w[:-1] in CUES:
        return w[:-1]
    return None


def _cues_in(word: str) -> set:
    """The cues a word is made of: as it is, plural or possessive ("PINs", "card's"), the first or last part of a
    camelCase name ("accountNumber", "doorPin"), or a cue run together with another cue, "number" or "no"
    ("pincode", "acctno")."""
    found = set()
    parts = _CAMEL.split(word)
    for w in (word, parts[0], parts[-1]):
        w = re.sub(r"['\u2019]s$", "", w.lower())
        cue = _plain_cue(w)
        if cue:
            found.add(cue)
            continue
        for i in range(2, len(w) - 1):
            tail = _plain_cue(w[i:])
            if w[:i] in CUES and (tail or w[i:] in _RUN_TAILS):
                found.update(c for c in (w[:i], tail) if c)
    return found


def _is_cue(word: str) -> bool:
    """True for a cue word (_cues_in)."""
    return bool(_cues_in(word))


def _ends(text: str):
    """The sentence ends in ``text``, as (start, end) pairs. None is a period after no / nr / num, or a period or
    '!' right after a cue ("PIN! 4821")."""
    out = []
    for m in _SENTENCE_END.finditer(text):
        c = text[m.start()]
        if c in ".!":
            w = re.search(r"[A-Za-z]+$", text[: m.start()])
            if w and ((c == "." and w.group(0).lower() in _NOT_AN_END) or _is_cue(w.group(0))):
                continue
        out.append((m.start(), m.end()))
    return out


def _labels_a_name(word: str, rest: str) -> bool:
    """True when ``rest``, the text from the cue ``word`` to the span, makes the cue a label (cue= or cue:) and puts
    the span inside the token right after it, past a part of two or more letters and joined on by '-' or ':': the
    number is part of the name the label names (key=gv:license-renew-2027), not its value (key=2027-renew,
    key=x-4821). A value cue (_VALUE_CUES) labels a value whatever its token looks like (pin: gate-4821)."""
    if _cues_in(word) & _VALUE_CUES:
        return False
    m = _LABEL.match(rest)
    return bool(m) and bool(_NAME_BEFORE.fullmatch(rest, m.end()))


def _cue_near(before: str, after: str) -> bool:
    """True when a cue is among the CUE_WORDS_BEFORE + 1 words before the span or the CUE_WORDS_AFTER words after
    it, in the same sentence. After a sentence that points on (_POINTER: it ends with "below" or ':'), the window
    crosses the one sentence end or blank line that follows. A cue before the span that labels a name the span sits
    inside (_labels_a_name) does not count. A raw escape such as ``\\n`` is left as it is: at most one more word
    between cue and number, and never a sentence end that would drop a cue. An HTML entity reads as a space
    ("PIN&nbsp;4821")."""
    before, after = (_SSN_WORDS.sub("ssn", _ENTITY.sub(" ", t)) for t in (before, after))
    ends = _ends(before)
    if ends and _POINTER.search(before, 0, ends[-1][0]):
        ends.pop()
    if ends:
        before = before[ends[-1][1] :]
    ends = _ends(after)
    if ends:
        after = after[: ends[0][0]]
    return any(
        _is_cue(m.group(0)) and not _labels_a_name(m.group(0), before[m.end() :])
        for m in list(_WORD.finditer(before))[-(CUE_WORDS_BEFORE + 1) :]
    ) or any(_is_cue(w) for w in _WORD.findall(after)[:CUE_WORDS_AFTER])


def _flag_value(text: str, before: str) -> bool:
    """True for a one-digit value of a CONSTANT_NAME= whose last part is no cue (FAKE_STRICT_MODE=1): a flag."""
    m = _FLAG.search(before)
    return len(text) == 1 and text.isdigit() and bool(m) and not _is_cue(m.group(1))


def _luhn(digits: str) -> bool:
    """True when ``digits`` passes the Luhn check (what a card number carries)."""
    total = 0
    for i, c in enumerate(reversed(digits)):
        d = int(c) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def _secret_by_shape(text: str) -> bool:
    """True for a number that is a reason with no cue: grouped, or 13 to 19 digits that pass the Luhn check."""
    return bool(_GROUPED.fullmatch(text)) or (text.isdigit() and 13 <= len(text) <= 19 and _luhn(text))


def not_a_refile_reason(kind: str, text: str, in_index: bool = False, before=None, after=None) -> bool:
    """True when what a placeholder of ``kind`` stands for is, by its shape alone, no reason to re-file a drawer:
    a one- to three-digit code run, only ``in_index`` (the compressed index line, aaak_source: in the document it
    may be a real short PIN or card code, and the cue that made the redactor take it is not seen here); a code that
    is a timestamp id, YYYYMMDD-HHMMSS with an optional -N..NNN, whose date and time are real and in 2000-2099; an
    encoded value that is a path of three or more parts of three or more letters and digits, with no + or =, no
    two capitals in a row and no digit before a lower-case letter, which rules out nearly every random base64
    string (checked against the shapes a nightly refile count called noise, 2027-01-01). A token is always a
    reason: a label shape is also how people write passphrases.

    The PIN rule takes every digit run in a PIN word's window, so a code span read with ``before`` and ``after``
    (the old text around it) that is made of digits or a date-time's characters (_NUMERIC) is a reason only when a
    cue word (CUES) is near it (_cue_near): among the words before it with at most CUE_WORDS_BEFORE between, or
    among the CUE_WORDS_AFTER words after it, in the same sentence. A cue counts plural, possessive, as the last
    part of a compound, setting or camelCase name, as the first part of a camelCase name, run together with another
    cue, "number" or "no" ("pincode", "acctno"), and "social security number" / "no." / ":" and "SS#" / "SS #" count as
    ssn; a sentence end (". ", "! ", ";", a blank line; not "?", ":", "no.", a cue's period or '!', or an HTML
    entity's ';': an entity reads as a space) closes the window, except that after a sentence ending with "below"
    or ':' it crosses the one end that follows. A cue= or cue: label names only the token right after it: a number
    joined by '-' or ':' inside that token to a part of two or more letters is part of a name, so that label is no
    cue for it (key=gv:license-renew-2027), unless the cue is pin, otp, code, passcode or cvv (pin: gate-4821 is a
    reason); any other cue in the window still is. A date written as a PIN is a
    reason; a date, time, count or piece of an id with no cue near is not, nor is a one-digit value of a
    CONSTANT_NAME= whose last part is no cue (_flag_value: a flag, even near a cue). With no cue it stays a reason
    when it is grouped or passes the Luhn check (_secret_by_shape). With ``before`` None (no context given) nothing
    can show the cue is missing: a reason.
    Every other kind, and any other text, is a reason."""
    if kind == "code":
        if in_index and re.fullmatch(r"[0-9]{1,3}", text):
            return True
        m = _TIMESTAMP_ID.fullmatch(text)
        if m:
            try:
                when = dt.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
            except ValueError:
                return False
            return 2000 <= when.year <= 2099
        if before is None or not _NUMERIC.fullmatch(text) or _secret_by_shape(text):
            return False
        if _flag_value(text, before):
            return True
        return not _cue_near(before, after or "")
    if kind == "encoded":
        parts = text.split("/")
        return (len(parts) >= 3 and all(_PATH_PART.fullmatch(p) for p in parts)
                and not re.search(r"[A-Z]{2}|[0-9][a-z]", text))
    return False


def _spans(old: str, new: str):
    """(kind, text, before, after) for each placeholder ``new`` (``old`` redacted) adds, with up to CONTEXT characters
    of ``old`` on each side; None when a placeholder cannot be placed
    in ``old`` exactly (secret_drawers._place: no placement, or one whose certain and possible spans differ)."""
    if old == new:
        return []
    sd = _sd()
    placed = sd._place(old, new)
    if placed is None:
        return None
    out = []
    for (ca, cb, pa, pb, kind), m in zip(placed, sd.PLACEHOLDER.finditer(new)):
        if (ca, cb) != (pa, pb):
            return None
        if old[ca:cb] != m.group(0):  # a placeholder ``old`` already held stands for itself
            out.append((kind, old[ca:cb], old[max(0, ca - CONTEXT) : ca], old[cb : cb + CONTEXT]))
    return out


def _meta_spans(old, new):
    """_spans over every string of a metadata value, at any depth; None when a key or a non-string value changed."""
    if isinstance(old, str) and isinstance(new, str):
        return _spans(old, new)
    if isinstance(old, dict) and isinstance(new, dict):
        if set(old) != set(new):
            return None
        pairs = [(old[k], new[k]) for k in old]
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        pairs = list(zip(old, new))
    else:
        return [] if old == new else None
    out = []
    for a, b in pairs:
        s = _meta_spans(a, b)
        if s is None:
            return None
        out += s
    return out


def _only_not_a_reason(doc: str, meta, hit) -> bool:
    """True when everything ``hit`` would change in its row's document and metadata is a span not_a_refile_reason
    names. A kind that is no placeholder (a straddle, an unplaced change, a part-redacted split), a changed key or a
    span that cannot be placed exactly is a reason: judged as before."""
    if not hit[5] or any(k in ("straddle", "unknown", PART_REDACTED) for k in hit[5]):
        return False
    d = _spans(doc, hit[3])
    if d is None:
        return False
    spans = [(kind, text, False, b, a) for kind, text, b, a in d]
    new = hit[4]
    if isinstance(meta, dict) and isinstance(new, dict):
        if set(meta) != set(new):
            return False
        for k in meta:
            m = _meta_spans(meta[k], new[k])
            if m is None:
                return False
            spans += [(kind, text, k == INDEX_KEY, b, a) for kind, text, b, a in m]
    else:
        m = _meta_spans(meta, new)
        if m is None:
            return False
        spans += [(kind, text, False, b, a) for kind, text, b, a in m]
    if not spans:
        return False
    return all(not_a_refile_reason(kind, text, in_index, b, a) for kind, text, in_index, b, a in spans)


def judge_refile(table: str, rows: list, redact, refused=None, tables=None) -> list:
    """Scan rows (table, id, wing, new_doc, new_meta, kinds, md5s) for redact_rows, from (id, wing, document,
    metadata, md5...) rows: each changed by the full redaction. ``tables`` (parallel to ``rows``) names each
    row's table when they differ, else every row is ``table``'s. Chunks of a split drawer (_parent) are judged
    together whatever their tables, in chunk order, each kept with its own table. Refused, never written, and
    counted in ``refused``: a split whose chunks carry no split_total ("no split_total": nothing says its last
    chunk is there; the writers before split_total are left to another path), one with a chunk missing or
    doubled ("incomplete"), one whose redaction cannot be placed or is ambiguous ("unplaced"), and a row or a
    split whose source_file the redaction would change ("link": closets and drawers link by it, and refile
    reads a window, so a one-sided change would part them; the nightly scan's linked_rows handles both sides),
    and a row or chunk whose every change is a span not_a_refile_reason names (NOT_A_REASON: a short code run
    in the index line, or a known non-secret shape; a row that loses anything else is re-filed with the full
    redaction, those spans included; a split with a straddle is re-filed in every chunk it touches).
    The rows of a split one table of which is already done gain PART_REDACTED too (_part_redacted)."""
    refused = collections.Counter() if refused is None else refused
    tables = [table] * len(rows) if tables is None else list(tables)
    found, groups = [], collections.defaultdict(list)
    for t, row in zip(tables, rows):
        parent = _parent(row[3])
        if parent:
            groups[parent].append((t, row))
            continue
        did, wing, doc, meta0, *md5 = row
        nd = redact(doc or "")
        nm, km = refile_meta(meta0, redact)
        kinds = _added(doc or "", nd) + km
        if not kinds:
            continue
        if _source(meta0) != _source(nm):
            refused["link"] += 1
            continue
        hit = (t, did, wing, nd, nm, kinds, tuple(md5))
        if _only_not_a_reason(doc or "", meta0, hit):
            refused[NOT_A_REASON] += 1
            continue
        found.append(hit)
    for parent, chunks in groups.items():
        totals = {c[1][3].get("split_total") for c in chunks}
        if totals == {None}:
            refused["no split_total"] += 1
            continue
        try:
            (total,) = {int(v) for v in totals}
            idx = sorted(int(c[1][3].get("chunk_index")) for c in chunks)
        except (TypeError, ValueError):
            refused["incomplete"] += 1
            continue
        if idx != list(range(total)):
            refused["incomplete"] += 1
            continue
        chunks.sort(key=lambda c: int(c[1][3]["chunk_index"]))
        crossed: list = []
        new = refile_split([c[1][2] or "" for c in chunks], redact, crossed)
        if new is None:
            refused["unplaced"] += 1
            continue
        out, gains, link, olds = [], [], False, {}
        for (t, (did, wing, doc, meta0, *md5)), nd in zip(chunks, new):
            nm, km = refile_meta(meta0, redact)
            link = link or _source(meta0) != _source(nm)
            kinds = _added(doc or "", nd, "straddle") + km
            gains.append(kinds)
            if kinds:
                out.append((t, did, wing, nd, nm, kinds, tuple(md5)))
                olds[(t, did)] = (doc or "", meta0)
        part = _part_redacted(chunks, gains)
        if part:
            for hit in out:
                hit[5][PART_REDACTED] = 1
        if link:
            refused["link"] += 1
            continue
        # a part-redacted split, or one where a replacement crosses a chunk cut (one half may look like a short span
        # alone), is re-filed in every chunk it touches: the crossing is read from the placement itself, since a chunk
        # that also gains another placeholder shows no "straddle" kind; otherwise a chunk that loses only such spans
        # is left
        if not part and not crossed and not any("straddle" in h[5] for h in out):
            keep = [h for h in out if not _only_not_a_reason(*olds[(h[0], h[1])], h)]
            refused[NOT_A_REASON] += len(out) - len(keep)
            out = keep
        found += out
    return found


def _when(text: str):
    when = dt.datetime.fromisoformat(text)
    return when if when.tzinfo else when.astimezone()


def refile_add_split_chunks(conn, tagged: list) -> None:
    """Add to ``tagged`` ((table, row) pairs) every chunk, in any table, of each split drawer one of its rows
    belongs to: a split is judged whole (judge_refile), whatever the date or slice of its other chunks."""
    # a split's chunks may sit in two tables (shared and private): read them from every table, by either key
    parents = sorted({p for _t, r in tagged if (p := _parent(r[3]))})
    if parents:
        have = {(t, r[0]) for t, r in tagged}
        for table in TABLES:
            for r in conn.execute(
                f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} "
                "WHERE metadata->>'parent_drawer_id' = ANY(%s) OR metadata->>'parent_entry_id' = ANY(%s)",
                (parents, parents),
            ).fetchall():
                if (table, r[0]) not in have:
                    have.add((table, r[0]))
                    tagged.append((table, r))


def refile_scope(conn, args, refused, progress) -> tuple:
    """(found, rows read) for the window: every table's drawers filed in [since, until), of the given wings and
    rooms, plus every chunk of a split drawer one of them belongs to (whatever its date), probe rows left out."""
    redact = full_redactor()
    sd = _sd()
    since = _when(args.since)
    until = _when(args.until) if args.until else None
    # stored stamps are naive local time (all of them on 12-26) or carry an offset: the SQL cutoff is the
    # window's start in local time less the lookback, so the text compare admits every row the exact one does
    stamp = (since.astimezone() - dt.timedelta(hours=REFILE_LOOKBACK_H)).strftime("%Y-%m-%dT%H:%M")
    tagged = []
    for table in TABLES:
        sql = f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} WHERE metadata->>'filed_at' >= %s"
        params: list = [stamp]
        if args.wing:
            sql += " AND wing = ANY(%s)"
            params.append(list(args.wing))
        if args.room:
            sql += " AND room = ANY(%s)"
            params.append(list(args.room))
        for r in conn.execute(sql, params).fetchall():
            when = sd.filed((r[3] or {}).get("filed_at") if isinstance(r[3], dict) else None)
            if when is None or when < since or (until is not None and when >= until) or r[1] == PROBE_WING:
                continue
            tagged.append((table, r))
    refile_add_split_chunks(conn, tagged)
    found = judge_refile("", [r for _t, r in tagged], redact, refused, [t for t, _r in tagged])
    progress["rows"] = len(tagged)
    return found, len(tagged)


def slice_of(drawer_id: str, n: int) -> int:
    """The rotating slice a drawer is in: the first byte of md5(id) mod n (the SQL below says the same)."""
    import hashlib

    return hashlib.md5(drawer_id.encode()).digest()[0] % n


def refile_pages(conn, k: int, n: int, refused, progress, stop_at=None, page: int = PAGE, start=None):
    """The full redaction judged over the drawers in slice ``k`` of ``n`` (every table, probe rows left out), in keyset
    pages by id: yields each page's rows for redact_rows, so a caller holds one page at a time. Chunks of a split
    drawer are fetched whole whatever their slice (refile_add_split_chunks) and judged with it, so a split can come
    again on a later page (and be counted again in ``refused``). ``stop_at`` (a ``time.monotonic()`` value) stops at
    the first page boundary past it. ``progress`` gets "rows" (rows read), "stopped" (budget ran out), "complete"
    (every table read to its end) and "resume": on a stop, (table, last id judged) to pass as ``start`` next time
    ("" for a table not begun), else None. ``start`` skips the tables before its table and the ids up to its id
    there; one naming a table not in TABLES is ignored (the run starts at the top)."""
    redact = full_redactor()
    tables = list(TABLES)
    first, after = start if start and start[0] in tables else (tables[0], "")
    progress.update(rows=0, stopped=False, complete=False, resume=None)
    for table in tables[tables.index(first):]:
        last = after if table == first else ""
        while True:
            if stop_at is not None and time.monotonic() >= stop_at:
                progress["stopped"] = True
                progress["resume"] = (table, last)
                return
            rows = conn.execute(
                f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} WHERE id > %s "
                "AND mod(get_byte(decode(md5(id), 'hex'), 0), %s) = %s ORDER BY id LIMIT %s",
                (last, n, k, page),
            ).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            progress["rows"] += len(rows)
            tagged = [(table, r) for r in rows if r[1] != PROBE_WING]
            refile_add_split_chunks(conn, tagged)
            yield judge_refile("", [r for _t, r in tagged], redact, refused, [t for t, _r in tagged])
    progress["complete"] = True


def refile_slice(conn, k: int, n: int, refused, progress, stop_at=None, page: int = PAGE, start=None) -> dict:
    """Every page of refile_pages in one {(table, id): row} (a row a later page sees again is counted once): for the
    nightly check, whose weekly rotation re-judges the whole palace under today's rules. ``start`` and
    ``progress["resume"]`` as in refile_pages."""
    found: dict = {}
    for hits in refile_pages(conn, k, n, refused, progress, stop_at, page, start):
        for hit in hits:
            found[(hit[0], hit[1])] = hit
    return found


SLICES_MAX = 256  # a slice is one byte of md5(id) mod N: past 256 some slices would be empty


def _slice_arg(text: str) -> tuple:
    """"K/N" as (k, n), K from 1 as the CHECK line prints it ("slice 3/7")."""
    import argparse

    m = re.fullmatch(r"([0-9]{1,3})/([0-9]{1,3})", text)
    k, n = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    if not 1 <= k <= n <= SLICES_MAX:
        raise argparse.ArgumentTypeError(f"K/N with 1 <= K <= N <= {SLICES_MAX}")
    return k - 1, n


# What CHECK palace-refile-zero counts, and what ``--refile --as-check`` writes (Sen 2026-12-27): a drawer that gains
# only SKIP_KIND is left as filed, except in FULL_WINGS. Both read it here, so a command the check prints writes just
# what the check counted.
SKIP_KIND = "code"
FULL_WINGS = ("money", "squire", "ha")


def _drawer_key(hit) -> tuple:
    """The drawer a judged row belongs to: a split's chunks share one."""
    parent = _parent(hit[4])
    return ("split", parent) if parent else ("row", hit[0], hit[1])


def refile_select(hits: list, skip_kind, full_wings) -> tuple:
    """(rows to re-file, those of them in a full wing, how many of these gain only SKIP_KIND, rows skipped).

    With ``skip_kind`` a row that gains only that kind is skipped, unless its wing is in ``full_wings``. A split is one drawer: its
    chunks are kept or skipped together, on what all of them gain. A run across a cut puts its placeholder in one
    chunk and takes the rest from the next ("straddle"), so chunk by chunk one side could be written without the
    other, and part of the secret would stay with nothing marking it."""
    drawers = collections.defaultdict(list)
    for hit in hits:
        drawers[_drawer_key(hit)].append(hit)
    keep, full, only, skipped = [], [], 0, 0
    for group in drawers.values():
        gained = {kind for hit in group for kind in hit[5]}
        narrow = SKIP_KIND in gained and gained <= {SKIP_KIND, "straddle"}  # counted whether or not it is skipped
        if any(hit[2] in full_wings for hit in group):
            full += group
            only += len(group) if narrow else 0
        elif narrow and skip_kind == SKIP_KIND:
            skipped += len(group)
            continue
        keep += group
    return keep, full, only, skipped


def refile_main(argv) -> int:
    """palace_secrets.py --refile (--since ISO [--until ISO] [--wing W]... [--room R]... | --slice K/N)
    [--as-check | --skip-kind code [--full-wing W]...] [--commit]"""
    import argparse

    # allow_abbrev=False (Flow e1243f38): with the default, --c or --com parsed as --commit and a mistyped dry run
    # became a real redact write. Every option must be spelled in full.
    ap = argparse.ArgumentParser(prog="palace_secrets.py --refile", allow_abbrev=False)
    scope = ap.add_mutually_exclusive_group(required=True)
    scope.add_argument("--since", help="filed_at from (ISO; naive = local time); the whole scope is held in memory")
    scope.add_argument("--slice", type=_slice_arg, metavar="K/N",
                       help="slice K of N of every drawer (1/1 = all of them), read and written a page at a time")
    ap.add_argument("--until", help="filed_at before (ISO)")
    ap.add_argument("--wing", action="append", help="only this wing (repeatable)")
    ap.add_argument("--room", action="append", help="only this room (repeatable)")
    ap.add_argument("--skip-kind", choices=(SKIP_KIND,), help="leave alone a drawer that gains only this kind")
    ap.add_argument("--full-wing", action="append", default=[], metavar="W",
                    help="this wing ignores --skip-kind; its rows are counted apart (repeatable)")
    ap.add_argument("--as-check", action="store_true",
                    help=f"what CHECK palace-refile-zero counts: --skip-kind {SKIP_KIND}, full wings {', '.join(FULL_WINGS)}")
    ap.add_argument("--commit", action="store_true", help="write through redact_rows (default: a dry run)")
    args = ap.parse_args(argv)
    if args.as_check:
        if args.skip_kind or args.full_wing:
            ap.error("--as-check takes no --skip-kind or --full-wing")
        args.skip_kind, args.full_wing = SKIP_KIND, list(FULL_WINGS)
    if args.slice and (args.until or args.wing or args.room):
        ap.error("--slice takes no --until, --wing or --room")  # it reads every wing: never look filtered and not be
    import psycopg

    env_file = Path(os.environ.get("PALACE_CHECKS_DSN_FILE") or "~/.config/palace-daemon/env").expanduser()
    dsn = read_var(env_file, "MEMPALACE_POSTGRES_DSN")
    if not dsn:
        print("refile: no DSN in the daemon env file")
        return 2
    try:
        return _refile_run(args, dsn, psycopg)
    except Exception as exc:  # noqa: BLE001 -- counts only: an exception's text may hold drawer text
        print(f"refile: failed ({exc_reason(exc)})")
        return 2


def _refile_run(args, dsn, psycopg) -> int:
    full_redactor()  # mempalace importable before any connection
    passes, placeholder = strong_passes()
    refused, progress = collections.Counter(), {}
    wings, kinds, n = collections.Counter(), collections.Counter(), collections.Counter()
    # A split comes again with each page that holds one of its chunks: it is taken once, whole. By drawer, not by row: a
    # chunk that changed after its split's page failed would otherwise be written alone.
    seen: set = set()
    writing = 0  # rows of the page redact_rows has not returned from

    def report(stopped: bool) -> None:
        mode = "commit" if args.commit else "dry run"
        early = "STOPPED early: " if stopped else ""
        print(f"refile {mode}: {early}scanned {progress.get('rows', 0)} rows; {n['found']} would change")
        for wing, k in wings.most_common():
            print(f"  {wing}: {k}")
        if kinds:
            print("  kinds: " + ", ".join(f"{label(k)}×{v}" for k, v in kinds.most_common()))
        if args.full_wing:
            print(f"  full-wing rows: {n['full']} would change (of which code-only {n['only']})")
        if args.skip_kind:
            print(f"  skipped (only {args.skip_kind}): {n['skipped']}")
        if refused:
            print("  refused: " + ", ".join(f"{k} {v}" for k, v in sorted(refused.items())))
        if args.commit and n["found"]:
            print(f"redacted {n['done']} failed {n['bad']}")
        if writing:
            print(f"  in the page being written: {writing} (rolled back, unless the stop came as it committed: rerun)")

    with psycopg.connect(dsn, connect_timeout=20, autocommit=True) as conn:
        conn.execute("SET statement_timeout = '300s'")
        if args.slice:
            pages = refile_pages(conn, *args.slice, refused, progress, page=PAGE)
        else:
            found, progress["rows"] = refile_scope(conn, args, refused, progress)
            pages = [found]
        try:
            for hits in pages:
                hits = [h for h in hits if _drawer_key(h) not in seen]
                seen.update(_drawer_key(h) for h in hits)
                keep, full, only, skipped = refile_select(hits, args.skip_kind, set(args.full_wing))
                n.update(found=len(keep), full=len(full), only=only, skipped=skipped)
                wings.update(safe_label(h[2] or "-", passes, placeholder) for h in keep)
                for h in keep:
                    kinds.update(h[5])
                if args.commit and keep:
                    writing = len(keep)
                    done, bad = redact_rows(conn, keep, state_dir("backup"))
                    n.update(done=done, bad=bad)
                    writing = 0
        except BaseException:  # an interrupt too: pages already written are reported before it goes on
            report(stopped=True)
            raise
    report(stopped=False)
    return 1 if n["bad"] else 0


# ---- the line ----


def safe_label(text, passes=None, placeholder=None) -> str:
    """A wing or kind for the line: checklib.label, and never a value a strong pass would take."""
    out = label(text)
    if passes is not None and strong_redact(out, passes, placeholder)[1]:
        return "<wing name holds a secret shape>"
    return out


def assess(
    hits: dict,
    redacted: int,
    failed: int,
    scanned: int,
    entities: int,
    ent_hits: int,
    miner: tuple,
    redact_on: bool,
    error: str | None = None,
    leftovers: int = 0,
    passes=None,
    placeholder=None,
    coverage: str | None = None,
    partial: bool = False,
    carried: str | None = None,
) -> str:
    """hits: {(wing, kind): n} over drawers; miner: (state, detail); redacted/failed count drawers and entities;
    coverage: what the scan covered (coverage_text); partial: the scan did not finish its shard this run;
    carried: what the hand-off between runs lost (carried_text), a fail."""
    mstate, mdetail = miner
    miner_txt = f"miner redaction: {mstate}" + (f" ({mdetail})" if mdetail else "")
    left_txt = f"; {leftovers} probe leftover(s)" if leftovers else ""
    left_txt += f"; {carried}" if carried else ""
    if error:
        return line(
            NAME,
            "fail",
            f"scan failed: {error}; {miner_txt}{left_txt}{'; ' + coverage if coverage else ''}",
            "owner palace lane: fix the check",
        )
    n = sum(hits.values())
    by_wing = collections.defaultdict(collections.Counter)
    for (wing, kind), k in hits.items():
        by_wing[safe_label(wing, passes, placeholder)][kind] += k
    parts = [
        f"{w} ({','.join(f'{label(k)}×{c}' for k, c in sorted(ks.items()))})"
        for w, ks in sorted(by_wing.items(), key=lambda x: (-sum(x[1].values()), x[0]))
    ]
    where = "; ".join(parts[:6]) + (
        f"; +{len(parts) - 6} wings" if len(parts) > 6 else ""
    )
    fact = (
        f"{n} hits in drawers{': ' + where if where else ''}, {ent_hits} in entity names; {redacted} redacted"
        f"{', ' + str(failed) + ' NOT redacted' if failed else ''}; {scanned:,} drawers and {entities:,} entities "
        f"scanned; {miner_txt}{left_txt}{'; ' + coverage if coverage else ''}"
    )
    if mstate == "FAIL" or failed:
        return line(
            NAME,
            "fail",
            fact,
            "owner palace lane: the miner stores secrets raw, or a hit stayed; fix first",
        )
    if carried:
        return line(
            NAME,
            "fail",
            fact,
            "owner palace lane: the unit's journal says why the hand-off between runs failed",
        )
    if n or ent_hits:
        nxt = "owner of each wing: rotate what was printed (palace lane names the drawers)"
        if not redact_on:
            nxt += "; palace lane: redact (PALACE_SECRETS_REDACT=1)"
        return line(NAME, "warn", fact, nxt)
    if partial:
        return line(
            NAME,
            "warn",
            fact,
            "owner palace lane: the scan did not finish its shard; raise PALACE_SECRETS_SHARDS if it repeats",
        )
    if mstate != "ok" or leftovers or QUEUE_UNAVAILABLE in (mdetail or ""):
        return line(
            NAME, "warn", fact, "owner palace lane: the miner control did not run clean"
        )
    return line(NAME, "ok", fact)


# ---- the daemon and the probe ----


def queue_status(key) -> tuple:
    """(/mine/status body, None) on a 200 with the queue fields; (None, reason) otherwise (review #344 r2)."""
    try:
        code, body = _daemon("GET", "/mine/status", key, timeout=20)
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return None, type(exc).__name__
    if code != 200:
        return None, f"HTTP {code}"
    gap = queue_gap(body)
    if gap:
        return None, gap
    return body, None


def _daemon(method, path, key, body=None, timeout=60):
    base = os.environ.get("PALACE_DAEMON_URL", "http://127.0.0.1:8085").rstrip("/")
    req = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-API-Key": key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw else {})


def state_dir(sub: str) -> Path:
    root = Path(
        os.environ.get("PALACE_SECRETS_STATE_DIR") or "~/.local/state/palace-secrets"
    ).expanduser()
    d = root / sub
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(d, 0o700)
    return d


def probe_start(key, pdir: Path) -> tuple:
    """(fakes, path, early verdict or None): writes the probe transcript and queues its mine. The skip reason the
    daemon gives is never echoed (it is text from elsewhere): only "mining paused"."""
    fakes = make_fakes()
    session = _secrets.token_hex(16)
    path = pdir / f"{session}.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(probe_transcript(fakes, session))
    try:
        status, out = _daemon(
            "POST",
            "/mine",
            key,
            {
                "dir": str(path),
                "wing": PROBE_WING,
                "mode": "convos",
                "background": True,
            },
        )
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return fakes, path, ("not measured", f"POST /mine failed: {type(exc).__name__}")
    if isinstance(out, dict) and out.get("skipped"):
        return fakes, path, ("not measured", "mining paused")
    if status not in (200, 202):
        return fakes, path, ("not measured", f"POST /mine answered {status}")
    return fakes, path, None


def _rows_for(conn, source: str):
    return conn.execute(
        "SELECT id, document, metadata::text, (metadata->>'chunk_total')::int FROM mempalace_drawers "
        "WHERE metadata->>'source_file' = %s",
        (source,),
    ).fetchall()


def probe_wait(conn, path: Path, fakes: dict, placeholder, deadline: float) -> tuple:
    """Wait until THIS run's probe has every chunk filed (count == chunk_total, stable across two reads), then
    judge it.

    At least two reads happen however late the wait starts (4d141a62): the deadline is set when the probe is
    queued, before the scan, and the scan of the whole palace (~28 min on 2026-11-28) can use all of it. The
    loop used to run zero times then, reporting "not mined: 0 drawers" for a probe filed 41 s into the run."""
    seen = None
    rows: list = []
    total = 0
    reads = 0
    while True:
        rows = _rows_for(conn, str(path))
        reads += 1
        total = max((r[3] or 0 for r in rows), default=0)
        if rows and total and len(rows) >= total:
            if seen == len(rows):
                return judge_probe(
                    [f"{d}\n{m}" for _i, d, m, _t in rows], fakes, placeholder
                )
            seen = len(rows)
        # a count of reads, not a time floor: a slow first query (statement_timeout is 120 s) must not leave one
        # read (CodeRabbit #364)
        if reads >= PROBE_MIN_READS and time.time() >= deadline:
            break
        time.sleep(10)
    return "not measured", f"probe not filed within {PROBE_WAIT_S // 60} min ({wait_state(rows, total)})"


def wait_state(rows: list, total: int) -> str:
    """What the wait saw at its deadline, in counts only: the condition that was not met."""
    if not rows:
        return "not mined: 0 drawers"
    if not total:
        return f"{len(rows)} drawer(s) without chunk_total"
    if len(rows) >= total:      # #344 r1: all filed, but the count was not seen twice the same (still changing)
        return f"{len(rows)} of {total} filed, count not yet stable"
    return f"{len(rows)} of {total} chunk(s) filed"


QUEUE_UNAVAILABLE = "queue: unavailable"


def _count(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and v >= 0


def queue_complete(status) -> bool:
    """Both /mine/status queue fields present, each a mapping of priority to a non-negative number (#344 r3);
    an oldest wait for every priority that has entries, and ``queue_read_errors`` a count (#344 r4)."""
    if not isinstance(status, dict):
        return False
    for field in ("queued_by_priority", "oldest_waiting_s"):
        value = status.get(field)
        if not isinstance(value, dict) or not all(_count(v) for v in value.values()):
            return False
    if any(n > 0 and p not in status["oldest_waiting_s"] for p, n in status["queued_by_priority"].items()):
        return False
    return _count(status.get("queue_read_errors"))


def queue_gap(status) -> str | None:
    """Why this /mine/status snapshot cannot be read as the queue, or None when it can."""
    if not queue_complete(status):
        return "incomplete status"
    if status["queue_read_errors"] > 0:
        return f"{int(status['queue_read_errors'])} read errors"
    return None


def lane_text(status: dict | None, why: str | None = None) -> str:
    """The probe's lane and the backlog it skipped (#344 r1), from /mine/status; counts and seconds only.

    The probe drains first (priority -1, Flow 31d7d1dc), so its timing says nothing about priority-2
    transcript work or about the request path: the backlog is named here, and the request path is the daemon
    watchdog's (#345)."""
    why = why or queue_gap(status)
    if why:
        # review #344 r2/r3/r4: an unavailable, incomplete or partly read snapshot is never an empty queue
        return f"probe lane p-1 · {QUEUE_UNAVAILABLE} ({why}) · request path: daemon watchdog"
    by = status.get("queued_by_priority") or {}
    old = status.get("oldest_waiting_s") or {}
    depth = int(sum(by.values()))
    p2 = old.get("2")
    p2_txt = f"oldest p2 item waiting {int(p2)}s" if p2 is not None else "no p2 item waiting"
    return f"probe lane p-1 · queue depth {depth} · {p2_txt} · request path: daemon watchdog"


def probe_files_cleanup(pdir: Path) -> int:
    """Delete every probe transcript file; the number that could not go. Needs no database."""
    left = 0
    for f in pdir.glob("*.jsonl"):
        try:
            f.unlink()
        except OSError:
            left += 1
    return left


def probe_cleanup(conn, key, pdir: Path, path: Path | None = None) -> int:
    """Delete every probe drawer (this run's and any a past run left); the number left (1 if it cannot look).

    Indexed (palace-daemon 4d141a62, 2026-11-27): starts_with() alone cannot use an index, so it scanned all
    1.5M drawers on every run (7.9 s warm, into the statement timeout cold). The predicate is
    (wing = PROBE_WING AND starts_with(source_file, pdir/)) OR source_file = this run's path: the wing index
    and the source_file expression index, a BitmapOr (1 ms in production).

    Invariant this relies on: every probe drawer is in PROBE_WING, because probe_start is the only writer of
    files under pdir and it always mines them with wing=PROBE_WING (tested). Production on 2026-11-27 held 0
    rows with the pdir prefix outside PROBE_WING. A row outside the wing is still reached for the run that
    wrote it, by its exact path; one an EARLIER run left outside the wing is not (the old full scan did).

    It runs on a fresh autocommit connection after the probe, not inside the probe's transaction: if a run
    crashes before or during cleanup, its drawers stay in PROBE_WING under pdir, and the next run's cleanup
    reaches them through the wing half of the predicate."""
    left = 0
    try:
        # a literal prefix: LIKE would read "_" and "%" in the path as wildcards
        rows = conn.execute(
            "SELECT id FROM mempalace_drawers "
            "WHERE (wing = %s AND starts_with(metadata->>'source_file', %s)) "
            "OR metadata->>'source_file' = %s",
            (PROBE_WING, str(pdir) + "/", str(path) if path else None),
        ).fetchall()
    except Exception:  # noqa: BLE001 -- cannot see: count it as left
        return 1
    for (did,) in rows:
        try:
            status, _out = _daemon("DELETE", f"/memory/{did}", key)
            left += status != 200
        except (urllib.error.URLError, OSError, ValueError):
            left += 1
    return left


# ---- scan and redact ----


def today_shard(n: int = SHARDS) -> int:
    return dt.datetime.now(dt.timezone.utc).date().toordinal() % n


def scan(conn, passes, placeholder, shard=None, stop_at=None, progress=None, links=None):
    """Yield (table, id, wing, new_doc, new_meta, kinds, md5s) for every drawer a strong pass would change.

    ``shard`` ((k, n)) reads only the drawers whose md5(id) first byte is k mod n; None reads all. ``stop_at`` (a
    ``time.monotonic()`` value) stops at the first page boundary past it. ``progress`` (a dict) gets "rows"
    (drawers read), "stopped" (True when the budget ran out) and "complete" (True only when every table was read
    to its end)."""
    progress = {} if progress is None else progress
    progress.update(rows=0, stopped=False, complete=False)
    for table in TABLES:
        last = ""
        while True:  # keyset pages by primary key: short statements, no transaction held for the whole scan
            if stop_at is not None and time.monotonic() >= stop_at:
                progress["stopped"] = True
                return
            if shard is None:
                rows = conn.execute(
                    f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} WHERE id > %s ORDER BY id LIMIT %s",
                    (last, PAGE),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} WHERE id > %s "
                    "AND mod(get_byte(decode(md5(id), 'hex'), 0), %s) = %s ORDER BY id LIMIT %s",
                    (last, shard[1], shard[0], PAGE),
                ).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            progress["rows"] += len(rows)
            for row in rows:
                hit = _judge(table, row, passes, placeholder, links)
                if hit:
                    yield hit
    progress["complete"] = True


def _source(meta) -> str | None:
    v = meta.get("source_file") if isinstance(meta, dict) else None
    return v if isinstance(v, str) else None


def _judge(table, row, passes, placeholder, links=None):
    """A scan row (table, id, wing, new_doc, new_meta, kinds, md5s) when a strong pass would change it, else None.
    ``links`` (a set) gets the row's raw source_file when the pass changes it."""
    did, wing, doc, meta, *md5 = row
    nd, kd = strong_redact(doc or "", passes, placeholder)
    nm, km = strong_redact_value(meta, passes, placeholder)
    kinds = kd + km
    if not kinds:
        return None
    if links is not None and _source(meta) is not None and _source(meta) != _source(nm):
        links.add(_source(meta))
    return table, did, wing, nd, nm, kinds, tuple(md5)


def linked_rows(conn, found, links, passes, placeholder, stop_at=None, progress=None) -> list:
    """Rows of any table, not yet in ``found``, whose raw source_file is one a strong pass changed (``links``):
    closets and drawers link by source_file, so both sides are redacted in the same run, whatever their shards. Read
    in keyset pages within ``stop_at`` and at most LINK_ROWS_MAX rows; when either ends it early,
    progress["links_deferred"] is set (the rest are redacted by their own shards' scans)."""
    progress = {} if progress is None else progress
    progress["links_deferred"] = False
    if not links:
        return []
    seen = {(r[0], r[1]) for r in found}
    out, read = [], 0
    for table in TABLES:
        last = ""
        while True:
            if read >= LINK_ROWS_MAX or (stop_at is not None and time.monotonic() >= stop_at):
                progress["links_deferred"] = True
                return out
            rows = conn.execute(
                f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} "
                "WHERE metadata->>'source_file' = ANY(%s) AND id > %s ORDER BY id LIMIT %s",
                (sorted(links), last, min(PAGE, LINK_ROWS_MAX - read)),
            ).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            read += len(rows)
            for row in rows:
                if (table, row[0]) not in seen:
                    hit = _judge(table, row, passes, placeholder)
                    if hit:
                        out.append(hit)
    return out


def _is_probe_row(row, pdir: Path, path: Path | None = None) -> bool:
    """A scan row (table, id, wing, doc, meta, kinds, md5) the probe cleanup deletes, so it is left to that and not
    redacted: exactly probe_cleanup's predicate (in PROBE_WING under pdir, or this run's own transcript). Any other
    row, a private one or one outside the wing that an earlier run left, is redacted like any other."""
    # only the shared table: the probe cleanup deletes there, so a private row is redacted like any other
    if row[0] != "mempalace_drawers":
        return False
    meta = row[4] if isinstance(row[4], dict) else {}
    source = str(meta.get("source_file", ""))
    return (row[2] == PROBE_WING and source.startswith(str(pdir) + "/")) or (
        path is not None and source == str(path)
    )


def coverage_text(progress: dict, shard) -> str | None:
    """What this run's scan covered, in counts only; None for the whole palace read in one run."""
    rows = f"{progress.get('rows', 0):,} drawers"
    which = f"shard {shard[0] + 1} of {shard[1]}" if shard else "the whole palace"
    deferred = (
        "; linked rows past the budget or cap were left to their own shards"
        if progress.get("links_deferred")
        else ""
    )
    if progress.get("complete"):
        return (f"{which} read to its end ({rows}){deferred}" if shard else (deferred.lstrip("; ") or None))
    if progress.get("stopped"):
        return (
            f"scan stopped at its {SCAN_BUDGET_S // 60} min budget after {rows} of {which}: the rest of it was "
            "not read this run (a shard that repeats this needs more shards)"
        )
    return f"scan interrupted after {rows} of {which}"


def _receipt() -> Path:
    return state_dir("run") / "line-written"


def write_receipt(invocation: str) -> None:
    """After this invocation's line is written: its systemd $INVOCATION_ID (no other content), for ExecStopPost."""
    if invocation:
        with contextlib.suppress(OSError):
            _receipt().write_text(invocation, encoding="ascii")


def stopped_line(invocation: str, result: str, code: str, status: str) -> str | None:
    """ExecStopPost, after every run: None when this invocation wrote its line (its receipt holds this
    $INVOCATION_ID), else a fail line in systemd's own words ($SERVICE_RESULT, $EXIT_CODE, $EXIT_STATUS). Outside
    systemd (no invocation id) only a successful result counts as a written line."""
    if invocation:
        try:
            if _receipt().read_text(encoding="ascii") == invocation:
                return None
        except (OSError, ValueError):
            pass
    elif result == "success":
        return None
    safe = "".join(c for c in f"{result} {code} {status}".strip() if c.isalnum() or c in " -_")[:80]
    nxt = (
        "owner palace lane: the run outgrew TimeoutStartSec; lower PALACE_SECRETS_SCAN_BUDGET_S or raise "
        "PALACE_SECRETS_SHARDS"
        if result == "timeout"
        else "owner palace lane: read the unit's journal for why it ended"
    )
    return line(
        NAME,
        "fail",
        f"the service ended ({safe or 'no result'}) with no line from this run: scan completion not confirmed; "
        "the next run's cleanup is attempted on any probe drawers it left",
        nxt,
    )


def prune_backups(bdir: Path) -> None:
    cutoff = time.time() - BACKUP_DAYS * 86400
    # .copy: the first version's backup format, pruned the same way
    for old in list(bdir.glob("*.jsonl")) + list(bdir.glob("*.copy")):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def _backup_file(bdir: Path, name: str):
    """A new 0600 backup, never one that exists: a second one in the same second (refile writes page by page) is
    numbered -2, -3…"""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for n in itertools.count(1):
        path = bdir / f"{stamp}-{name}{f'-{n}' if n > 1 else ''}.jsonl"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        return os.fdopen(fd, "w", encoding="utf-8")


def redact_rows(conn, found, bdir: Path) -> tuple:
    """(redacted, failed): every row of ``found`` is written, or none is. ``found`` is one page (the whole scan, for
    ``--refile --since`` and the nightly check's first try, see redact_nightly) and may span tables: a split's chunks do, and one side written alone would
    leave the other looking complete.

    Every row is embedded first, outside the transaction. Then ONE transaction locks each table's rows, checks each is
    the version the scan judged, backs up exactly those rows (0600, one fsynced file per table, all of them before the
    first UPDATE) and updates them. Any failure rolls the page back and counts all of it as failed. A page rolled back
    may leave backup files with no change behind them; prune_backups takes them with the rest. An interrupt rolls back
    too and is not caught here."""
    from mempalace.backends.postgres import _embed

    if not found:
        return 0, 0
    by_table = collections.defaultdict(list)
    try:
        vectors = list(_embed([r[3] for r in found]))
        if len(vectors) != len(found):
            raise RuntimeError("the embedder returned another number of vectors")
        for row, vec in zip(found, vectors):
            by_table[row[0]].append((row, vec))
        with conn.transaction():
            locked = {}
            for table, rows in by_table.items():
                want = {r[1]: r[6] for r, _v in rows}
                locked[table] = conn.execute(
                    f"SELECT id, document, metadata::text, embedding::text, {ROW_MD5} FROM {table} "
                    "WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                    (list(want),),
                ).fetchall()
                if len(locked[table]) != len(rows) or any(tuple(lk[4:]) != want[lk[0]] for lk in locked[table]):
                    raise RuntimeError("a row changed since the scan")
            for table, rows in locked.items():
                with _backup_file(bdir, table) as f:
                    for did, doc, meta, emb, *_m in rows:
                        f.write(json.dumps({"id": did, "document": doc, "metadata": meta, "embedding": emb}) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            for table, rows in by_table.items():
                for (_t, did, _w, nd, nm, _k, _md5), vec in rows:
                    cur = conn.execute(
                        f"UPDATE {table} SET document = %s, metadata = %s::jsonb, embedding = %s::vector WHERE id = %s",
                        (nd, json.dumps(nm), "[" + ",".join(f"{x:f}" for x in vec) + "]", did),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError("update touched no row")
    except Exception as exc:  # noqa: BLE001 -- the page rolled back; counted, and named by class only
        print(f"redact_rows: {len(found)} rows not written ({exc_reason(exc)})", file=sys.stderr)
        return 0, len(found)
    return len(found), 0


def _write_units(found: list) -> list:
    """``found`` in the smallest groups that must be written together: a split's chunks (``_drawer_key``), and the rows
    linked by a source_file that holds a placeholder (a closet finds its drawers by it, so both sides change at once)."""
    owner, units = {}, {}  # key -> the unit it belongs to; unit -> its rows
    for new, hit in enumerate(found):
        source = _source(hit[4])
        keys = [_drawer_key(hit)] + ([("source", source)] if source and "[redacted" in source else [])
        joined = sorted({owner[k] for k in keys if k in owner}) or [new]
        rows = units.setdefault(joined[0], [])
        for other in joined[1:]:
            rows += units.pop(other)
            owner.update({k: joined[0] for k, u in owner.items() if u == other})
        owner.update(dict.fromkeys(keys, joined[0]))
        rows.append(hit)
    return list(units.values())


def redact_nightly(conn, found, bdir: Path) -> tuple:
    """(redacted, the rows not written): the whole scan as one page and, when that fails, each unit in a transaction of
    its own. One row that changed during the probe wait then costs its own drawer, not the night. The second try ends
    at RETRY_BUDGET_S (no unit is started past it) or with the connection; what it did not reach is not written either."""
    done, _bad = redact_rows(conn, found, bdir)
    if done or not found:
        return done, []
    units, failed = _write_units(found), []
    if len(units) == 1:
        return 0, found
    stop_at = time.monotonic() + RETRY_BUDGET_S
    for i, rows in enumerate(units):
        if time.monotonic() >= stop_at or getattr(conn, "closed", False):
            rest = [hit for unit in units[i:] for hit in unit]
            print(f"redact_nightly: {len(rest)} rows not tried again (time limit or lost connection)", file=sys.stderr)
            return done, failed + rest
        n, _bad = redact_rows(conn, rows, bdir)
        done += n
        if not n:
            failed += rows
    return done, failed


def _owed_file() -> Path:
    return state_dir("run") / OWED_NAME


def owed_lock() -> int | None:
    """An open descriptor that holds the list for this run, from its read to its last save; None when another redacting
    run holds it or it cannot be taken (said). Without it a run still reads and redacts, and never writes the list."""
    fd = None
    try:
        fd = os.open(_owed_file().with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as exc:
        print(f"{OWED_NAME}: no lock ({exc_reason(exc)}); this run will not write it", file=sys.stderr)
        if fd is not None:
            os.close(fd)
        return None


def owed_load() -> tuple:
    """({table: [ids]}, whole): the rows an earlier run found and did not write. ``whole`` is False when the file, or an
    entry of it, could not be read: what it held is then unknown, so it must not be written over. The table goes into
    SQL, so only a known one is taken."""
    owed = collections.defaultdict(list)
    try:
        entries = json.loads(_owed_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, True
    except (OSError, ValueError) as exc:
        print(f"{OWED_NAME}: not read ({exc_reason(exc)})", file=sys.stderr)
        return {}, False
    bad = 0
    for e in entries if isinstance(entries, list) else [None]:
        if isinstance(e, list) and len(e) == 2 and e[0] in TABLES and isinstance(e[1], str):
            owed[e[0]].append(e[1])
        else:
            bad += 1
    if bad:
        print(f"{OWED_NAME}: {bad} unusable entries", file=sys.stderr)
    return dict(owed), not bad


def owed_save(rows: list) -> bool:
    """Table and id of each row, nothing else, 0600, on disk before it replaces the old list; whether it was saved. A
    failure is said, and never stops the redaction. Only the holder of owed_lock calls it, so the .tmp name is its own."""
    try:
        path = _owed_file()
        tmp = path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump([[r[0], r[1]] for r in rows], f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        print(f"{OWED_NAME}: not written ({exc_reason(exc)})", file=sys.stderr)
        return False
    return True


def owed_rows(conn, found, owed: dict, passes, placeholder, links=None, stop_at=None) -> tuple:
    """(hits, unread): the owed rows that still hold a secret, read by id whatever their shard, without those in
    ``found``; and the (table, id) pairs not read by ``stop_at``."""
    seen = {(r[0], r[1]) for r in found}
    ids = [(t, i) for t, some in owed.items() for i in sorted(set(some)) if (t, i) not in seen]
    out = []
    for table in owed:
        mine = [i for t, i in ids if t == table]
        for at in range(0, len(mine), PAGE):
            if stop_at is not None and time.monotonic() >= stop_at:
                return out, ids[ids.index((table, mine[at])) :]
            rows = conn.execute(
                f"SELECT id, wing, document, metadata, {ROW_MD5} FROM {table} WHERE id = ANY(%s) ORDER BY id",
                (mine[at : at + PAGE],),
            ).fetchall()
            out += [hit for row in rows if (hit := _judge(table, row, passes, placeholder, links))]
    return out, []


def carried_text(whole: bool, unread: int, unsaved: bool) -> str | None:
    """What the hand-off between runs (OWED_NAME) lost or could not confirm; None when nothing."""
    parts = []
    if not whole:
        parts.append(f"run/{OWED_NAME} not read in full, and kept (fix or remove it): rows an earlier run left raw may be unchecked")
    if unread:
        parts.append(f"{unread} carried row(s) not read in time")
    if unsaved:
        parts.append("the ids of hits not written were not saved for the next run")
    return "; ".join(parts) or None


def entity_scan(conn, passes, placeholder, redact_on, bdir: Path) -> tuple:
    """(entities scanned, entity names a strong pass would change, renamed, failed). Renames only when redact_on,
    never deletes: a 0600 backup of each vertex's properties first, then compare-and-set on the full properties."""
    conn.execute("LOAD 'age'")
    conn.execute('SET search_path = ag_catalog, "$user", public')
    n = hit = done = bad = 0
    renames = []
    # Entity has no btree on id (only a GIN on properties): stream it once, in single-row mode (no named cursor, no
    # transaction held), rather than page it with a sort per page.
    cur = conn.cursor()
    for vid, props in cur.stream(
        'SELECT id::text, properties::text FROM mempalace_kg."Entity"'
    ):
        n += 1
        try:
            name = json.loads(props).get("name")
        except ValueError:
            continue
        if isinstance(name, str):
            new, k = strong_redact(name, passes, placeholder)
            if k:
                hit += 1
                renames.append((vid, props, new))
    if redact_on and renames:
        with _backup_file(bdir, "entity") as f:
            for vid, props, _new in renames:
                f.write(json.dumps({"id": vid, "properties": props}) + "\n")
            f.flush()
            os.fsync(f.fileno())
        for vid, props, new in renames:
            p = json.loads(props)
            p["name"] = new
            try:
                c = conn.execute(
                    'UPDATE mempalace_kg."Entity" SET properties = %s::agtype '
                    "WHERE id = %s::graphid AND properties::text = %s",
                    (json.dumps(p), vid, props),
                )
                ok = c.rowcount == 1
            except Exception:  # noqa: BLE001 -- counted as not redacted
                ok = False
            done += ok
            bad += not ok
    conn.execute("SET search_path = public")
    return n, hit, done, bad


def body() -> None:
    try:
        import psycopg
    except ImportError as exc:
        emit(
            NAME,
            line(
                NAME,
                "fail",
                f"cannot import {exc.name} (run with the palace-daemon venv)",
            ),
        )
        return
    env_file = Path(
        os.environ.get("PALACE_CHECKS_DSN_FILE") or "~/.config/palace-daemon/env"
    ).expanduser()
    dsn = read_var(env_file, "MEMPALACE_POSTGRES_DSN")
    key = read_var(env_file, "PALACE_API_KEY")
    if not dsn or not key:
        emit(
            NAME,
            line(
                NAME,
                "fail",
                "no DSN or API key in the daemon env file",
                "owner palace lane",
            ),
        )
        return
    redact_on = os.environ.get("PALACE_SECRETS_REDACT") == "1"
    pdir, bdir = state_dir("probe"), state_dir("backup")
    prune_backups(bdir)
    hits = collections.Counter()
    redacted = failed = scanned = ents = ent_hits = leftovers = 0
    error = None
    passes = placeholder = None
    verdict = ("not measured", "the check stopped first")
    conn = None
    path = None
    progress: dict = {}
    lock, whole, unread = None, True, []
    owing, saved = [], False  # this run's hits not written yet, and whether a list on disk holds them
    shard = (today_shard(), SHARDS) if SHARDS > 1 else None
    try:
        passes, placeholder = strong_passes()
        fakes, path, early = probe_start(key, pdir)
        deadline = time.time() + PROBE_WAIT_S
        conn = psycopg.connect(dsn, connect_timeout=20, autocommit=True)
        conn.execute(
            "SET statement_timeout = '120s'"
        )  # per statement; the scan is many short pages
        links: set = set()
        stop_at = time.monotonic() + SCAN_BUDGET_S
        found = list(scan(conn, passes, placeholder, shard, stop_at, progress, links))
        if redact_on:
            lock = owed_lock()
        owed, whole = owed_load()
        late = max(stop_at, time.monotonic() + LATE_READ_S)
        carried, unread = owed_rows(conn, found, owed, passes, placeholder, links, late)
        # carried rows first, those the scan found again too: a second try that runs out of time has reached them
        found = carried + sorted(found, key=lambda r: r[1] not in owed.get(r[0], ()))
        late = max(stop_at, time.monotonic() + LATE_READ_S)
        found += linked_rows(conn, found, links, passes, placeholder, late, progress)
        scanned = progress["rows"]
        for _t, _d, wing, _nd, _nm, kinds, _m in found:
            for kind, k in kinds.items():
                hits[(wing, kind)] += k
        # probe rows are deleted in the cleanup below, never redacted
        mine = [r for r in found if not _is_probe_row(r, pdir, path)]
        may_save = lock is not None and whole
        if redact_on:  # owed from here on: a run stopped in the probe wait or the write leaves them to the next
            owing = mine
            saved = may_save and owed_save(mine + unread)
        # Judge the probe BEFORE any redaction: redacting its raw drawers first
        # would repair the very control it measures.
        verdict = early or probe_wait(conn, path, fakes, placeholder, deadline)
        if verdict[0] == "ok":
            verdict = ("ok", lane_text(*queue_status(key)))
        ents, ent_hits, e_done, e_bad = entity_scan(
            conn, passes, placeholder, redact_on, bdir
        )
        if redact_on and mine:
            redacted, owing = redact_nightly(conn, mine, bdir)
            failed = len(owing)
            saved = (may_save and owed_save(owing + unread)) or saved
        redacted, failed = redacted + e_done, failed + e_bad
    except Exception as exc:  # noqa: BLE001 -- a check reports, it never raises
        error = exc_reason(exc)
    finally:
        if lock is not None:
            os.close(lock)
        leftovers = probe_files_cleanup(pdir)  # files first: needs no database
        if conn is not None:
            with contextlib.suppress(Exception):  # a broken connection may not close cleanly
                conn.close()
        try:  # a fresh connection: the scan's may be the one that broke
            with psycopg.connect(
                dsn, connect_timeout=20, autocommit=True, options="-c statement_timeout=30000"
            ) as fresh:
                leftovers += probe_cleanup(fresh, key, pdir, path)
        except Exception:  # noqa: BLE001 -- cannot look: count it as left
            leftovers += 1
    emit(
        NAME,
        assess(
            hits,
            redacted,
            failed,
            scanned,
            ents,
            ent_hits,
            verdict,
            redact_on,
            error,
            leftovers,
            passes,
            placeholder,
            coverage_text(progress, shard),
            not progress.get("complete") or bool(progress.get("links_deferred")),
            carried_text(whole, len(unread), bool(owing) and not saved),
        ),
    )


USAGE = """\
usage: palace_secrets.py                 the nightly check (miner probe, today's shard scan, redact if
                                         PALACE_SECRETS_REDACT=1); writes one CHECK line
       palace_secrets.py --refile ...    re-file a window of drawers (--refile --help for its arguments)
       palace_secrets.py --stopped       ExecStopPost: a fail line if this invocation wrote none
       palace_secrets.py --help | -h     this text
"""


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    invocation = os.environ.get("INVOCATION_ID", "")
    if argv[:1] == ["--refile"]:  # a lane's re-file of a window, never the nightly check (Flow da26f153)
        return refile_main(argv[1:])
    # Flow 31d7d1dc: anything else this file does not know is refused before the check can start; --help ran the
    # full nightly check by hand on 2026-12-27 07:44, since only --refile and --stopped were branched on.
    if argv in (["--help"], ["-h"]):
        sys.stdout.write(USAGE)
        return 0
    if argv and argv != ["--stopped"]:
        bad = next((a for a in argv if a != "--stopped"), argv[-1])
        sys.stderr.write(f"palace_secrets.py: unknown argument {bad!r}\n{USAGE}")
        return 2
    if argv == ["--stopped"]:  # ExecStopPost: did this invocation write its line?
        text = stopped_line(
            invocation, *(os.environ.get(v, "") for v in ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS"))
        )
        if text:
            emit(NAME, text)
        return 0
    rc = run(NAME, body)  # writes exactly one line: the check's, or its own fail line
    write_receipt(invocation)
    return rc


if __name__ == "__main__":
    sys.exit(main())
