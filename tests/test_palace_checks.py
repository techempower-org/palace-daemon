"""The palace lane's checks (scripts/checks): one line each, judged from fictional fixtures."""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"check_{name}", CHECKS / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


checklib = _load("checklib")
dream = _load("dream_night")
secrets = _load("secret_drawers")
gs = _load("gs_auth")
needles = _load("redact_needles")
psec = _load("palace_secrets")
pclass = _load("palace_secrets_classify")
pgt = _load("pg_timeouts")
pgi = _load("pg_idle_backends")
pbk = _load("palace_backup")
pvac = _load("palace_vacuum")
udrift = _load("unit_drift")
drest = _load("daemon_restarts")

rss = _load("rss_step")

NOW = dt.datetime(2026, 11, 15, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=-8)))
SHAPE = r"^CHECK [a-z-]+ (ok|warn|fail) · .+ · .+$"


def _night(day, hours_ago, con):
    made = (NOW - dt.timedelta(hours=hours_ago)).isoformat(timespec="seconds")
    return {
        "day": day,
        "generated_at": made,
        "run": {"steps": {"contradictions": con}},
        "proposals": [{}] * 3,
    }


OFF = {
    "pairs": 60,
    "judged": 0,
    "error": None,
    "skipped": True,
    "judge": "off",
    "waiting": 60,
    "cached": 0,
}
GOOD = {
    "pairs": 60,
    "judged": 0,
    "error": None,
    "cached": 60,
    "verdicts": {"unrelated": 60},
}
RAN = {
    "LoadState": "loaded",
    "Result": "success",
    "ExecMainStatus": "0",
    "ExecMainExitTimestamp": "Sun 2026-11-15 03:31:40 PST",
}


def _host(
    required=True,
    events=(),
    bwfix=1,
    active="active",
    tokenconf=True,
    journal=True,
    now=10_000.0,
):
    return {
        "active": active,
        "status": {"auth": {"required": required}},
        "events": list(events),
        "bwfix": bwfix,
        "tokenconf": tokenconf,
        "journal": journal,
        "now": now,
    }


class PalaceChecks(unittest.TestCase):
    """Run by unittest (as CI does) and by pytest."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="palace-checks-test."))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def env(self, **values):
        return mock.patch.dict(os.environ, values)

    def stdout(self, fn):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert fn() in (0, None)
        return buf.getvalue()

    # --- checklib

    def test_a_line_has_the_fixed_shape_and_refuses_an_unknown_state(self):
        import re

        text = checklib.line("x-y", "warn", "3 things at 09:00")
        assert re.match(SHAPE, text)
        with self.assertRaises(ValueError):
            checklib.line("x", "bad", "f")
        with self.env(PALACE_CHECKS_DIR=str(self.tmp / "c")):
            checklib.emit("x-y", text)
        assert (self.tmp / "c" / "x-y.line").read_text() == text + "\n"

    # --- dream-night

    def test_dream_ok_when_the_night_published_and_the_judge_answered(self):
        out = dream.assess([_night("2026-11-15", 5, GOOD)], RAN, NOW)
        assert (
            out.startswith("CHECK palace-dream-night ok")
            and "exit 0" in out
            and "60 cached" in out
        )

    def test_dream_fails_when_nothing_was_published_or_the_night_is_stale(self):
        assert dream.assess([], RAN, NOW).startswith("CHECK palace-dream-night fail")
        stale = dream.assess([_night("2026-11-13", 30, GOOD)], RAN, NOW)
        assert (
            stale.startswith("CHECK palace-dream-night fail") and "older than" in stale
        )

    def test_dream_warns_on_a_bad_exit_or_a_judge_error(self):
        bad = dream.assess(
            [_night("2026-11-15", 5, GOOD)], {**RAN, "ExecMainStatus": "3"}, NOW
        )
        assert (
            bad.startswith("CHECK palace-dream-night warn")
            and "exit 3" in bad
            and "last run" in bad
        )
        err = dream.assess(
            [_night("2026-11-15", 5, {**GOOD, "error": "TimeoutError: busy"})], RAN, NOW
        )
        assert err.startswith("CHECK palace-dream-night warn") and "judge error" in err

    def test_dream_warns_when_the_timer_start_was_skipped_after_the_newest_night(self):
        # 2026-11-16 and 11-17: the unit's ExecCondition (a MemAvailable floor) skipped the
        # 03:30 start. A skip leaves no exit timestamp, so the line read "ok ... no run since
        # boot" for a day and only failed once the night went stale.
        skip = {
            "LoadState": "loaded",
            "Result": "exec-condition",
            "ExecMainStatus": "0",
            "ExecMainExitTimestamp": "",
            "ConditionTimestamp": f"@{int((NOW - dt.timedelta(hours=5)).timestamp())}",
        }
        out = dream.assess([_night("2026-11-14", 25, GOOD)], skip, NOW)
        assert out.startswith("CHECK palace-dream-night warn"), out
        assert (
            "skipped by its start condition" in out and "no run since boot" not in out
        )
        # a night published by hand after the skip: ok, and the line still names the skip
        later = dream.assess([_night("2026-11-15", 1, GOOD)], skip, NOW)
        assert later.startswith("CHECK palace-dream-night ok"), later
        assert "skipped by its start condition" in later

    def test_dream_skip_edges_from_review(self):
        # the live 11-17 systemctl show --timestamp=unix output after the skip
        live = dream.unit_result(
            "LoadState=loaded\nResult=exec-condition\nExecMainStatus=0\n"
            "ExecMainExitTimestamp=\nConditionTimestamp=@1794915039\n"
            "InactiveEnterTimestamp=@1794915039\n"
        )
        assert dream.skipped_at(live) == dt.datetime(
            2026, 11, 17, 11, 30, 39, tzinfo=dt.timezone.utc
        )
        at = (NOW - dt.timedelta(hours=5)).replace(microsecond=0)
        stamp = f"@{int(at.timestamp())}"
        base = {
            "LoadState": "loaded",
            "Result": "exec-condition",
            "ExecMainStatus": "0",
        }
        # an exit timestamp kept from an earlier run, and a night published after the skip: ok
        kept = {**base, "ExecMainExitTimestamp": "@1", "ConditionTimestamp": stamp}
        ok = dream.assess([_night("2026-11-15", 1, GOOD)], kept, NOW)
        assert ok.startswith("CHECK palace-dream-night ok"), ok
        # a night published at the very second of the skip is not newer: warn
        same = dream.assess([_night("2026-11-15", 5, GOOD)], kept, NOW)
        assert same.startswith("CHECK palace-dream-night warn"), same
        # ConditionTimestamp empty: InactiveEnterTimestamp is used
        inactive = {
            **base,
            "ExecMainExitTimestamp": "",
            "ConditionTimestamp": "",
            "InactiveEnterTimestamp": stamp,
        }
        assert dream.skipped_at(inactive) == at.astimezone(dt.timezone.utc)
        # an out-of-range ConditionTimestamp falls back too
        huge = {**inactive, "ConditionTimestamp": "@999999999999"}
        assert dream.skipped_at(huge) == at.astimezone(dt.timezone.utc)
        # a skip with no readable time: warn, never ok
        untimed = {**base, "ExecMainExitTimestamp": "", "ConditionTimestamp": "n/a"}
        out = dream.assess([_night("2026-11-15", 1, GOOD)], untimed, NOW)
        assert out.startswith("CHECK palace-dream-night warn"), out
        assert "time unreadable" in out

    def test_dream_still_says_no_run_since_boot_when_the_unit_never_started(self):
        never = {
            "LoadState": "loaded",
            "Result": "success",
            "ExecMainStatus": "0",
            "ExecMainExitTimestamp": "",
            "ConditionTimestamp": "",
        }
        out = dream.assess([_night("2026-11-15", 5, GOOD)], never, NOW)
        assert (
            out.startswith("CHECK palace-dream-night ok") and "no run since boot" in out
        )

    def test_dream_warns_only_after_three_nights_with_the_judge_off(self):
        two = [
            _night("2026-11-15", 5, OFF),
            _night("2026-11-14", 29, OFF),
            _night("2026-11-13", 53, GOOD),
        ]
        assert dream.assess(two, RAN, NOW).startswith("CHECK palace-dream-night ok")
        three = [
            _night("2026-11-15", 5, OFF),
            _night("2026-11-14", 29, OFF),
            _night("2026-11-13", 53, OFF),
        ]
        out = dream.assess(three, RAN, NOW)
        assert (
            out.startswith("CHECK palace-dream-night warn")
            and "judge off 3 nights" in out
        )

    def _swept(self, sweep):
        night = _night("2026-11-15", 5, GOOD)
        night["run"]["steps"]["kg_delete_sweep"] = sweep
        return dream.assess([night], RAN, NOW)

    def test_dream_warns_when_the_sweep_skipped_with_delete_through_on(self):
        # 11-17 to 12-12: "no MEMPALACE_POSTGRES_DSN" every night while the line read ok.
        out = self._swept({"skipped": "no MEMPALACE_POSTGRES_DSN"})
        assert out.startswith("CHECK palace-dream-night warn"), out
        assert "sweep skipped (no DSN)" in out and "kg_delete_sweep" in out
        for why in ("no AGE graph", "graph probe failed", "another sweep is running"):
            assert self._swept({"skipped": why}).startswith(
                "CHECK palace-dream-night warn"
            ), why
        odd = self._swept({"skipped": "postgresql://u:pw@h/db refused"})
        assert "an unknown reason" in odd and "pw@" not in odd

    def test_dream_sweep_ok_when_it_ran_or_its_switch_is_off(self):
        ran = self._swept({"batches": 3, "removed": 1490, "left": 297714, "seconds": []})
        assert ran.startswith("CHECK palace-dream-night ok"), ran
        assert "sweep 1490 removed, 297714 left" in ran
        off = self._swept({"skipped": "MEMPALACE_KG_DELETETHROUGH is off"})
        assert off.startswith("CHECK palace-dream-night ok") and "sweep switch off" in off
        # a night from before the sweep existed has no step: the line is unchanged
        assert "sweep" not in dream.assess([_night("2026-11-15", 5, GOOD)], RAN, NOW)

    def test_dream_warns_on_a_sweep_error_named_by_type_only(self):
        err = self._swept({"error": "UndefinedTable"})
        assert err.startswith("CHECK palace-dream-night warn") and "(UndefinedTable)" in err
        text = self._swept({"error": "relation x: password=hunter2"})
        assert "an error" in text and "hunter2" not in text
        both = dream.assess(
            [
                {
                    **_night("2026-11-15", 5, {**GOOD, "error": "TimeoutError: x"}),
                }
            ],
            RAN,
            NOW,
        )
        assert "judge error" in both

    def test_dream_reads_only_day_files_newest_first(self):
        for day in ("2026-11-13", "2026-11-15", "2026-11-14"):
            (self.tmp / f"{day}.json").write_text(json.dumps({"day": day}))
        (self.tmp / "latest.json").write_text("{}")
        (self.tmp / "2026-11-16.json").write_text("{broken")
        nights = dream.read_nights(self.tmp)
        assert nights[0] is dream.UNREADABLE  # the corrupt newest is kept, not skipped
        assert [n["day"] for n in nights[1:]] == ["2026-11-15", "2026-11-14"]
        out = dream.assess(nights, RAN, NOW)
        assert out.startswith(
            "CHECK palace-dream-night fail · the newest published night is unreadable"
        )

    # --- secret-drawers

    def test_a_hash_is_new_only_when_its_first_drawer_anywhere_is_in_the_window(self):
        since = dt.datetime(2026, 11, 14, 9, 0, tzinfo=dt.timezone.utc)
        rows = [
            ("aws", "aaaa0000", "w1", "2026-11-14T10:00:00Z"),  # new
            (
                "aws",
                "aaaa0000",
                "w2",
                "2026-11-14T11:00:00Z",
            ),  # same secret, a second wing
            ("jwt", "bbbb1111", "w1", "2026-11-14T10:00:00Z"),  # seen again today ...
            (
                "jwt",
                "bbbb1111",
                "w3",
                "2026-10-01T10:00:00Z",
            ),  # ... but first held in October
        ]
        assert secrets.new_secrets(rows, since) == [("aws", ["w1", "w2"])]

    def test_raw_text_after_the_rules_loaded_fails_and_older_is_a_sweep_candidate(self):
        loaded = dt.datetime(2026, 11, 14, 16, 0, tzinfo=dt.timezone.utc)

        def redact(doc):
            return doc.replace("SECRET", "[redacted litellm sha256:00000000]")

        rows = [
            ("w1", "2026-11-14T17:00:00Z", "a SECRET here"),
            ("w2", "2026-11-14T15:00:00Z", "an older SECRET"),
            (
                "w3",
                "2026-11-14T18:00:00Z",
                "[redacted assignment] and [redacted code], clean",
            ),
        ]
        raw, older, unhashed, n = secrets.scan_window(rows, redact, loaded)
        assert raw == {("w1", "litellm"): 1} and older == {("w2", "litellm"): 1}
        assert unhashed == 2 and n == 3


    def test_a_multi_word_redaction_kind_is_reported_by_name_not_as_unknown(self):
        """Flow a5797eb0: "[redacted vault listed]" was counted as kind "unknown"."""
        loaded = dt.datetime(2026, 11, 14, 16, 0, tzinfo=dt.timezone.utc)

        def redact(doc):
            return doc.replace("SECRET", "[redacted vault listed]")

        rows = [
            ("w1", "2026-11-14T17:00:00Z", "a SECRET here"),
            ("w2", "2026-11-14T18:00:00Z", "an earlier [redacted vault listed], clean now"),
        ]
        raw, older, unhashed, n = secrets.scan_window(rows, redact, loaded)
        assert raw == {("w1", "vault listed"): 1} and older == {}
        assert unhashed == 1 and n == 2

    def test_multi_word_kinds_match_hashed_and_unhashed_and_in_the_sql_pattern(self):
        text = "a [redacted vault listed] b [redacted vault listed sha256:0123abcd] c [redacted aws sha256:89abcdef]"
        assert secrets.PLACEHOLDER.findall(text) == ["vault listed", "vault listed", "aws"]
        # The SQL pattern runs in postgres (ARE); the same expression read by Python's re:
        assert re.findall(secrets.HASHED_SQL, text) == [("vault listed", "0123abcd"), ("aws", "89abcdef")]
        assert secrets.PLACEHOLDER.findall("[redacted Vault]") == []  # kinds stay lowercase words

    def test_a_multi_word_kind_is_ignored_with_underscores(self):
        assert secrets.ignored("vault_listed:0123abcd aws:89abcdef Vault_x:0123abcd") == {
            ("vault listed", "0123abcd"),
            ("aws", "89abcdef"),
        }

    # --- secret-drawers: metadata (Flow b91a60ee, 2026-12-13: 94 diary drawers held raw runs in
    # aaak_source, the verbatim copy of the line, while the document was clean; the check read only
    # the document). Stub redactors here; the production redactor and body() are below.

    @staticmethod
    def _stub(doc):
        return doc.replace("SECRET", "[redacted litellm sha256:00000000]")

    def test_a_secret_planted_in_text_copy_metadata_goes_red(self):
        loaded = dt.datetime(2026, 11, 14, 16, 0, tzinfo=dt.timezone.utc)
        meta = {
            "aaak_source": "the line with a SECRET in it",
            "entities": ["GitHub", "SECRET"],  # a list is walked too
            "filed_at": "2026-11-14T17:00:00Z",
        }
        rows = [
            ("w1", "2026-11-14T17:00:00Z", "clean decoded prose", meta),
            ("w2", "2026-11-14T17:00:00Z", "clean", json.dumps(meta)),  # JSON text
            ("w3", "2026-11-14T15:00:00Z", "clean", meta),  # before the rules loaded
        ]
        raw, older, _u, n = secrets.scan_window(rows, self._stub, loaded)
        assert raw == {
            ("w1", "aaak_source.litellm"): 1,
            ("w1", "entities.litellm"): 1,
            ("w2", "aaak_source.litellm"): 1,
            ("w2", "entities.litellm"): 1,
        }
        assert older == {("w3", "aaak_source.litellm"): 1, ("w3", "entities.litellm"): 1}
        assert n == 3
        out = secrets.assess([], raw, older, 0, n, NOW)
        assert out.startswith("CHECK palace-secret-drawers fail")
        assert "aaak_source.litellm" in out and "SECRET" not in out

    def test_a_field_name_from_the_data_never_reaches_the_line(self):
        """xreview r1 and r2 of #386: a key is the writer's text, can itself be secret-shaped, and is
        scanned (values clean here, so only the keys can go red), but never printed."""
        key = "sk-live-SECRET" + "Ab3" * 10
        meta = {key: "clean", "aaak_source": {key: ["clean"]}}
        raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "", meta)], self._stub, None)[0]
        assert raw == {("w1", "other_metadata.litellm"): 2}
        out = secrets.assess([], raw, {}, 0, 1, NOW)
        assert key not in out and "Ab3Ab3" not in out and "other_metadata.litellm" in out

    def test_the_production_redactor_finds_a_fake_key_used_as_a_metadata_key(self):
        redact = self._production_redact()
        fake = psec.make_fakes()["aws"]
        for meta in ({fake: "clean"}, {"entities": {"x": {fake: 1}}}):
            raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "", meta)], redact, None)[0]
            assert raw == {("w1", "other_metadata.aws"): 1}, meta

    def test_a_change_with_no_new_placeholder_is_unknown_not_a_miss(self):
        def strip(doc):
            return doc.replace("SECRET", "")

        rows = [("w1", "2026-11-14T17:00:00Z", "clean", {"aaak_source": "x SECRET"})]
        assert secrets.scan_window(rows, strip, None)[0] == {("w1", "aaak_source.unknown"): 1}

    def test_metadata_that_is_not_json_is_scanned_as_text(self):
        rows = [("w1", "2026-11-14T17:00:00Z", "clean", "{not json: a SECRET")]
        assert secrets.scan_window(rows, self._stub, None)[0] == {
            ("w1", "other_metadata.litellm"): 1
        }

    def test_a_metadata_walk_cut_short_is_reported_never_clean(self):
        deep = "SECRET"
        for _ in range(secrets._META_DEPTH + 2):
            deep = [deep]
        rows = [
            ("w1", "2026-11-14T17:00:00Z", "clean", {"deep": deep}),
            ("w2", "2026-11-14T17:00:00Z", "clean", {"many": ["x"] * (secrets._META_NODES + 5)}),
            # numbers and empty containers spend the budget too (xreview r2 of #386)
            ("w3", "2026-11-14T17:00:00Z", "clean", {"many": [0] * (secrets._META_NODES + 5)}),
            ("w4", "2026-11-14T17:00:00Z", "clean", {"many": [[]] * (secrets._META_NODES + 5)}),
            ("w5", "2026-11-14T17:00:00Z", "clean", "x" * (secrets._META_TEXT_MAX + 1)),
        ]
        raw = secrets.scan_window(rows, self._stub, None)[0]
        assert raw == {(f"w{i}", secrets.UNSCANNED): 1 for i in range(1, 6)}

    def test_a_wide_container_is_walked_with_bounded_work(self):
        import time

        wide = {"many": list(range(2_000_000))}
        t0 = time.perf_counter()
        leaves, complete = secrets._meta_leaves(wide)
        assert not complete and time.perf_counter() - t0 < 1.0

    def test_an_unscanned_drawer_is_a_warning_of_its_own_not_a_raw_run(self):
        out = secrets.assess([], {("w1", secrets.UNSCANNED): 2}, {}, 0, 5, NOW)
        assert out.startswith("CHECK palace-secret-drawers warn")
        assert "raw secret-shaped" not in out and "skipped redaction" not in out
        assert "2 drawer(s) whose metadata was too deep or too large" in out
        both = secrets.assess([], {("w1", secrets.UNSCANNED): 1, ("w2", "aws"): 1}, {}, 0, 5, NOW)
        assert both.startswith("CHECK palace-secret-drawers fail") and "1 raw" in both

    def test_the_walk_itself_exempts_no_field(self):
        # what a write keeps is the write path's to say: test_secret_drawers_judges_metadata_like_writes.py
        meta = {
            "source_file": "/home/x/.claude/projects/-home-x-Projects-y/SECRET.jsonl",
            "topic": "a SECRET topic",
            "chunk_index": 7,  # a number is never text
        }
        raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "", meta)], self._stub, None)[0]
        assert raw == {("w1", "other_metadata.litellm"): 2}

    def _production_redact(self):
        try:
            from mempalace.redact import redact
        except ImportError:
            self.skipTest("mempalace not importable")
        return redact

    def test_the_production_redactor_finds_a_fake_key_in_metadata(self):
        redact = self._production_redact()
        fakes = psec.make_fakes()
        meta = {"aaak_source": f"key {fakes['aws']} here", "entities": f"GitHub;{fakes['github']}"}
        raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "clean", meta)], redact, None)[0]
        assert raw == {("w1", "aaak_source.aws"): 1, ("w1", "entities.github"): 1}

    # --- secret-drawers: a secret across a chunk boundary (techempower-org/mempalace#667). A split drawer's
    # rows were each redacted alone, so a secret cut in two was stored; only the joined boundary shows it.

    @staticmethod
    def _chunks(parent, wing, stamp, docs, start=0):
        """Split-drawer query rows for one parent: (parent, index, wing, filed_at, document)."""
        return [(parent, start + i, wing, stamp, d) for i, d in enumerate(docs)]

    @staticmethod
    def _scan(rows, redact=None, loaded=None):
        raw, older = collections.Counter(), collections.Counter()
        out = secrets.scan_split_drawers(rows, redact or PalaceChecks._stub, loaded, raw, older)
        return out, raw, older

    LOADED = dt.datetime(2026, 11, 14, 16, 0, tzinfo=dt.timezone.utc)

    def test_a_secret_across_a_chunk_boundary_goes_red_where_the_row_scan_is_blind(self):
        docs = ["clean text then SEC", "RET and more clean text"]
        rows = [("w1", "2026-11-14T17:00:00Z", d) for d in docs]
        assert secrets.scan_window(rows, self._stub, self.LOADED)[:2] == ({}, {}), "the row scan must be blind"
        split, raw, older = self._scan(self._chunks("p1", "w1", "2026-11-14T17:00:00Z", docs), loaded=self.LOADED)
        assert split[:2] == (1, 1) and raw == {("w1", "straddle.litellm"): 1} and older == {}
        out = secrets.assess([], raw, older, 0, 2, NOW, split)
        assert out.startswith("CHECK palace-secret-drawers fail")
        assert "straddle.litellm" in out and "1 split drawers joined (1 chunk boundaries" in out
        assert "SEC" not in out

    def test_an_older_straddle_has_its_own_words(self):
        split, raw, older = self._scan(
            self._chunks("p1", "w2", "2026-11-14T15:00:00Z", ["a SEC", "RET b"]), loaded=self.LOADED
        )
        assert raw == {} and older == {("w2", "straddle.litellm"): 1}
        out = secrets.assess([], raw, older, 0, 0, NOW, split)
        assert out.startswith("CHECK palace-secret-drawers warn")
        assert "1 secret run(s) cut in two by a chunk split in drawers filed before the rules loaded" in out
        assert "rule added since" not in out, "an older straddle is not a rule added since"
        assert "redact the split drawers whole" in out

    def test_the_latest_chunk_dates_the_drawer(self):
        """Mixed stamps: one chunk before the rules loaded and one after is new (raw)."""
        rows = [("p1", 0, "w1", "2026-11-14T15:00:00Z", "a SEC"), ("p1", 1, "w1", "2026-11-14T17:00:00Z", "RET b")]
        _s, raw, older = self._scan(rows, loaded=self.LOADED)
        assert raw == {("w1", "straddle.litellm"): 1} and older == {}

    def test_a_drawer_filed_exactly_when_the_rules_loaded_is_new(self):
        _s, raw, older = self._scan(
            self._chunks("p1", "w1", "2026-11-14T16:00:00Z", ["a SEC", "RET b"]), loaded=self.LOADED
        )
        assert raw == {("w1", "straddle.litellm"): 1} and older == {}

    def test_a_chunk_with_no_readable_stamp_dates_the_drawer_as_new(self):
        for missing in (None, "", "not a date"):
            rows = [("p1", 0, "w1", "2026-11-14T15:00:00Z", "a SEC"), ("p1", 1, "w1", missing, "RET b")]
            _s, raw, older = self._scan(rows, loaded=self.LOADED)
            assert raw == {("w1", "straddle.litellm"): 1} and older == {}, missing

    def test_a_secret_across_three_chunks(self):
        """The middle chunk lies wholly inside the secret: no pair of neighbours holds it whole."""
        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["a SE", "CR", "ET b"]))
        assert split[:2] == (1, 2) and raw == {("w1", "straddle.litellm"): 1}

    def test_a_needle_longer_than_any_fixed_window(self):
        needle = "N" * 400

        def redact(doc):
            return doc.replace(needle, "[redacted vault listed sha256:00000000]")

        docs = ["lead text " + needle[:250], needle[250:] + " tail text"]
        assert all(redact(d) == d for d in docs)
        _s, raw, _o = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert raw == {("w1", "straddle.vault listed"): 1}

    def test_a_join_that_merges_a_match_already_in_a_chunk_still_counts(self):
        """Joining extends a run one chunk already redacted, with no new placeholder (the count even drops):
        the whole's placeholder covers text the second chunk left raw, so it is a straddle of its kind."""
        import re as _re

        def redact(doc):
            return _re.sub(r"X{6,}", "[redacted litellm sha256:00000000]", doc)

        docs = ["clean then XXXXXXX", "XXXX and clean"]
        assert redact(docs[0]) != docs[0] and redact(docs[1]) == docs[1]
        _s, raw, _o = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert raw == {("w1", "straddle.litellm"): 1}

    def test_a_chunk_that_alone_matches_more_than_the_whole_is_no_straddle(self):
        """A long run cut mid-way: its second fragment alone starts like a token and is redacted, the whole run is
        not. Nothing is left raw that the whole hides, so this leaks nothing; a repair that re-splits a drawer can
        leave chunks like this, and the line must not stay red over them."""
        import re as _re

        def redact(doc):
            doc = _re.sub(r"^TOKENISH\w*", "[redacted tok sha256:00000000]", doc)
            return doc.replace("SECRET", "[redacted aws sha256:00000000]")

        # a whole secret inside the first chunk makes the whole change too, so the full comparison runs
        docs = ["a SECRET whole, clean prefix runrunrun", "TOKENISHtail and more"]
        assert redact(docs[1]) != docs[1] and "TOKENISH" in redact("".join(docs))
        split, raw, older = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert split[:2] == (1, 1) and raw == {} and older == {}

    def test_a_drawer_whose_whole_redacts_to_itself_is_never_a_straddle(self):
        calls = []

        def redact(doc):
            calls.append(doc)
            return doc

        docs = ["one", "two", "three"]
        _split, raw, _o = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert raw == {} and calls == ["onetwothree"]  # the chunks need no redaction of their own

    def test_a_straddle_beside_a_chunk_only_match_still_counts(self):
        import re as _re

        def redact(doc):
            doc = _re.sub(r"^TOKENISH\w*", "[redacted tok sha256:00000000]", doc)
            return doc.replace("SECRET", "[redacted aws sha256:00000000]")

        docs = ["a SEC", "RET b runrun", "TOKENISHtail end"]
        _s, raw, _o = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert raw == {("w1", "straddle.aws"): 1}

    def test_a_hit_inside_one_chunk_is_that_rows_own(self):
        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["a SECRET whole here", "and clean", "rest"]))
        assert split[:2] == (1, 2) and raw == {}

    def test_a_split_secret_beside_a_whole_one_counts_once(self):
        _s, raw, _o = self._scan(self._chunks("p1", "w1", None, ["x SECRET then SEC", "RET y"]))
        assert raw == {("w1", "straddle.litellm"): 1}

    def test_chunks_of_one_drawer_in_both_tables_are_joined(self):
        """2 drawers had chunks in both tables (12-19): one stream ordered by parent then index joins them."""
        rows = sorted(
            [("p1", 0, "w1", None, "a SEC"), ("p1", 1, "w1", None, "RET b"), ("p0", 0, "w1", None, "x")],
            key=lambda r: (r[0], r[1]),
        )
        split, raw, _o = self._scan(rows)
        assert split[:2] == (1, 1) and raw == {("w1", "straddle.litellm"): 1}

    def test_the_last_chunk_of_one_drawer_is_never_joined_to_the_next_drawer(self):
        rows = self._chunks("p1", "w1", None, ["x", "a SEC"]) + self._chunks("p2", "w1", None, ["RET b", "y"])
        split, raw, _o = self._scan(rows)
        assert split[:2] == (2, 2) and raw == {}

    def test_bad_indices_are_counted_not_raised(self):
        """Two rows of one drawer with no usable index: no TypeError; the drawer is counted as not joined."""
        rows = [("p1", None, "w1", None, "a SEC"), ("p1", None, "w1", None, "RET b"), ("p2", 0, "w1", None, "c"),
                ("p2", 0, "w1", None, "d"), ("p2b", 0, "w1", None, "e"), ("p2b", None, "w1", None, "f"),
                ("p2b", 1, "w1", None, "g"), ("p3", 0, "w1", None, "a SEC"), ("p3", 1, "w1", None, "RET")]
        split, raw, _o = self._scan(rows)
        assert split[0] == 1 and split[2] == {"bad_index": 4}
        assert raw == {("w1", "straddle.litellm"): 1}, "a later drawer is still scanned"
        out = secrets.assess([], {}, {}, 0, 0, NOW, (0, 0, split[2]))
        assert out.startswith("CHECK palace-secret-drawers warn")
        assert "4 chunk boundaries not joined, so split-drawer coverage is incomplete (bad_index 4)" in out

    def test_a_gap_is_counted_and_the_runs_either_side_are_joined(self):
        rows = [("p1", 0, "w1", None, "a SEC"), ("p1", 1, "w1", None, "RET b"), ("p1", 3, "w1", None, "c SEC"),
                ("p1", 4, "w1", None, "RET d")]
        split, raw, _o = self._scan(rows)
        assert split == (1, 2, {"gap": 1}) and raw == {("w1", "straddle.litellm"): 2}

    def test_a_drawer_over_the_cap_is_counted_not_joined(self):
        old = secrets.SPLIT_MAX_CHARS
        secrets.SPLIT_MAX_CHARS = 8
        try:
            split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["a SEC", "RET b"]))
        finally:
            secrets.SPLIT_MAX_CHARS = old
        assert split == (0, 0, {"too_big": 1}) and raw == {}

    def test_past_the_deadline_drawers_are_counted_not_joined(self):
        import time as _time

        rows = self._chunks("p1", "w1", None, ["a SEC", "RET b"]) + self._chunks("p2", "w1", None, ["x", "y", "z"])
        raw, older = collections.Counter(), collections.Counter()
        class Stream:
            """Held by the test, so only an explicit close() closes it (a dropped generator closes itself)."""

            def __init__(self):
                self.it, self.read, self.closed = iter(rows), 0, False

            def __iter__(self):
                return self

            def __next__(self):
                self.read += 1
                return next(self.it)

            def close(self):
                self.closed = True

        stream = Stream()
        split = secrets.scan_split_drawers(stream, self._stub, None, raw, older, deadline=_time.monotonic() - 1)
        # the deadline is seen on the first row (xreview r3: the first row is checked too), so the stream is
        # closed there, not read to its end, and the split drawers are said unread (xreview r2: every row)
        assert split == (0, 0, {secrets.SPLIT_UNREAD: 1}) and raw == {}
        assert stream.closed and stream.read == 1
        out = secrets.assess([], raw, older, 0, 0, NOW, split)
        assert out.startswith("CHECK palace-secret-drawers warn") and "unread at the deadline" in out

    def test_the_deadline_is_checked_between_runs_of_one_drawer(self):
        import time as _time

        calls = []

        def redact(doc):
            calls.append(doc)
            return doc

        rows = self._chunks("p1", "w1", None, ["a", "b"]) + self._chunks("p1", "w1", None, ["c", "d"], start=3)
        # rows 1-4, the drawer's flush, its first run and that run's check after its redaction see 0.0; the
        # second run sees 5.0
        clock = iter([0.0] * 7 + [5.0] * 5)
        raw, older = collections.Counter(), collections.Counter()
        real = _time.monotonic
        _time.monotonic = lambda: next(clock)
        try:
            split = secrets.scan_split_drawers(rows, redact, None, raw, older, deadline=1.0)
        finally:
            _time.monotonic = real
        assert split == (1, 1, {"gap": 1, "out_of_time": 1}) and calls == ["ab"]

    def test_a_run_the_deadline_passes_inside_is_counted_not_judged(self):
        """The scan passes its clock into the run, and a run cut short there counts as out_of_time."""
        import time as _time

        calls = []

        def redact(doc):
            calls.append(doc)
            return self._stub(doc)

        rows = self._chunks("p1", "w1", None, ["a SEC", "RET b"])
        raw, older = collections.Counter(), collections.Counter()
        real = _time.monotonic
        # on time for every row and for the run's own check; late from the run's first redaction on
        _time.monotonic = lambda: 5.0 if calls else 0.0
        try:
            split = secrets.scan_split_drawers(rows, redact, None, raw, older, deadline=1.0)
        finally:
            _time.monotonic = real
        assert calls == ["a SECRET b"], "stopped after the whole's redaction"
        assert raw == {} and older == {}, "a run cut short is never judged"
        assert split[2].get("out_of_time") == 1, split

    def test_a_run_whose_whole_hides_nothing_is_still_out_of_time_past_the_deadline(self):
        """Round 3: the no-change return came before the clock check, so a run the deadline passed inside counted
        as joined and the line could read ok."""
        import time as _time

        calls = []

        def redact(doc):
            calls.append(doc)
            return doc  # hides nothing

        rows = self._chunks("p1", "w1", None, ["plain ", "text"])
        raw, older = collections.Counter(), collections.Counter()
        real = _time.monotonic
        _time.monotonic = lambda: 5.0 if calls else 0.0
        try:
            split = secrets.scan_split_drawers(rows, redact, None, raw, older, deadline=1.0)
        finally:
            _time.monotonic = real
        assert split[1] == 0, "not joined: the deadline passed inside the run"
        assert split[2].get("out_of_time") == 1, split

    def test_a_run_the_deadline_passes_in_its_final_placement_is_not_joined(self):
        """Round 4: the last clock read was before the whole's placement and the comparison, so a run the deadline
        passed there was published as joined. Here only the whole-text placement moves the clock."""
        import time as _time

        now = [0.0]
        real_place = secrets._place

        def place(text, cleaned):
            if text == "a SECRET b":
                now[0] = 5.0  # the deadline passes during the whole's placement
            return real_place(text, cleaned)

        rows = self._chunks("p1", "w1", None, ["a SECRET", " b"])  # the chunk hides what the whole hides
        raw, older = collections.Counter(), collections.Counter()
        real = _time.monotonic
        _time.monotonic = lambda: now[0]
        secrets._place = place
        try:
            split = secrets.scan_split_drawers(rows, self._stub, None, raw, older, deadline=1.0)
        finally:
            _time.monotonic = real
            secrets._place = real_place
        assert split[1] == 0, f"published as joined past the deadline: {split}"
        assert split[2].get("out_of_time") == 1, split
        assert raw == {} and older == {}

    def test_a_split_drawer_seen_with_one_chunk_is_counted_not_joined(self):
        """Round 3: a lone chunk row of a split drawer appeared in no count, so zero boundaries read as clean."""
        rows = self._chunks("p1", "w1", None, ["only chunk"])
        raw, older = collections.Counter(), collections.Counter()
        split = secrets.scan_split_drawers(rows, self._stub, None, raw, older)
        assert split[2].get("lone") == 1, split
        assert "not joined" in secrets.assess({}, raw, older, 0, 1, dt.datetime(2026, 12, 20), split)

    def test_a_deadline_already_past_at_the_first_row_reads_nothing(self):
        """Round 3: the per-row check skipped the first row (no current drawer yet)."""
        rows = self._chunks("p1", "w1", None, ["only chunk"])
        raw, older = collections.Counter(), collections.Counter()
        split = secrets.scan_split_drawers(rows, self._stub, None, raw, older, deadline=-1.0)
        assert split[2].get(secrets.SPLIT_UNREAD) == 1, split

    def test_every_run_of_a_drawer_is_dated_by_its_latest_chunk(self):
        """Old chunks 0 and 1 straddle; chunk 3, past a gap, is new: the drawer is new, so the straddle fails."""
        rows = self._chunks("p1", "w1", "2026-11-14T15:00:00Z", ["a SEC", "RET b"]) + self._chunks(
            "p1", "w1", "2026-11-14T17:00:00Z", ["late", "tail"], start=3
        )
        split, raw, older = self._scan(rows, loaded=self.LOADED)
        assert split == (1, 2, {"gap": 1}) and raw == {("w1", "straddle.litellm"): 1} and older == {}
        rows = self._chunks("p1", "w1", "2026-11-14T15:00:00Z", ["a SEC", "RET b", "x", "late"])
        rows = rows[:2] + [rows[3][:3] + ("not a time",) + rows[3][4:]]
        _s, raw, older = self._scan(rows, loaded=self.LOADED)
        assert raw == {("w1", "straddle.litellm"): 1} and older == {}, "an unreadable stamp past a gap dates it new"

    def test_a_split_drawer_is_judged_by_its_own_chunks_not_a_miner_total(self):
        """The split writer records no total. A ``chunk_total`` in a split chunk's metadata is the miner's count of
        drawers per source file, copied from the drawer before the split: the scanner never reads one, and a
        drawer whose chunks are all present is complete (12-19: the one split drawer in production that carries a
        total of 2,382 holds both its chunks)."""
        rows = self._chunks("p1", "w1", None, ["one clean", "two clean"])
        assert self._scan(rows)[0] == (1, 1, {})

    def test_an_unconvertible_naive_stamp_is_unreadable_not_an_error(self):
        """A naive stamp the platform cannot convert to local time (year 1 on some hosts) dates the drawer as
        new; it never raises out of the pass. Made deterministic with a datetime whose conversion fails."""
        import types

        class Unconvertible(dt.datetime):
            def astimezone(self, tz=None):
                raise OverflowError("date value out of range")

        real = secrets.dt
        secrets.dt = types.SimpleNamespace(datetime=Unconvertible, timezone=dt.timezone, timedelta=dt.timedelta)
        try:
            assert secrets.filed("0001-01-01T00:00:00") is None
            assert secrets.filed("2026-11-14T17:00:00Z") is not None, "an aware stamp needs no conversion"
            rows = self._chunks("p1", "w1", "0001-01-01T00:00:00", ["a SEC", "RET b"])
            split, raw, older = self._scan(rows, loaded=self.LOADED)
        finally:
            secrets.dt = real
        assert split[:2] == (1, 1) and raw == {("w1", "straddle.litellm"): 1} and older == {}

    def test_a_drawer_the_query_flags_too_big_is_never_held(self):
        rows = [("p1", 0, "w1", None, secrets.TOO_BIG), ("p1", 1, "w1", None, secrets.TOO_BIG)]
        split, raw, _o = self._scan(rows)
        assert split == (0, 0, {"too_big": 1}) and raw == {}

    def test_text_past_the_cap_is_never_redacted(self):
        seen = []

        def redact(doc):
            seen.append(len(doc))
            return doc

        orig = secrets.SPLIT_MAX_CHARS
        secrets.SPLIT_MAX_CHARS = 10
        try:
            rows = self._chunks("p1", "w1", None, ["123456", "789012", "345"])
            raw, older = collections.Counter(), collections.Counter()
            split = secrets.scan_split_drawers(iter(rows), redact, None, raw, older)
        finally:
            secrets.SPLIT_MAX_CHARS = orig
        assert split == (0, 0, {"too_big": 2}) and seen == []

    def test_a_chunk_only_match_elsewhere_takes_nothing_off_the_count(self):
        """Two straddles of one kind, and a match only one chunk has, far from both: still two."""
        import re as _re

        def redact(doc):
            doc = _re.sub(r"SECRET", "[redacted litellm sha256:00000000]", doc)
            return _re.sub(r"^ONLYCHUNK", "[redacted litellm sha256:11111111]", doc)

        docs = ["a SEC", "RET mid SEC", "RET b", "ONLYCHUNK tail"]
        assert redact(docs[3]) != docs[3] and "ONLYCHUNK" in redact("".join(docs))
        _s, raw, _o = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert raw == {("w1", "straddle.litellm"): 2}, raw

    def test_a_whole_that_hides_less_in_repeated_text_is_no_straddle(self):
        """Source ``ababab``: the chunks hide [1, 4), the whole [2, 3). The whole hides nothing more, though a
        text alignment can read it as hiding more (CodeRabbit on b070e32a); placed in the source, it does not."""

        def redact(doc):
            if doc == "ababab":
                return "ab[redacted aws]bab"
            return {"aba": "a[redacted aws]", "bab": "[redacted aws]ab"}.get(doc, doc)

        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["aba", "bab"]), redact)
        assert split == (1, 1, {}) and raw == {}

    def test_placements_that_repeats_make_uncertain_are_counted_not_judged(self):
        """Source ``xaaaay``. The chunks hide [1, 2) and [4, 5); the whole has two placeholders around one ``a``,
        which sits at 2 or at 3, so the whole may also hide 2 or 3, which the chunks show. That cannot be said
        for certain: the run is not judged, never a straddle by misalignment, never clean either."""

        def redact(doc):
            return {"xaaaay": "x[redacted aws]a[redacted aws]y", "xaa": "x[redacted aws]a", "aay": "a[redacted aws]y"}[doc]

        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["xaa", "aay"]), redact)
        assert split == (0, 0, {"ambiguous": 1}) and raw == {}
        out = secrets.assess([], raw, _o, 0, 0, NOW, split)
        assert out.startswith("CHECK palace-secret-drawers warn") and "ambiguous 1" in out

    def test_the_step_for_a_boundary_not_joined_fits_its_reason(self):
        """An ambiguous drawer's chunks are in order and complete, so its step is to redact it whole; the
        indices and sizes explain the other reasons. Each step is named only when its reason is there."""
        whole = "redact those drawers whole"
        shape = "look at the split drawers' chunk indices and sizes"
        for unjoined, steps in (
            ({"ambiguous": 2}, (True, False)),
            ({"ambiguous": 2, "gap": 1}, (True, True)),
            ({"gap": 1}, (False, True)),
            ({secrets.SPLIT_UNREAD: 1}, (False, True)),
            ({}, (False, False)),
        ):
            with self.subTest(unjoined=unjoined):
                out = secrets.assess([], {}, {}, 0, 0, NOW, (1, 1, collections.Counter(unjoined)))
                assert out.startswith(f"CHECK palace-secret-drawers {'warn' if unjoined else 'ok'} "), out
                assert (whole in out, shape in out) == steps, out

    def test_equal_redacted_text_is_not_taken_for_equal_coverage(self):
        """xreview r2, the exact counterexample: chunks xaa|aay, whole xaaaay -> xPaPy, chunks xPa + Py. The
        outputs join to the same string, yet the whole may hide [2, 3), which the chunks leave raw. Placement
        must run: the run is ambiguous, never clean."""
        P = "[redacted aws]"

        def redact(doc):
            return {"xaaaay": f"x{P}a{P}y", "xaa": f"x{P}a", "aay": f"{P}y"}[doc]

        assert redact("xaaaay") == redact("xaa") + redact("aay"), "the outputs must join identically"
        found, uncertain = secrets._straddles(["xaa", "aay"], redact)
        assert found == collections.Counter() and uncertain is True
        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["xaa", "aay"]), redact)
        assert split == (0, 0, {"ambiguous": 1}) and raw == {}

    def test_coverage_is_a_union_of_overlapping_spans(self):
        """Two chunk spans that only together cover a whole drawer's span leave no gap; one position left out
        is a gap."""
        u = secrets._union([(5, 9), (0, 3), (2, 6), (12, 14)])
        assert u == ([0, 12], [[0, 9], [12, 14]])
        assert not secrets._gap(u, 1, 9) and not secrets._gap(u, 12, 14)
        assert secrets._gap(u, 8, 10) and secrets._gap(u, 9, 12) and secrets._gap(u, 11, 13)
        assert secrets._gap(secrets._union([]), 0, 1)
        nested = secrets._union([(0, 10), (2, 4)])
        assert nested[1] == [[0, 10]] and not secrets._gap(nested, 5, 10)
        touching = secrets._union([(0, 3), (3, 6)])
        assert touching[1] == [[0, 6]] and not secrets._gap(touching, 0, 6)

    def test_many_large_overlapping_possible_spans_stay_cheap(self):
        """xreview r2 finding 4, the adversarial coverage mask: every chunk carries thousands of placeholders
        between one-letter verbatim segments in a long run of that letter, so each possible span covers most
        of its chunk. A mask filled per span costs text x placeholders (C memsets: 12-19 the old fill took 3.0 s at
        200,000 placeholders against 1.6 s here, so this is a guard on the bound, not a red test); the union is
        sorted once and each query is one bisect.
        Placement stays conservative: nothing certain, the run is ambiguous."""
        P, k, half = "[redacted aws]", 50_000, 500_000

        def redact(doc):
            if len(doc) < 2 * k + 3:
                return doc
            return doc[0] + (P + "a") * k + P + doc[-1]

        docs = ["x" + "a" * (half - 1), "a" * (half - 1) + "y"]
        started = time.monotonic()
        found, uncertain = secrets._straddles(docs, redact)
        took = time.monotonic() - started
        assert found == collections.Counter() and uncertain is True
        assert took < 5, f"coverage took {took:.1f} s"

    def test_the_deadline_is_checked_inside_a_run(self):
        """xreview r2 finding 4: a run past the deadline between its redactions is counted, not judged."""
        P = "[redacted aws]"
        calls = []

        def redact(doc):
            calls.append(doc)
            return f"a {P}" if doc == "a SECRET b" else doc

        ticks = iter([False, True])
        try:
            secrets._straddles(["a SEC", "RET b"], redact, late=lambda: next(ticks))
        except secrets._Late:
            pass
        else:
            raise AssertionError("no _Late past the deadline")
        assert calls == ["a SECRET b", "a SEC"], "stopped after the first chunk's redaction"

    def test_a_chunk_whose_redaction_is_not_its_own_text_is_not_judged(self):
        def redact(doc):
            return {"xyzw": "[redacted aws]zw", "xy": "XY", "zw": "zw"}[doc]

        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["xy", "zw"]), redact)
        assert split == (0, 0, {"ambiguous": 1}) and raw == {}

    def test_a_stored_placeholder_cut_by_a_split_is_not_raw_text(self):
        """A placeholder stored before the split, cut in two by it: the chunks show its halves, the whole shows
        it whole. That is no secret, and no straddle; a real difference elsewhere keeps the fast paths off."""
        import re as _re

        def redact(doc):
            doc = doc.replace("SECRET", "[redacted litellm]")
            return _re.sub(r"^ONLY", "[redacted litellm]", doc)

        docs = ["a SECRET b [redacted aws sha256:0000", "0000] c ", "ONLY d"]
        whole = "".join(docs)
        assert secrets.PLACEHOLDER.search(whole) and redact(whole) != "".join(redact(d) for d in docs)
        split, raw, _o = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert split == (1, 2, {}) and raw == {}

    def test_a_certain_straddle_counts_in_an_otherwise_uncertain_run(self):
        """The same periodic text, but the chunks hide nothing: whatever the placement, the whole certainly
        hides [1, 2) and [4, 5), which the chunks show. Two straddles, and the run is judged."""

        def redact(doc):
            return "x[redacted aws]a[redacted aws]y" if doc == "xaaaay" else doc

        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["xaa", "aay"]), redact)
        assert split == (1, 1, {}) and raw == {("w1", "straddle.aws"): 2}

    def test_a_leak_is_never_hidden_behind_ambiguous(self):
        """One certain straddle and one uncertain placeholder in the same run: the straddle counts, and the run
        is counted not judged as well."""

        def redact(doc):
            return {
                "SECRETxaaaay": "[redacted aws]x[redacted aws]a[redacted aws]y",
                "SECRETxaa": "SECRETx[redacted aws]a",
                "aay": "a[redacted aws]y",
            }[doc]

        split, raw, _o = self._scan(self._chunks("p1", "w1", None, ["SECRETxaa", "aay"]), redact)
        assert raw == {("w1", "straddle.aws"): 1} and split == (0, 0, {"ambiguous": 1})
        out = secrets.assess([], raw, _o, 0, 0, NOW, split)
        assert out.startswith("CHECK palace-secret-drawers fail") and "[1 chunk boundaries not joined" in out
        assert "ambiguous 1" in out and out.index("not joined") < out.index("w1 (straddle.aws"), "coverage first"

    def test_place_finds_each_placeholder_s_source_span(self):
        place = secrets._place  # (certain start, certain end, possible start, possible end, kind)
        assert place("xx SECRET yy", "xx [redacted aws] yy") == [(3, 9, 3, 9, "aws")]
        assert place("SECRET", "[redacted aws]") == [(0, 6, 0, 6, "aws")]
        assert place("ab CD ef GH", "ab [redacted a] ef [redacted b]") == [(3, 5, 3, 5, "a"), (9, 11, 9, 11, "b")]
        assert place("same", "same") == []
        assert place("abc", "a[redacted x]z") is None  # the last segment must be the source's own end
        assert place("abc", "z[redacted x]c") is None  # and the first its start
        assert place("abab", "a[redacted x]ab") == [(1, 2, 1, 2, "x")]  # the last segment is anchored at the end
        # "a" at 2 or 3: p certainly hides [1, 2) and possibly [1, 3); q certainly [4, 5), possibly [3, 5)
        assert place("xaaaay", "x[redacted p]a[redacted q]y") == [(1, 2, 1, 3, "p"), (4, 5, 3, 5, "q")]
        assert place("text", "other [redacted x]") is None  # not the source's own text
        assert place("ab", "ab[redacted x]") is None  # a placeholder stands for at least one character

    def test_a_long_repetitive_drawer_is_judged_in_bounded_time(self):
        import time as _time

        def redact(doc):
            return doc.replace("ZQ", "[redacted aws]")

        # 400,000 repeated characters either side of a straddle, and 200 more straddles in repeated text:
        # difflib's alignment took seconds at 2,000 characters (CodeRabbit on b070e32a)
        unit = "a" * 1000 + "ZQ"
        a = "a" * 400_000 + unit * 100 + "a" * 999 + "Z"
        b = "Q" + "a" * 1000 + "Z"
        c = "Q" + unit * 100 + "a" * 400_000
        t0 = _time.monotonic()
        split, raw, _o = self._scan(self._chunks("p1", "w1", None, [a, b, c]), redact)
        assert _time.monotonic() - t0 < 5.0 and split[:2] == (1, 2) and raw == {("w1", "straddle.aws"): 2}

    def test_a_fail_line_also_names_older_straddles_and_incomplete_coverage(self):
        raw = collections.Counter({("w1", "straddle.aws"): 3})
        older = collections.Counter({("w2", "straddle.aws"): 2})
        out = secrets.assess([], raw, older, 0, 0, NOW, (4, 9, collections.Counter({"gap": 1})))
        assert out.startswith("CHECK palace-secret-drawers fail")
        assert "straddle: cut in two by a chunk split, 3" in out
        assert "also 2 secret run(s) cut in two by a chunk split in drawers filed before the rules loaded" in out
        assert "[1 chunk boundaries not joined" in out

    def test_the_production_redactor_sees_a_fake_token_cut_by_a_chunk_boundary(self):
        """A fake AWS key id cut 10 | 10 with no whitespace near (a CSV line): each stored row passes the
        production redactor (each fragment is below every rule), and the joined drawer does not."""
        redact = self._production_redact()
        fake = psec.make_fakes()["aws"]
        a = ",".join(["alpha", "beta", "gamma"] * 30) + "," + fake[:10]
        b = fake[10:] + "," + ",".join(["delta", "epsilon"] * 30)
        assert redact(a) == a and redact(b) == b, "the fixture must defeat the per-row scan"
        split, raw, _o = self._scan(self._chunks("p1", "w1", None, [a, b]), redact)
        assert split[:2] == (1, 1) and raw == {("w1", "straddle.aws"): 1}

    def test_the_production_redactor_sees_a_fake_token_across_three_chunks(self):
        redact = self._production_redact()
        fake = psec.make_fakes()["aws"]
        docs = ["lead," + fake[:7], fake[7:14], fake[14:] + ",tail"]
        assert all(redact(d) == d for d in docs)
        _s, raw, _o = self._scan(self._chunks("p1", "w1", None, docs), redact)
        assert raw == {("w1", "straddle.aws"): 1}

    def test_body_joins_split_drawers_in_one_query_and_fails_on_a_straddling_fake(self):
        """SQL SHAPE, not database integration: the stub records the statement and hands back prepared rows. It
        shows one statement over both tables, its order, the size flag and no chunk_total; it does not run the
        union, the index conversion, the size flag or server-side streaming (xreview r2)."""
        self._production_redact()
        fake = psec.make_fakes()["aws"]
        stamp = dt.datetime.now().isoformat()
        a = ",".join(["alpha", "beta", "gamma"] * 30) + "," + fake[:10]
        b = fake[10:] + "," + ",".join(["delta", "epsilon"] * 30)
        out, seen = self._run_body([], self._chunks("p1", "w1", stamp, [a, b]))
        split_sql = [s for s, _p in seen if "parent_drawer_id" in s]
        assert len(split_sql) == 1, "one stream over both tables"
        assert all(t in split_sql[0] for t in secrets.TABLES) and "union all" in split_sql[0]
        assert split_sql[0].rstrip().endswith("order by 1, 2")
        assert "chunk_total" not in split_sql[0], "a miner's per-file count is not a split total"
        assert "length(" in split_sql[0] and (secrets.SPLIT_MAX_CHARS,) in [p for s, p in seen if "parent_drawer_id" in s]
        assert out.startswith("CHECK palace-secret-drawers fail"), out
        assert "straddle.aws" in out and fake[:10] not in out and fake[10:] not in out

    def test_body_under_a_redactor_skew_warns_on_untimed_hits_and_never_fails(self):
        """#458: a daemon on another redactor than the disk's (its /health sha differs) filed every hit with rules
        the check does not judge by, so an untimed hit is older too, in a row and across a chunk split. Without
        the skew the same rows fail, as before."""
        self._production_redact()
        fake = psec.make_fakes()["aws"]
        rows = [("w1", None, f"key {fake} x", None, False)]
        a = ",".join(["alpha", "beta", "gamma"] * 30) + "," + fake[:10]
        b = fake[10:] + "," + ",".join(["delta", "epsilon"] * 30)
        for window, straddle in ((rows, ()), ([], self._chunks("p1", "w1", None, [a, b]))):
            out, _seen = self._run_body(window, straddle, daemon_sha="a" * 64)
            assert out.startswith("CHECK palace-secret-drawers warn"), out
            assert "palace-daemon runs an older redactor than the disk" in out and fake[:10] not in out
            out, _seen = self._run_body(window, straddle)
            assert out.startswith("CHECK palace-secret-drawers fail"), out

    def test_body_ok_line_counts_the_split_drawers_joined(self):
        self._production_redact()
        out, _seen = self._run_body([], self._chunks("p1", "w1", None, ["one clean", "two clean", "three"]))
        assert out.startswith("CHECK palace-secret-drawers ok"), out
        assert "1 split drawers joined (2 chunk boundaries, any age)" in out

    def _run_body(self, window_rows, straddle_rows=(), daemon_sha=None):
        """body() through a stub psycopg (SQL shape only, no database): the hashed query returns nothing, the
        streamed window query (a named cursor) returns ``window_rows`` for the shared table, and the
        split-drawer query ``straddle_rows``. (line, the SQL it was sent)."""
        seen = []

        class Cur:
            def __init__(self, rows=()):
                self.rows = list(rows)
                self.itersize = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def fetchall(self):
                return self.rows

            def execute(self, sql, params=None):
                seen.append((sql, params))
                if "parent_drawer_id" in sql:  # the one split-drawer stream, over both tables
                    self.rows = [r + (False,) for r in straddle_rows]  # the query's too-big flag
                elif "mempalace_private_drawers" not in sql:
                    ids = [(f"d{i:05d}",) for i in range(len(window_rows))]
                    self.rows = [r + i if "document" in sql else r[:2] for r, i in zip(window_rows, ids)]

            def __iter__(self):
                return iter(self.rows)

        class Conn:
            read_only = False

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                seen.append((sql, params))
                return Cur()

            def cursor(self, name=None):
                assert name, "the window is streamed through a named (server-side) cursor"
                return Cur()

        fake_pg = type(sys)("psycopg")
        fake_pg.connect = lambda *a, **k: Conn()
        dsn = self.tmp / "env"
        dsn.write_text("MEMPALACE_POSTGRES_DSN=postgresql://u@h/db\n")
        with (
            mock.patch.dict(sys.modules, {"psycopg": fake_pg}),
            mock.patch.object(secrets, "daemon_start", lambda: None),
            mock.patch.object(secrets, "daemon_redact_sha", lambda: daemon_sha),  # never the host's daemon
            self.env(PALACE_CHECKS_DIR=str(self.tmp), PALACE_CHECKS_DSN_FILE=str(dsn)),
        ):
            out = self.stdout(lambda: secrets.main())
        return out, seen

    def test_body_reads_metadata_from_the_database_and_fails_on_a_planted_fake(self):
        """Positive control through body(): one streamed window row whose metadata holds a fake key;
        the emitted line fails, names the field, and holds no value."""
        self._production_redact()
        fake = psec.make_fakes()["aws"]
        stamp = dt.datetime.now().isoformat()
        out, seen = self._run_body(
            [("w1", stamp, "clean", {"aaak_source": f"key {fake} x"}, False)]
        )
        window_sql = [s for s, _p in seen if "octet_length(metadata::text)" in s]
        assert len(window_sql) == 2 and all("then null else metadata end" in s for s in window_sql)
        assert out.startswith("CHECK palace-secret-drawers fail"), out
        assert "aaak_source.aws" in out and fake not in out

    def test_body_reports_metadata_too_large_to_fetch_as_unscanned(self):
        self._production_redact()
        stamp = dt.datetime.now().isoformat()
        out, _seen = self._run_body([("w1", stamp, "clean", None, True)])
        assert out.startswith("CHECK palace-secret-drawers warn"), out
        assert "1 drawer(s) whose metadata was too deep or too large" in out

    def test_a_repeated_key_in_json_text_does_not_hide_the_earlier_value(self):
        """xreview r3 of #386: json.loads keeps the last of two equal keys, so a secret in the first
        was never scanned; every pair is kept and walked, decoded (r4: the text itself can hide the key
        behind \\u escapes), the named field included."""
        text = '{"aaak_source": "a SECRET", "aaak_source": "clean"}'
        raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "", text)], self._stub, None)[0]
        assert raw == {("w1", "aaak_source.litellm"): 1}

    def test_an_escaped_key_behind_a_repeated_key_is_found_decoded(self):
        redact = self._production_redact()
        fake = psec.make_fakes()["aws"]
        escaped = "".join(f"\\u{ord(c):04x}" for c in fake)
        text = '{"x":"' + escaped + '","x":"clean"}'
        raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "", text)], redact, None)[0]
        assert raw == {("w1", "other_metadata.aws"): 1}

    def test_valid_json_the_decoder_refuses_is_unscanned_not_scanned_as_text(self):
        """xreview r5 of #386: a 5,000-digit integer makes json.loads raise a plain ValueError; the
        text beside it may hold a \\u-escaped key, so it is unscanned, not passed as text."""
        redact = self._production_redact()
        fake = psec.make_fakes()["aws"]
        escaped = "".join(f"\\u{ord(c):04x}" for c in fake)
        text = '{"n": ' + "9" * 5000 + ', "x": "' + escaped + '"}'
        raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "", text)], redact, None)[0]
        assert raw == {("w1", secrets.UNSCANNED): 1}
        bad = "{not json: " + fake
        raw = secrets.scan_window([("w2", "2026-11-14T17:00:00Z", "", bad)], redact, None)[0]
        assert raw == {("w2", "other_metadata.aws"): 1}

    def test_json_text_too_deep_to_decode_is_unscanned_not_raised(self):
        """r4: such text stays escaped, so scanning it as text could miss a "\\u"-escaped key."""
        redact = self._production_redact()
        fake = psec.make_fakes()["aws"]
        escaped = "".join(f"\\u{ord(c):04x}" for c in fake)
        for inner in ('"SECRET"', '"' + escaped + '"'):
            text = "[" * 50_000 + inner + "]" * 50_000
            for red in (self._stub, redact):
                raw = secrets.scan_window([("w1", "2026-11-14T17:00:00Z", "", text)], red, None)[0]
                assert raw == {("w1", secrets.UNSCANNED): 1}

    def test_strings_over_the_character_budgets_are_unscanned(self):
        one = {"aaak_source": "x" * (secrets._META_TEXT_MAX + 1)}
        many = {"many": ["y" * 900_000] * 6}  # each under the one-string limit, together over the total
        rows = [
            ("w1", "2026-11-14T17:00:00Z", "", one),
            ("w2", "2026-11-14T17:00:00Z", "", many),
            ("w3", "2026-11-14T17:00:00Z", "", secrets.TOO_BIG),
        ]
        raw = secrets.scan_window(rows, self._stub, None)[0]
        assert raw == {(f"w{i}", secrets.UNSCANNED): 1 for i in range(1, 4)}

    def test_a_failing_line_still_says_what_went_unscanned(self):
        out = secrets.assess([], {("w1", secrets.UNSCANNED): 1, ("w2", "aws"): 1}, {}, 0, 5, NOW)
        assert out.startswith("CHECK palace-secret-drawers fail") and "1 raw" in out
        assert "[1 drawer(s) whose metadata was too deep or too large" in out



    def test_secret_lines_fail_warn_and_ok_never_print_a_value(self):
        since = NOW
        fail = secrets.assess([], {("w1", "aws"): 2}, {}, 0, 10, since)
        assert (
            fail.startswith("CHECK palace-secret-drawers fail") and "w1 (aws×2)" in fail
        )
        warn = secrets.assess(
            [("jwt", ["w2", "w3"])], {}, {("w4", "litellm"): 1}, 5, 10, since
        )
        assert warn.startswith("CHECK palace-secret-drawers warn")
        assert (
            "1 secret(s) first mined" in warn
            and "w2 (jwt×1)" in warn
            and "w4 (litellm×1)" in warn
        )
        ok = secrets.assess([], {}, {}, 7, 10, since)
        assert ok.startswith("CHECK palace-secret-drawers ok") and "7 unhashed" in ok

    def test_filed_reads_utc_and_naive_local_stamps(self):
        assert secrets.filed("2026-11-14T15:17:39.103Z").utcoffset() == dt.timedelta(0)
        assert secrets.filed("2026-11-14T08:05:45.109123").tzinfo is not None
        assert secrets.filed("") is None and secrets.filed("nope") is None

    # --- gs-auth

    def test_refusals_right_after_a_start_are_deploy_probes_not_callers(self):
        ev = [
            [100.0, "start"],
            [100.5, "refused"],
            [130.0, "refused"],
            [500.0, "refused"],
        ]
        callers, probes, last = gs.caller_refusals(ev)
        assert (callers, probes, last) == (1, 2, 500.0)
        assert gs.caller_refusals([[5.0, "refused"]])[:2] == (
            1,
            0,
        )  # no start in the window

    def test_gs_ok_when_each_host_is_as_expected(self):
        out = gs.assess(
            [
                ("h1", "required", _host(True, [[1.0, "start"], [2.0, "refused"]])),
                ("h2", "open", _host(False)),
            ],
            NOW,
        )
        assert out.startswith("CHECK palace-gs-auth ok") and "1 deploy probe(s)" in out

    def test_gs_warns_on_a_refused_caller_a_wrong_state_or_an_old_service(self):
        caller = gs.assess([("h1", "required", _host(True, [[900.0, "refused"]]))], NOW)
        assert (
            caller.startswith("CHECK palace-gs-auth warn")
            and "a caller is refused" in caller
        )
        flipped = gs.assess([("h1", "required", _host(False))], NOW)
        assert (
            flipped.startswith("CHECK palace-gs-auth warn")
            and "expected required" in flipped
        )
        old = gs.assess([("h2", "open", _host(False, bwfix=0))], NOW)
        assert old.startswith("CHECK palace-gs-auth warn") and "boot-PATH" in old

    def test_gs_fails_when_a_host_is_down_unreachable_or_unreadable(self):
        assert gs.assess([("h1", "open", None)], NOW).startswith(
            "CHECK palace-gs-auth fail"
        )
        assert gs.assess([("h1", "open", _host(active="failed"))], NOW).startswith(
            "CHECK palace-gs-auth fail"
        )
        unreadable = {"active": "active", "status": None, "events": [], "bwfix": 1}
        assert gs.assess([("h1", "open", unreadable)], NOW).startswith(
            "CHECK palace-gs-auth fail"
        )
        assert gs.assess([], NOW).startswith("CHECK palace-gs-auth fail")

    def test_the_worst_host_decides_and_every_host_is_named(self):
        out = gs.assess([("h1", "open", _host(False)), ("h2", "open", None)], NOW)
        assert (
            out.startswith("CHECK palace-gs-auth fail")
            and "h1 open" in out
            and "h2 unreachable" in out
        )

    def test_host_specs_are_parsed_and_bad_items_reported(self):
        hosts, bad = gs.expectations(
            "a=required b=open@desk-b c=maybe =open d e=open@-x f=open@a"
        )
        assert hosts == [("a", "required", "desktop-1"), ("b", "open", "desk-b")]
        assert bad == [3, 4, 5, 6, 7]  # f's label is a host name: refused
        hosts, bad = gs.expectations(
            "desktop-1=required"
        )  # the default label would be the host
        assert hosts == [] and bad == [1]

    def test_no_host_name_or_private_address_is_written_into_the_checks(self):
        # The names come from the local config (never listed here: this repo is public); CI has none,
        # so it checks the address shapes only.
        import os
        import re

        env = Path(os.path.expanduser("~/.config/palace-checks/env"))
        names = set()
        if env.exists():
            for row in env.read_text().splitlines():
                if row.startswith("GS_CHECK_HOSTS="):
                    names |= {
                        h
                        for h, _, _ in gs.expectations(row.split("=", 1)[1].strip('"'))[
                            0
                        ]
                    }
                if row.startswith(("DREAM_OUT=", "PALACE_CHECKS_DIR=")):
                    names.add(row.split("=", 1)[1].strip('"'))
        private = re.compile(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+")
        repo = CHECKS.parent.parent
        files = (
            list(CHECKS.glob("*.py"))
            + [p for p in (CHECKS.parent / "systemd").glob("*") if p.is_file()]  # not a __pycache__ dir
            + [repo / "docs" / "CHECKS.md", Path(__file__)]
        )
        for f in files:
            text = f.read_text()
            assert not private.search(text), f"{f.name} holds a private address"
            for name in names:
                assert name not in text, f"{f.name} names a local host or path"

    def test_dream_fails_cleanly_on_an_unreadable_night_or_a_missing_dir(self):
        bad = dream.assess([{"day": "2026-11-15", "run": {}}], RAN, NOW)
        assert bad.startswith("CHECK palace-dream-night fail") and "generated_at" in bad
        with self.env(
            PALACE_CHECKS_DIR=str(self.tmp / "c"), DREAM_OUT=str(self.tmp / "nowhere")
        ):
            out = self.stdout(dream.main)
        assert out.startswith(
            "CHECK palace-dream-night fail · DREAM_OUT is not a directory"
        )

    # --- review round 1 (xreview): fail closed, never tokenless, never leak

    def test_gs_never_probes_without_a_token_config_and_says_so(self):
        out = gs.assess([("h1", "required", _host(tokenconf=False))], NOW)
        assert out.startswith("CHECK palace-gs-auth fail") and "never tokenless" in out

    def test_gs_warns_when_the_journal_could_not_be_read(self):
        out = gs.assess([("h1", "required", _host(journal=False))], NOW)
        assert (
            out.startswith("CHECK palace-gs-auth warn") and "journal unreadable" in out
        )

    def test_refusals_before_the_window_are_dropped_but_their_start_still_matches_a_probe(
        self,
    ):
        day = 24 * 3600
        now = 200_000.0
        start = now - day
        ev = [[start - 30, "start"], [start + 10, "refused"], [start - 5, "refused"]]
        assert gs.caller_refusals(ev, start) == (0, 1, None)

    def test_host_specs_reject_ssh_options_and_odd_names(self):
        hosts, bad = gs.expectations("-F/tmp/x=required ok-host=open a;b=open .x=open")
        assert hosts == [("ok-host", "open", "desktop-2")] and bad == [1, 3, 4]
        assert gs.read_host("-oProxyCommand=x") is None

    def test_dream_warns_when_the_unit_state_is_unknown_or_the_time_is_in_the_future(
        self,
    ):
        unknown = dream.assess([_night("2026-11-15", 5, GOOD)], {}, NOW)
        assert (
            unknown.startswith("CHECK palace-dream-night warn")
            and "unit state unreadable" in unknown
        )
        future = dream.assess([_night("2026-11-15", -3, GOOD)], RAN, NOW)
        assert future.startswith("CHECK palace-dream-night warn") and "future" in future
        naive = _night("2026-11-15", 5, GOOD)
        naive["generated_at"] = "2026-11-15T04:00:00"
        assert dream.assess([naive], RAN, NOW).startswith(
            "CHECK palace-dream-night fail"
        )

    def test_a_locked_vault_is_named_with_its_action_never_the_error_text(self):
        # 2026-12-04: after the 07:37 reboot both secret checks read only "SecretPatternsUnavailable".
        SecretPatternsUnavailable = type("SecretPatternsUnavailable", (RuntimeError,), {})
        locked = SecretPatternsUnavailable("vault item example-shared: vault answered rc 1, empty")
        out = checklib.exc_reason(locked)
        assert out.startswith("SecretPatternsUnavailable (vault-locked-or-empty)") and "unlock the vault" in out
        assert "example-shared" not in out
        odd = checklib.exc_reason(SecretPatternsUnavailable("hunter2-secret did something"))
        assert odd == "SecretPatternsUnavailable (unavailable)" and "hunter2" not in odd
        assert checklib.exc_reason(KeyError("hunter2")) == "KeyError"

    def test_both_secret_checks_report_through_exc_reason(self):
        for name in ("secret_drawers.py", "palace_secrets.py"):
            assert "exc_reason(exc)" in (CHECKS / name).read_text(), name

    def test_a_judge_error_shows_its_type_never_its_text(self):
        leak = {**GOOD, "error": "URLError: http://user:hunter2-secret@host/x"}
        out = dream.assess([_night("2026-11-15", 5, leak)], RAN, NOW)
        assert "URLError" in out and "hunter2" not in out

    def test_lines_are_one_line_bounded_and_labels_are_plain(self):
        text = checklib.line("x", "ok", "a\nb\r\nc " + "z" * 2000, "n\nx")
        assert "\n" not in text and "\r" not in text and len(text) < 1000
        assert checklib.label("wing\nname; rm -rf") == "wing?name??rm?-rf"
        out = secrets.assess([("jwt", ["evil\nwing"])], {}, {}, 0, 1, NOW)
        assert "\n" not in out and "evil?wing" in out

    def test_a_check_body_that_raises_becomes_a_fail_line(self):
        def boom():
            raise KeyError("x")

        with self.env(PALACE_CHECKS_DIR=str(self.tmp)):
            out = self.stdout(lambda: checklib.run("t-x", boom))
        assert out.startswith("CHECK t-x fail · the check itself raised KeyError")

    def test_an_unwritable_line_dir_is_reported_not_raised(self):
        blocker = self.tmp / "file"
        blocker.write_text("")
        with self.env(PALACE_CHECKS_DIR=str(blocker / "sub")):
            out = self.stdout(
                lambda: checklib.emit("t-y", checklib.line("t-y", "ok", "f"))
            )
        assert "line not saved" in out

    def test_read_var_reads_plain_and_export_forms_quietly(self):
        f = self.tmp / "env"
        f.write_text('# c\nexport A=x1\nB="y 2"\nC=\n')
        assert checklib.read_var(f, "A") == "x1" and checklib.read_var(f, "B") == "y 2"
        assert (
            checklib.read_var(f, "C") == ""
            and checklib.read_var(self.tmp / "none", "A") == ""
        )

    def test_a_hash_with_no_readable_stamp_is_not_called_new(self):
        since = dt.datetime(2026, 11, 14, 9, 0, tzinfo=dt.timezone.utc)
        rows = [
            ("aws", "cccc2222", "w1", "garbage"),
            ("aws", "dddd3333", "w1", "2026-11-14T08:59:00+00:00"),
            ("aws", "dddd3333", "w2", "2026-11-14T00:59:00"),
        ]  # naive local: earlier than 08:59Z
        assert secrets.new_secrets(rows, since) == []

    # --- review round 2

    def test_a_misspelt_host_state_fails_the_check_instead_of_dropping_the_host(self):
        def no_read(host):
            raise AssertionError("no host may be read")

        with (
            self.env(
                PALACE_CHECKS_DIR=str(self.tmp), GS_CHECK_HOSTS="a=required b=requird"
            ),
            mock.patch.object(gs, "read_host", no_read),
        ):
            out = self.stdout(gs.main)
        assert (
            out.startswith("CHECK palace-gs-auth fail")
            and "item(s) 2 not understood" in out
            and "requird" not in out
            and out.count("\n") == 1
        )

    def test_an_unsaved_line_is_still_one_line(self):
        blocker = self.tmp / "file"
        blocker.write_text("")
        with self.env(PALACE_CHECKS_DIR=str(blocker / "sub")):
            out = self.stdout(
                lambda: checklib.emit("t-z", checklib.line("t-z", "ok", "f"))
            )
        assert (
            out.count("\n") == 1
            and "line not saved" in out
            and out.startswith("CHECK t-z ok")
        )

    def test_a_unit_that_is_not_loaded_is_not_trusted(self):
        out = dream.assess(
            [_night("2026-11-15", 5, GOOD)], {**RAN, "LoadState": "not-found"}, NOW
        )
        assert out.startswith("CHECK palace-dream-night warn") and "not loaded" in out

    def test_a_judge_error_is_shown_as_a_type_or_a_fixed_marker(self):
        cases = [
            ("URLError: <urlopen error refused>", "URLError"),
            ("socket.timeout: timed out", "socket.timeout"),
            ("password=hunter2 in the prompt", "an error"),
            ("TimeoutError", "TimeoutError"),
            (
                "hunter2Error: failed",
                "an error",
            ),  # an Error-shaped secret is not a known type
            ("stopped: low memory", "stopped"),
        ]
        for err, shown in cases:
            with self.subTest(err=err):
                out = dream.assess(
                    [_night("2026-11-15", 5, {**GOOD, "error": err})], RAN, NOW
                )
                assert f"judge error ({shown})" in out and "hunter2" not in out

    def test_judge_counts_that_are_not_numbers_are_not_printed(self):
        con = {**OFF, "waiting": "60; rm -rf", "cached": -1}
        assert "off (? waiting, ? cached)" in dream.judge_state(con)

    def test_the_installer_creates_the_writable_dir_and_checks_the_configured_one(self):
        text = (CHECKS.parent / "systemd" / "install-checks.sh").read_text()
        assert 'mkdir -p "$lines"' in text and "PALACE_CHECKS_DIR must be" in text
        # the writable line dir is a system unit's (a user unit on the palace host cannot build the namespace:
        # Flow 971f6aa7, tests/test_check_system_units.py), its path rendered at install
        for unit in (CHECKS.parent / "systemd").glob("palace-check-*.service*"):
            body = unit.read_text()
            if unit.name.endswith(".service.in"):
                assert re.search(r"^ReadWritePaths=@HOME@/\.local/state/checks\b", body, re.M), unit.name
            else:
                assert not re.search(r"^ReadWritePaths=", body, re.M), unit.name

    def test_the_remote_takes_only_the_token_header_and_never_runs_the_host_curl_config(
        self,
    ):
        remote = gs.REMOTE
        assert '-K "$conf"' not in remote and "-K -" in remote and "curl -q" in remote

    def test_the_dream_check_asks_systemd_for_every_property_it_judges(self):
        (self.tmp / "2026-11-15.json").write_text(
            json.dumps(_night("2026-11-15", 1, GOOD))
        )
        seen = {}

        class Done:
            returncode = 0
            stdout = "LoadState=loaded\nResult=success\nExecMainStatus=0\nExecMainExitTimestamp=Sun x\n"

        def fake_run(argv, **kw):
            seen["argv"] = argv
            return Done()

        fixed = type("D", (dt.datetime,), {"now": staticmethod(lambda tz=None: NOW)})
        with (
            self.env(DREAM_OUT=str(self.tmp), PALACE_CHECKS_DIR=str(self.tmp / "c")),
            mock.patch.object(dream.subprocess, "run", fake_run),
            mock.patch.object(dream.dt, "datetime", fixed),
        ):
            out = self.stdout(dream.main)
        props = {seen["argv"][i + 1] for i, a in enumerate(seen["argv"]) if a == "-p"}
        assert {
            "LoadState",
            "Result",
            "ExecMainStatus",
            "ExecMainExitTimestamp",
            "ConditionTimestamp",
            "InactiveEnterTimestamp",
        } <= props
        assert "--timestamp=unix" in seen["argv"]
        assert out.startswith("CHECK palace-dream-night ok")

    def test_known_public_hashes_are_ignored_and_the_list_takes_only_kind_sha8(self):
        since = dt.datetime(2026, 11, 14, 9, 0, tzinfo=dt.timezone.utc)
        rows = [
            ("google", "34d4aaaa", "w1", "2026-11-14T10:00:00Z"),
            ("aws", "aaaa0000", "w1", "2026-11-14T10:00:00Z"),
        ]
        skip = secrets.ignored("google:34d4aaaa AIzaSyNOTAHASH aws:XYZ bad")
        assert skip == {("google", "34d4aaaa")}
        assert secrets.new_secrets(rows, since, skip) == [("aws", ["w1"])]

    def test_the_check_passes_its_ignore_list_to_the_judgement(self):
        # the body must hand SECRET_CHECK_IGNORE to new_secrets, not only parse it
        src = (CHECKS / "secret_drawers.py").read_text()
        body = src[src.index("def body()") :]
        assert (
            'ignored(os.environ.get("SECRET_CHECK_IGNORE"' in body
            and "new_secrets(" in body
        )

    # --- plan contract (FOR-AGENTS §24)

    def test_names_and_the_line_file_follow_the_plan_contract(self):
        assert (dream.NAME, secrets.NAME, gs.NAME) == (
            "palace-dream-night",
            "palace-secret-drawers",
            "palace-gs-auth",
        )
        with self.env(PALACE_CHECKS_DIR=str(self.tmp)):
            self.stdout(
                lambda: checklib.emit("palace-x", checklib.line("palace-x", "ok", "f"))
            )
        assert sorted(p.name for p in self.tmp.iterdir()) == [
            "palace-x.line"
        ]  # the .tmp was renamed
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PALACE_CHECKS_DIR", None)
            assert checklib.checks_dir() == Path.home() / ".local" / "state" / "checks"

    def test_the_gs_line_shows_labels_never_host_names(self):
        seen = []

        def fake_read(host):
            seen.append(host)
            return {
                "active": "active",
                "status": {"auth": {"required": True}},
                "events": [],
                "bwfix": 1,
                "tokenconf": True,
                "journal": True,
                "now": 1.0,
            }

        with (
            self.env(
                PALACE_CHECKS_DIR=str(self.tmp),
                GS_CHECK_HOSTS="realhostname1=required@desk-a",
            ),
            mock.patch.object(gs, "read_host", fake_read),
        ):
            out = self.stdout(gs.main)
        assert (
            seen == ["realhostname1"]
            and "desk-a required" in out
            and "realhostname1" not in out
        )

    CADENCE = re.compile(
        r"^(every \d+ min|every \d+ h|hourly|daily \d\d:\d\d|weekly (Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d\d:\d\d)$"
    )

    @staticmethod
    def _table(first_col):
        """The header and rows of the CHECKS.md table whose first column is ``first_col`` (up to its blank line)."""
        lines = (CHECKS.parent.parent / "docs" / "CHECKS.md").read_text().splitlines()
        start = next(i for i, r in enumerate(lines) if r.startswith(f"| {first_col} |"))
        block = []
        for r in lines[start:]:
            if not r.startswith("|"):
                break
            block.append(r)
        cols = [c.strip() for c in block[0].strip("|").split("|")]
        return cols, [r for r in block[2:]]

    def test_the_registry_has_the_plan_columns_and_parseable_cadences(self):
        cols, rows = self._table("name")
        for need in (
            "name",
            "host",
            "timer",
            "cadence",
            "measures",
            "owner",
            "the miss behind it",
        ):
            assert need in cols, need
        timers = sorted(
            p.name for p in (CHECKS.parent / "systemd").glob("palace-check-*.timer")
        )
        named = sorted(r.strip("|").split("|")[2].strip() for r in rows)
        assert named == timers, (
            named,
            timers,
        )  # one row per installed check timer, no more, no less
        cadence = self.CADENCE
        for r in rows:
            cells = [c.strip() for c in r.strip("|").split("|")]
            assert cadence.match(cells[cols.index("cadence")]), cells[0]
            assert re.fullmatch(r"[a-z0-9-]+", cells[0])

    def test_every_other_timer_is_a_listed_job_with_its_real_cadence(self):
        # Rows 42a4d587 / ff5101bd: timers ran from no repo and no doc said what a red one meant.
        cols, rows = self._table("job")
        for need in ("job", "host", "timer", "cadence", "does", "red means", "where to look"):
            assert need in cols, need
        systemd = CHECKS.parent / "systemd"
        timers = sorted(
            p.name for p in systemd.glob("*.timer") if not p.name.startswith("palace-check-")
        )
        cells = {r.strip("|").split("|")[2].strip(): [c.strip() for c in r.strip("|").split("|")] for r in rows}
        assert sorted(cells) == timers, (sorted(cells), timers)  # one row per job timer
        for timer, row in cells.items():
            assert self.CADENCE.match(row[cols.index("cadence")]), row[0]
            assert (systemd / timer.replace(".timer", ".service")).exists() or (
                systemd / (timer.replace(".timer", ".service") + ".in")
            ).exists(), timer
            spec = (systemd / timer).read_text()
            cal = re.search(r"^OnCalendar=(.+)$", spec, re.M).group(1).strip()
            daily = re.fullmatch(r"\*-\*-\* (\d\d):(\d\d)(?::00)?", cal)
            want = "hourly" if cal == "hourly" else f"daily {daily.group(1)}:{daily.group(2)}" if daily else None
            assert row[cols.index("cadence")] == want, (timer, cal, row[cols.index("cadence")])

    def test_a_bad_item_naming_a_host_in_its_label_never_reaches_the_line(self):
        with self.env(
            PALACE_CHECKS_DIR=str(self.tmp),
            GS_CHECK_HOSTS="secrethost=requird@secrethost",
        ):
            out = self.stdout(gs.main)
        assert out.startswith("CHECK palace-gs-auth fail") and "secrethost" not in out

    def test_overlapping_writers_never_leave_a_partial_or_foreign_line(self):
        # Force the overlap: each rename waits, so without the lock a second writer truncates the
        # shared .tmp while the first is between write and rename, and one rename then fails.
        import threading
        import time

        real_replace = os.replace

        def slow_replace(src, dst):
            time.sleep(0.05)
            return real_replace(src, dst)

        lines = [
            checklib.line("palace-c", "ok", f"writer {i} " + "x" * 400)
            for i in range(6)
        ]
        # emit prints; capture once around the whole threaded run (redirect_stdout is global)
        buf = io.StringIO()
        with (
            self.env(PALACE_CHECKS_DIR=str(self.tmp)),
            mock.patch.object(checklib.os, "replace", slow_replace),
            contextlib.redirect_stdout(buf),
        ):
            threads = [
                threading.Thread(target=checklib.emit, args=("palace-c", t))
                for t in lines
            ]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        outs = buf.getvalue().splitlines()
        assert len(outs) == len(lines)
        assert not [o for o in outs if "not saved" in o], "a writer lost its rename"
        final = (self.tmp / "palace-c.line").read_text()
        assert final.rstrip("\n") in lines and final.count("\n") == 1
        assert not (self.tmp / "palace-c.line.tmp").exists()


if __name__ == "__main__":
    unittest.main()


class RedactNeedles(unittest.TestCase):
    """palace-redact-needles: mining stopped by a vault needle is a fail line naming the label only."""

    def test_probe_failure_is_fail_naming_the_label_only(self):
        state, fact = needles.assess(
            "vault item example-shared: vault answered rc 1, empty",
            ["example-shared"],
            [],
            1,
        )
        self.assertEqual(state, "fail")
        self.assertIn("mining stopped: vault item example-shared", fact)
        self.assertRegex(checklib.line(needles.NAME, state, fact), SHAPE)

    def test_refused_writes_in_the_window_fail_even_when_the_probe_now_loads(self):
        journal = [
            "ok line",
            "add failed: SecretPatternsUnavailable: vault item example-shared: vault answered rc 1, empty",
        ]
        state, fact = needles.assess(None, ["example-shared"], journal, 1)
        self.assertEqual(state, "fail")
        self.assertIn("1 palace write(s) refused", fact)
        self.assertIn("example-shared", fact)

    def test_quiet_window_with_needles_loaded_is_ok(self):
        state, fact = needles.assess(
            None, ["example-shared"], ["mine ok", "search ok"], 1
        )
        self.assertEqual(state, "ok")
        self.assertIn("1 needle(s) loaded (example-shared)", fact)

    def test_unreadable_journal_is_warn_and_a_missing_needle_is_warn(self):
        self.assertEqual(needles.assess(None, ["a"], None, 1)[0], "warn")
        self.assertEqual(needles.assess(None, [], ["x"], 1)[0], "warn")
        self.assertEqual(needles.assess(None, [], ["x"], 0)[0], "ok")
        self.assertEqual(
            needles.assess(None, ["a"], [], 1)[0], "warn"
        )  # empty window: blind

    def test_no_exception_text_or_unconfigured_label_is_ever_echoed(self):
        secret = "plainlettersecret"
        err = f"vault item example-shared: vault answered rc 1, {secret}"
        state, fact = needles.assess(err, ["example-shared"], ["x"], 1)
        self.assertEqual(state, "fail")
        self.assertNotIn(secret, fact)
        self.assertIn("vault-error", fact)
        journal = [
            f"SecretPatternsUnavailable: vault item {secret}: x",
            "SecretPatternsUnavailable: vault item example-shared: empty",
        ]
        state, fact = needles.assess(None, ["example-shared"], journal, 1)
        self.assertNotIn(secret, fact)
        self.assertIn("2 palace write(s) refused", fact)

    def test_a_daemon_that_does_not_answer_is_not_called_a_locked_vault(self):
        # 2026-12-17 08:43: a 35 s stall on /redact/needles was reported as "every palace write is refused" plus
        # "unlock the vault"; the check had measured only that the daemon did not answer
        for code in ("daemon-unreachable", "daemon-error", "key-missing"):
            state, fact = needles.assess(code, ["example-shared"], ["mine ok"], 1)
            self.assertEqual(state, "warn", code)
            self.assertIn(f"({code})", fact)
            self.assertNotIn("refused until", fact)
            self.assertNotIn("mining stopped", fact)
            self.assertNotIn("unlock", needles.next_step(state, code))
            self.assertIn("check palace-daemon", needles.next_step(state, code))
        # refused writes in the window are measured: still a fail, whatever the probe could not read
        journal = ["add failed: SecretPatternsUnavailable: vault item example-shared: vault answered rc 1, empty"]
        state, fact = needles.assess("daemon-unreachable", ["example-shared"], journal, 1)
        self.assertEqual(state, "fail")
        self.assertIn("1 palace write(s) refused", fact)

    def test_a_silent_daemon_and_an_unread_journal_never_report_zero_refused(self):
        # review 4994213193: journal None is not an empty journal
        state, fact = needles.assess("daemon-unreachable", ["example-shared"], None, 1)
        self.assertEqual(state, "warn")
        self.assertIn("journal could not be read", fact)
        self.assertNotIn("0 in", fact)

    def test_a_configuration_or_value_cause_does_not_send_the_owner_to_the_vault(self):
        # review 4994213198: config-invalid is a fail, and its step names the config, not the vault
        for code in ("config-invalid", "config-unreadable", "value-too-short", "too-many-items", "max-keep-passed"):
            state, _fact = needles.assess(code, ["example-shared"], [], 1)
            self.assertEqual(state, "fail", code)
            step = needles.next_step(state, code)
            self.assertNotIn("unlock", step, code)
            self.assertIn(code, step)
        # a refused write in the journal (no probe error) keeps the vault step: the journal names a vault item
        self.assertIn("unlock the vault", needles.next_step("fail", None))

    def test_the_vault_step_is_named_only_for_a_vault_cause(self):
        state, _fact = needles.assess("vault item example-shared: vault-locked-or-empty", ["example-shared"], [], 1)
        self.assertEqual(state, "fail")
        self.assertIn("unlock the vault", needles.next_step(state, "vault item example-shared: vault-locked-or-empty"))
        self.assertEqual(needles.next_step("ok", None), "owner palace lane")

    def test_journal_reads_the_system_unit(self):
        self.assertEqual(needles.JOURNAL_CMD[:3], ["journalctl", "-u", "palace-daemon"])
        self.assertNotIn("--user", needles.JOURNAL_CMD)


class PalaceSecrets(unittest.TestCase):
    """palace-secrets: the miner positive control, the strong-pass scan and the line. Fakes are built at run time."""

    def setUp(self):
        self.cfg = tempfile.mkdtemp()
        self._env = mock.patch.dict(os.environ, {"MEMPALACE_CONFIG_DIR": self.cfg})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.cfg, ignore_errors=True)

    def _passes(self):
        try:
            import mempalace.redact  # noqa: F401
        except ImportError:
            self.skipTest("mempalace not importable")
        return psec.strong_passes()

    def test_every_fake_is_taken_by_the_miner_rules_under_its_own_kind(self):
        # the control proves nothing unless the miner's own rules take every fake, each as its kind
        _passes, ph = self._passes()
        from mempalace.redact import redact

        for _ in range(20):
            for kind, value in psec.make_fakes().items():
                out = redact(f"value {value} end")
                self.assertNotIn(value, out, kind)
                self.assertIn(ph(kind, value), out, kind)

    def test_the_probe_transcript_prints_every_fake(self):
        fakes = psec.make_fakes()
        text = psec.probe_transcript(fakes, "s1")
        rows = [json.loads(ln) for ln in text.splitlines()]
        self.assertEqual([r["type"] for r in rows], ["user", "assistant"])
        for value in fakes.values():
            self.assertIn(value, text)

    def test_the_probe_judge_needs_this_runs_own_placeholders(self):
        _passes, ph = self._passes()
        fakes = psec.make_fakes()
        own = " ".join(ph(k, v) for k, v in fakes.items())
        self.assertEqual(psec.judge_probe([], fakes, ph)[0], "not measured")
        self.assertEqual(
            psec.judge_probe([own], fakes, ph), ("ok", "1 probe drawer(s)")
        )
        state, detail = psec.judge_probe([own + " " + fakes["aws"]], fakes, ph)
        self.assertEqual((state, detail), ("FAIL", "raw aws"))
        self.assertNotIn(fakes["aws"], detail)
        # placeholders of the right kinds but for OTHER values (an old probe's) are not this run's: FAIL
        other = " ".join(ph(k, v) for k, v in psec.make_fakes().items())
        state, detail = psec.judge_probe([other], fakes, ph)
        self.assertEqual(state, "FAIL")
        self.assertIn("no placeholder for aws,github,litellm", detail)

    def test_strong_passes_take_providers_not_the_broad_shapes(self):
        passes, ph = self._passes()
        fakes = psec.make_fakes()
        broad = (
            "Kx" + "9q" * 6 + "Zr4tLm"
        )  # a mixed-case token with no provider prefix: a broad shape
        text = f"aws {fakes['aws']} and an identifier {broad}"
        out, kinds = psec.strong_redact(text, passes, ph)
        self.assertNotIn(fakes["aws"], out)
        self.assertIn(broad, out)
        self.assertEqual(dict(kinds), {"aws": 1})

    def test_metadata_values_and_keys_are_redacted_at_any_depth(self):
        passes, ph = self._passes()
        fakes = psec.make_fakes()
        meta = {
            "a": [{"b": f"tok {fakes['github']}"}],
            "n": 3,
            fakes["aws"]: "ordinary text",
        }
        out, kinds = psec.strong_redact_value(meta, passes, ph)
        self.assertNotIn(fakes["github"], json.dumps(out))
        self.assertNotIn(fakes["aws"], json.dumps(out))
        self.assertEqual(out["n"], 3)
        self.assertEqual(dict(kinds), {"github": 1, "aws": 1})

    def test_a_closet_and_its_drawer_stay_linked_after_redaction(self):
        passes, ph = self._passes()
        aws = psec.make_fakes()["aws"]
        source = f"/home/x/notes-{aws}.md"  # a secret in the path both rows point at
        drawer_meta = {"source_file": source, "chunk_index": 0}
        closet_meta = {"source_file": source, "drawer_count": 3, "filed_at": "2026-12-13T10:00:00",
                       "normalize_version": 2, "entities": "Ada;Babbage"}
        d, dk = psec.strong_redact_value(drawer_meta, passes, ph)
        c, ck = psec.strong_redact_value(closet_meta, passes, ph)
        self.assertNotIn(aws, json.dumps(c))
        self.assertEqual(c["source_file"], d["source_file"])  # the boost key still matches the drawer
        self.assertEqual({k: v for k, v in c.items() if k != "source_file"},
                         {k: v for k, v in closet_meta.items() if k != "source_file"})
        self.assertEqual((dict(dk), dict(ck)), ({"aws": 1}, {"aws": 1}))
        # pointer lines: the drawer ids in a closet document are not touched
        doc = "drawer_jp_general_0123456789abcdef01234567|topic line\ndrawer_jp_general_89abcdef0123456789abcdef|more"
        self.assertEqual(psec.strong_redact(doc, passes, ph)[0], doc)

    def test_linked_rows_in_other_shards_are_redacted_in_the_same_run(self):
        # r2 on #388: a closet and its drawers sit in different md5 shards; the redaction of one side's
        # source_file pulls in every row sharing that raw source_file, so the link stays equal
        passes, ph = self._passes()
        aws = psec.make_fakes()["aws"]
        source = f"/home/x/notes-{aws}.md"
        closet = ("c1", "w", "pointer line", {"source_file": source, "drawer_count": 2}, "a", "b", "c")
        drawers = [(f"d{i}", "w", "plain text", {"source_file": source}, "a", "b", "c") for i in range(2)]
        other = ("d9", "w", "plain text", {"source_file": "/home/x/other.md"}, "a", "b", "c")

        class Conn:
            def __init__(self):
                self.queries = []

            def execute(self, sql, params=None):
                self.queries.append(sql)
                table = next(t for t in psec.TABLES if f" FROM {t} " in sql)
                rows = {"mempalace_closets": [closet], "mempalace_drawers": drawers + [other]}.get(table, [])
                want, after, limit = set(params[0]), params[1], params[2]
                hits = [r for r in rows if r[3].get("source_file") in want and r[0] > after][:limit]
                return mock.Mock(fetchall=lambda: hits)

        links = set()
        hit = psec._judge("mempalace_closets", closet, passes, ph, links)  # today's shard held only the closet
        self.assertEqual(links, {source})
        extra = psec.linked_rows(Conn(), [hit], links, passes, ph)
        self.assertEqual(sorted((r[0], r[1]) for r in extra), [("mempalace_drawers", "d0"), ("mempalace_drawers", "d1")])
        sources = {r[4]["source_file"] for r in [hit] + extra}
        self.assertEqual(len(sources), 1)  # one placeholder on both sides: the link holds
        self.assertNotIn(aws, next(iter(sources)))

    def test_a_large_link_group_is_capped_and_reported(self):
        # r3 on #388: one secret-bearing source_file must not pull an unbounded group past the budget
        passes, ph = self._passes()
        aws = psec.make_fakes()["aws"]
        source = f"/home/x/notes-{aws}.md"
        many = [(f"d{i:05d}", "w", "plain", {"source_file": source}, "a", "b", "c") for i in range(60)]

        class Conn:
            def execute(self, sql, params=None):
                table = next(t for t in psec.TABLES if f" FROM {t} " in sql)
                rows = many if table == "mempalace_drawers" else []
                after, limit = params[1], params[2]
                got = [r for r in rows if r[0] > after][:limit]
                return mock.Mock(fetchall=lambda: got)

        progress = {}
        with mock.patch.object(psec, "LINK_ROWS_MAX", 25), mock.patch.object(psec, "PAGE", 10):
            out = psec.linked_rows(Conn(), [], {source}, passes, ph, None, progress)
        self.assertEqual(len(out), 25)
        self.assertTrue(progress["links_deferred"])
        text = psec.coverage_text({"rows": 4, "stopped": False, "complete": True, "links_deferred": True}, (0, 2))
        self.assertIn("left to their own shards", text)
        progress = {}
        out = psec.linked_rows(Conn(), [], {source}, passes, ph, time.monotonic() - 1, progress)
        self.assertEqual((out, progress["links_deferred"]), ([], True))  # past the budget: nothing pulled in

    def test_a_side_left_raw_converges_on_its_own_shard_scan(self):
        # r3 on #388: if the drawer's compare-and-set failed while its closet committed, the drawer's own shard
        # scan later redacts it to the same placeholder, so the link is equal again
        passes, ph = self._passes()
        aws = psec.make_fakes()["aws"]
        source = f"/home/x/notes-{aws}.md"
        closet_new = psec._judge(
            "mempalace_closets", ("c1", "w", "x", {"source_file": source}, "a", "b", "c"), passes, ph
        )[4]
        drawer_hit = psec._judge(
            "mempalace_drawers", ("d1", "w", "x", {"source_file": source}, "a", "b", "c"), passes, ph
        )
        self.assertEqual(drawer_hit[4]["source_file"], closet_new["source_file"])
        self.assertNotIn(aws, closet_new["source_file"])

    def test_no_link_query_when_no_source_file_changed(self):
        passes, ph = self._passes()
        conn = mock.Mock()
        self.assertEqual(psec.linked_rows(conn, [], set(), passes, ph), [])
        conn.execute.assert_not_called()

    def test_a_redacted_key_never_overwrites_another(self):
        passes, ph = self._passes()
        aws = psec.make_fakes()["aws"]
        placeholder_key = ph("aws", aws)
        out, _k = psec.strong_redact_value(
            {placeholder_key: "kept", aws: "also kept"}, passes, ph
        )
        self.assertEqual(sorted(out.values()), ["also kept", "kept"])

    def test_a_wing_shaped_like_a_secret_never_reaches_the_line(self):
        passes, ph = self._passes()
        aws = psec.make_fakes()["aws"]
        text = psec.assess(
            {(aws, "aws"): 1}, 0, 0, 10, 5, 0, ("ok", "x"), False, None, 0, passes, ph
        )
        self.assertNotIn(aws, text)
        self.assertIn("<wing name holds a secret shape>", text)

    def test_the_line(self):
        ok = ("ok", "1 probe drawer(s)")
        cases = {
            "ok": psec.assess({}, 0, 0, 100, 50, 0, ok, False),
            "warn_hits": psec.assess(
                {("money", "aws"): 2}, 0, 0, 100, 50, 0, ok, False
            ),
            "warn_probe": psec.assess(
                {}, 0, 0, 100, 50, 0, ("not measured", "mining paused"), False
            ),
            "warn_left": psec.assess({}, 0, 0, 100, 50, 0, ok, False, None, 2),
            "fail_miner": psec.assess({}, 0, 0, 100, 50, 0, ("FAIL", "raw aws"), False),
            "fail_left": psec.assess({("jp", "pem"): 1}, 0, 1, 100, 50, 0, ok, True),
            "fail_error": psec.assess(
                {}, 0, 0, 0, 0, 0, ("not measured", "x"), False, "OperationalError"
            ),
        }
        for name, text in cases.items():
            self.assertRegex(text, SHAPE, name)
        self.assertIn(" ok · ", cases["ok"])
        self.assertIn("miner redaction: ok", cases["ok"])
        self.assertIn(" warn · ", cases["warn_hits"])
        self.assertIn("money (aws×2)", cases["warn_hits"])
        self.assertIn("PALACE_SECRETS_REDACT=1", cases["warn_hits"])
        self.assertIn(
            "miner redaction: not measured (mining paused)", cases["warn_probe"]
        )
        self.assertIn(" warn · ", cases["warn_left"])
        self.assertIn("2 probe leftover(s)", cases["warn_left"])
        self.assertIn(" fail · ", cases["fail_miner"])
        self.assertIn(" fail · ", cases["fail_left"])
        self.assertIn("1 NOT redacted", cases["fail_left"])
        self.assertIn(" fail · ", cases["fail_error"])

    def test_the_skip_reason_is_never_echoed(self):
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(
                psec,
                "_daemon",
                return_value=(200, {"skipped": True, "reason": "anything at all"}),
            ),
        ):
            _f, path, early = psec.probe_start("k", Path(d))
            self.assertEqual(early, ("not measured", "mining paused"))
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")

    def test_no_credential_shaped_literal_in_the_check(self):
        # the strong passes (provider shapes, keys) find nothing in the source: every fake is assembled at run time
        passes, ph = self._passes()
        src = (CHECKS / "palace_secrets.py").read_text(encoding="utf-8")
        self.assertEqual(dict(psec.strong_redact(src, passes, ph)[1]), {})

    def test_probe_rows_are_judged_never_redacted(self):
        pdir = Path("/x/palace_probe/probe")
        meta = {"source_file": "/x/palace_probe/probe/s.jsonl"}
        far = {"source_file": "/x/palaceXprobe/probe/s.jsonl"}
        own = ("mempalace_drawers", "d1", "palace_probe", "", meta, {}, ())
        other = ("mempalace_drawers", "d2", "jp", "", far, {}, ())
        private = ("mempalace_private_drawers", "d3", "palace_probe", "", meta, {}, ())
        self.assertTrue(psec._is_probe_row(own, pdir))
        self.assertFalse(psec._is_probe_row(other, pdir))
        # a private row is never exempt: the probe cleanup does not reach that table
        self.assertFalse(psec._is_probe_row(private, pdir))

    def test_drawer_cleanup_matches_the_probe_dir_literally(self):
        # "_" and "%" in the path must not act as wildcards (LIKE would delete unrelated drawers)
        seen = {}

        class Conn:
            def execute(self, sql, params):
                seen["sql"], seen["params"] = sql, params
                return mock.Mock(fetchall=list)

        self.assertEqual(
            psec.probe_cleanup(Conn(), "k", Path("/tmp/palace_probe/probe")), 0
        )
        self.assertIn("starts_with(", seen["sql"])
        self.assertNotIn("LIKE", seen["sql"])
        self.assertEqual(seen["params"], ("palace_probe", "/tmp/palace_probe/probe/", None))

    def test_drawer_cleanup_is_index_served(self):
        # 4d141a62: starts_with() alone scanned every drawer per run (7.9 s warm, into the timeout cold). The
        # prefix match is ANDed with the probe wing (wing index), and this run's transcript is matched exactly
        # (source_file index) in any wing.
        seen = {}

        class Conn:
            def execute(self, sql, params):
                seen["sql"], seen["params"] = sql, params
                return mock.Mock(fetchall=list)

        mine = Path("/tmp/palace_probe/probe/0123abcd.jsonl")
        self.assertEqual(psec.probe_cleanup(Conn(), "k", mine.parent, mine), 0)
        sql = " ".join(seen["sql"].split())
        self.assertIn("(wing = %s AND starts_with(metadata->>'source_file', %s))", sql)
        self.assertIn("OR metadata->>'source_file' = %s", sql)
        self.assertEqual(seen["params"], (psec.PROBE_WING, "/tmp/palace_probe/probe/", str(mine)))

    @unittest.skipUnless(
        tuple(int(x) for x in __import__("sqlite3").sqlite_version.split(".")[:2]) >= (3, 38),
        "sqlite >= 3.38 for ->>",
    )
    def test_drawer_cleanup_deletes_exactly_the_probe_rows(self):
        # #359 r1 finding 3: the cleanup's own SQL text, run against rows in and out of the probe wing (sqlite with
        # starts_with registered; %s -> ?), and the DELETE calls it makes.
        import sqlite3

        pdir = Path("/tmp/palace_probe/probe")
        mine = pdir / "0123abcd.jsonl"
        rows = {
            "in-wing-past-run": (psec.PROBE_WING, f"{pdir}/9999.jsonl"),  # a crash's leftover: deleted
            "in-wing-this-run": (psec.PROBE_WING, str(mine)),
            "other-wing-this-run": ("jp", str(mine)),  # this run's file mined elsewhere: deleted by exact path
            "other-wing-past-run": ("jp", f"{pdir}/9999.jsonl"),  # the stated limit: not reached
            "in-wing-other-dir": (psec.PROBE_WING, "/home/x/notes.jsonl"),
            "lookalike-dir": (psec.PROBE_WING, f"{pdir}x/1.jsonl"),  # "probex/" is not "probe/"
            "wildcard-chars": (psec.PROBE_WING, "/tmp/palaceXprobe/probe/1.jsonl"),  # "_" is literal
            "unrelated": ("jp", "/home/x/y.md"),
        }
        db = sqlite3.connect(":memory:")
        db.create_function("starts_with", 2, lambda s, p: s is not None and s.startswith(p))
        db.execute("CREATE TABLE mempalace_drawers (id TEXT, wing TEXT, metadata TEXT)")
        for did, (wing, sf) in rows.items():
            db.execute("INSERT INTO mempalace_drawers VALUES (?, ?, ?)", (did, wing, json.dumps({"source_file": sf})))

        class Conn:
            def execute(self, sql, params):
                return db.execute(sql.replace("%s", "?"), params)

        deleted = []

        def daemon(method, path, key, *a, **k):
            deleted.append((method, path))
            if method == "DELETE" and path.startswith("/memory/"):
                db.execute("DELETE FROM mempalace_drawers WHERE id = ?", (path[len("/memory/"):],))
            return 200, {}

        with mock.patch.object(psec, "_daemon", daemon):
            self.assertEqual(psec.probe_cleanup(Conn(), "k", pdir, mine), 0)
        # the survivors by id first, so a predicate that deletes too much goes red here (#359 ruling 7223457454)
        survivors = sorted(r[0] for r in db.execute("SELECT id FROM mempalace_drawers"))
        self.assertEqual(
            survivors,
            sorted(["other-wing-past-run", "in-wing-other-dir", "lookalike-dir", "wildcard-chars", "unrelated"]),
        )
        self.assertEqual(
            sorted(deleted),
            sorted(("DELETE", f"/memory/{d}") for d in ("in-wing-past-run", "in-wing-this-run", "other-wing-this-run")),
        )

    def test_the_probe_always_mines_into_its_wing(self):
        # the invariant probe_cleanup relies on: probe_start, the only writer under pdir, mines with PROBE_WING.
        # The wing the probe REQUESTS is the instrument on this side of the daemon boundary; that the daemon files
        # a mine under the requested wing is the daemon's own contract, tested with the daemon.
        posts = []

        def daemon(method, path, key, body=None, *a, **k):
            posts.append((method, path, body))
            return 200, {}

        with tempfile.TemporaryDirectory() as d, mock.patch.object(psec, "_daemon", daemon):
            _fakes, path, _early = psec.probe_start("k", Path(d))
            self.assertEqual(path.parent, Path(d))
        mines = [b for m, p, b in posts if (m, p) == ("POST", "/mine")]
        self.assertEqual(len(mines), 1)
        self.assertEqual(mines[0]["wing"], psec.PROBE_WING)
        self.assertEqual(mines[0]["dir"], str(path))

    def test_cleanup_that_cannot_look_counts_as_left(self):
        class Broken:
            def execute(self, *_a):
                raise RuntimeError("connection is closed")

        self.assertEqual(psec.probe_cleanup(Broken(), "k", Path("/p")), 1)

    def test_probe_files_go_without_a_database(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a.jsonl").write_text("x")
            (Path(d) / "b.jsonl").write_text("x")
            self.assertEqual(psec.probe_files_cleanup(Path(d)), 0)
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_old_backups_of_both_formats_are_pruned(self):
        with tempfile.TemporaryDirectory() as d:
            old = time.time() - (psec.BACKUP_DAYS + 1) * 86400
            for name in ("old.jsonl", "old.copy", "new.jsonl"):
                f = Path(d) / name
                f.write_text("x")
                if name.startswith("old"):
                    os.utime(f, (old, old))
            psec.prune_backups(Path(d))
            self.assertEqual(sorted(x.name for x in Path(d).iterdir()), ["new.jsonl"])


class _PageConn:
    """Serves keyset pages of (id, wing, document, metadata, md5, md5, md5) per table, whole or one md5 shard; counts
    page reads. ``on_page(n, tables)`` runs before each page (to move a clock or add drawers)."""

    def __init__(self, tables, on_page=None):
        self.tables, self.pages, self.on_page = tables, 0, on_page

    @staticmethod
    def shard_of(did, n):
        import hashlib

        return hashlib.md5(did.encode()).digest()[0] % n

    def execute(self, sql, params=None):
        table = next(t for t in self.tables if f" FROM {t} " in sql)
        self.pages += 1
        if self.on_page:
            self.on_page(self.pages, self.tables)
        if len(params) == 4:
            after, n, k, limit = params
            keep = lambda did: self.shard_of(did, n) == k
        else:
            (after, limit), keep = params, (lambda did: True)
        rows = sorted((r for r in self.tables[table] if r[0] > after and keep(r[0])), key=lambda r: r[0])[:limit]
        return mock.Mock(fetchall=lambda: rows)


class PalaceSecretsScanShards(unittest.TestCase):
    """palace-secrets scans one md5 shard of the drawers a day and stops itself at a budget (Flow 49bccf86: the whole
    palace in one run outgrew the unit timeout; killed, it wrote no line from 12-12 on)."""

    @staticmethod
    def _rows(prefix, n):
        return [(f"{prefix}{i:03d}", "w", "plain text", {}, "a", "b", "c") for i in range(n)]

    def _conn(self, on_page=None, n_shared=40, n_private=12, n_closets=6):
        tables = {
            "mempalace_drawers": self._rows("d", n_shared),
            "mempalace_private_drawers": self._rows("p", n_private),
            "mempalace_closets": self._rows("c", n_closets),
        }
        return _PageConn(tables, on_page)

    def _scan(self, conn, shard=None, stop_at=None, progress=None):
        progress = {} if progress is None else progress
        seen = []

        def judge(text, passes, ph):
            return text, collections.Counter()

        with mock.patch.object(psec, "PAGE", 5), mock.patch.object(psec, "strong_redact", judge), mock.patch.object(
            psec, "strong_redact_value", lambda v, passes, ph: (v, collections.Counter())
        ):
            list(psec.scan(conn, None, None, shard, stop_at, progress))
        return progress, seen

    def test_the_whole_palace_without_a_shard(self):
        progress, _ = self._scan(self._conn())
        self.assertEqual(progress, {"rows": 58, "stopped": False, "complete": True})

    def test_every_table_with_document_text_is_scanned(self):
        # closets hold document text and an embedding like drawers; a closet row was the one copy no check read
        self.assertEqual(
            set(psec.TABLES), {"mempalace_drawers", "mempalace_private_drawers", "mempalace_closets"}
        )
        progress, _ = self._scan(self._conn(n_shared=0, n_private=0, n_closets=6))
        self.assertEqual((progress["rows"], progress["complete"]), (6, True))

    def test_the_tables_run_smallest_first(self):
        # closets first, then private drawers, then drawers: a priority for the small tables (a budget stop can
        # still fall inside one)
        self.assertEqual(psec.TABLES, ("mempalace_closets", "mempalace_private_drawers", "mempalace_drawers"))

    def test_the_shards_of_n_days_cover_every_drawer_once(self):
        for n in (1, 2, 3, 7):
            total = 0
            for k in range(n):
                conn = self._conn()
                progress, _ = self._scan(conn, (k, n))
                self.assertTrue(progress["complete"])
                total += progress["rows"]
            self.assertEqual(total, 58, n)

    def test_a_shard_is_the_same_drawers_however_drawers_arrive(self):
        def grow(n, tables):
            tables["mempalace_drawers"].append((f"d{500 + n:03d}", "w", "new", {}, "a", "b", "c"))

        conn = self._conn()
        want = {r[0] for r in conn.tables["mempalace_drawers"] if _PageConn.shard_of(r[0], 2) == 0}
        progress, _ = self._scan(self._conn(on_page=grow), (0, 2))
        self.assertTrue(progress["complete"])
        self.assertGreaterEqual(progress["rows"], len(want))  # every member, plus new ones that fall in it

    def test_a_scan_stops_at_a_page_boundary_past_its_budget(self):
        clock = [0.0]
        conn = self._conn(on_page=lambda n, _t: clock.__setitem__(0, n * 10.0))
        with mock.patch.object(psec.time, "monotonic", lambda: clock[0]):
            progress, _ = self._scan(conn, stop_at=15.0)
        # the budget stops at a page boundary inside the second table: no table is promised completion
        self.assertEqual(progress, {"rows": 6, "stopped": True, "complete": False})

    def test_a_scan_that_raises_midway_is_not_complete(self):
        def boom(n, _t):
            if n == 2:
                raise RuntimeError("connection lost")

        progress = {}
        with self.assertRaises(RuntimeError):
            self._scan(self._conn(on_page=boom), progress=progress)
        self.assertEqual((progress["complete"], progress["stopped"]), (False, False))
        self.assertIn("interrupted", psec.coverage_text(progress, (0, 2)))

    def test_the_shard_follows_the_utc_day(self):
        days = {psec.today_shard(3)}
        with mock.patch.object(psec.dt, "datetime") as fake:
            for ordinal in (739000, 739001, 739002):
                fake.now.return_value.date.return_value.toordinal.return_value = ordinal
                days.add(psec.today_shard(3))
        self.assertEqual(days, {0, 1, 2})

    def test_settings_are_clamped(self):
        for raw, want in ((None, 5400), ("x", 5400), ("0", 600), ("86400", 5400), ("1800", 1800)):
            with mock.patch.dict(os.environ, {} if raw is None else {"PALACE_SECRETS_SCAN_BUDGET_S": raw}):
                if raw is None:
                    os.environ.pop("PALACE_SECRETS_SCAN_BUDGET_S", None)
                self.assertEqual(psec.scan_budget(), want, raw)
        for raw, want in (("0", 1), ("1000", 64), ("3", 3), ("x", 2)):
            with mock.patch.dict(os.environ, {"PALACE_SECRETS_SHARDS": raw}):
                self.assertEqual(psec._env_int("PALACE_SECRETS_SHARDS", 2, 1, 64), want, raw)

    def test_coverage_says_what_happened(self):
        done = {"rows": 300, "stopped": False, "complete": True}
        self.assertIsNone(psec.coverage_text(done, None))
        self.assertIn("shard 2 of 3", psec.coverage_text(done, (1, 3)))
        self.assertIn("read to its end (300 drawers)", psec.coverage_text(done, (1, 3)))
        stopped = {"rows": 1200, "stopped": True, "complete": False}
        self.assertIn("stopped at its", psec.coverage_text(stopped, (0, 2)))
        self.assertIn("1,200 drawers", psec.coverage_text(stopped, (0, 2)))

    def test_a_partial_scan_is_a_warn_that_says_so(self):
        ok = ("ok", "1 probe drawer(s)")
        cov = psec.coverage_text({"rows": 1200, "stopped": True, "complete": False}, (0, 2))
        out = psec.assess({}, 0, 0, 1200, 50, 0, ok, True, None, 0, None, None, cov, True)
        self.assertTrue(out.startswith("CHECK palace-secrets warn"), out)
        self.assertIn("scan stopped at its", out)
        whole = psec.assess({}, 0, 0, 1200, 50, 0, ok, True, None, 0, None, None,
                            psec.coverage_text({"rows": 1200, "stopped": False, "complete": True}, (0, 2)), False)
        self.assertTrue(whole.startswith("CHECK palace-secrets ok"), whole)
        self.assertIn("shard 1 of 2", whole)

    def test_a_closet_is_never_left_to_the_probe_cleanup(self):
        # the cleanup deletes shared drawers only, so a closet in the probe wing under the probe dir is redacted
        pdir, path = Path("/x/palace_probe/probe"), Path("/x/palace_probe/probe/run.jsonl")
        meta = {"source_file": str(path)}
        closet = ("mempalace_closets", "c1", psec.PROBE_WING, "", meta, {}, ())
        self.assertFalse(psec._is_probe_row(closet, pdir, path))

    def test_only_rows_the_probe_cleanup_deletes_are_left_unredacted(self):
        pdir, path = Path("/x/palace_probe/probe"), Path("/x/palace_probe/probe/run.jsonl")
        old = {"source_file": "/x/palace_probe/probe/old.jsonl"}
        own = {"source_file": str(path)}
        self.assertTrue(psec._is_probe_row(("mempalace_drawers", "d1", psec.PROBE_WING, "", old, {}, ()), pdir))
        # an earlier run's transcript filed outside the probe wing: the cleanup never reaches it, so redact it
        self.assertFalse(psec._is_probe_row(("mempalace_drawers", "d2", "jp", "", old, {}, ()), pdir, path))
        # this run's own transcript, wherever it was filed: the cleanup deletes it by its exact path
        self.assertTrue(psec._is_probe_row(("mempalace_drawers", "d3", "jp", "", own, {}, ()), pdir, path))

    def test_the_unit_leaves_room_after_the_budget_and_writes_the_line_of_a_stopped_run(self):
        unit = (CHECKS.parent / "systemd" / "palace-check-palace-secrets.service.in").read_text(encoding="utf-8")
        start = int(re.search(r"^TimeoutStartSec=(\d+)min$", unit, re.MULTILINE).group(1))
        self.assertGreaterEqual(start * 60 - psec.SCAN_BUDGET_MAX_S, 30 * 60)  # any accepted budget fits
        execs = re.findall(r"^Exec(Start|StopPost)=(.+)$", unit, re.MULTILINE)
        self.assertEqual([k for k, _ in execs], ["Start", "StopPost"])
        self.assertEqual(execs[1][1], execs[0][1] + " --stopped")  # the same interpreter and script


class PalaceSecretsBody(unittest.TestCase):
    """body() with every outside call stubbed, and the ExecStopPost line of a run systemd stopped."""

    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.state, True)
        self.lines, self.cleaned = [], []
        patches = [
            mock.patch.dict(os.environ, {"PALACE_SECRETS_STATE_DIR": str(self.state), "PALACE_SECRETS_REDACT": "1"}),
            mock.patch.dict(sys.modules, {"psycopg": mock.MagicMock()}),
            mock.patch.object(psec, "read_var", lambda *a: "x"),
            mock.patch.object(psec, "strong_passes", lambda: (None, None)),
            mock.patch.object(psec, "probe_start", lambda key, pdir: ({}, None, ("not measured", "stub"))),
            mock.patch.object(psec, "entity_scan", lambda *a: (0, 0, 0, 0)),
            mock.patch.object(psec, "probe_cleanup", lambda *a: self.cleaned.append(1) or 0),
            mock.patch.object(psec, "emit", lambda name, text: self.lines.append(text)),
            mock.patch.object(psec, "redact_rows", lambda conn, mine, bdir: (1, 0)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _scan(complete=True, stopped=False):
        def fake(conn, passes, ph, shard, stop_at, progress, links=None):
            progress.update(rows=4, stopped=stopped, complete=complete)
            yield ("mempalace_drawers", "d001", "w", "x", {}, collections.Counter({"aws": 1}), ("a", "b", "c"))

        return fake

    def test_a_run_reports_its_shard_and_cleans_up(self):
        with mock.patch.object(psec, "scan", self._scan()), mock.patch.object(psec, "SHARDS", 2):
            psec.body()
        self.assertEqual(len(self.lines), 1)
        self.assertIn("read to its end (4 drawers)", self.lines[0])
        self.assertIn("1 redacted", self.lines[0])
        self.assertEqual(self.cleaned, [1])

    def test_linked_rows_join_the_same_redaction(self):
        source = "/home/x/notes.md"

        def scan_with_link(conn, passes, ph, shard, stop_at, progress, links=None):
            progress.update(rows=1, stopped=False, complete=True)
            links.add(source)
            yield ("mempalace_closets", "c1", "w", "x", {}, collections.Counter({"aws": 1}), ("a", "b", "c"))

        partner = ("mempalace_drawers", "d1", "w", "x", {}, collections.Counter({"aws": 1}), ("a", "b", "c"))
        asked, redacted = [], []

        def linked(conn, found, links, passes, ph, stop_at=None, progress=None):
            asked.append(set(links))
            return [partner]

        def redact(conn, mine, bdir):
            redacted.extend((r[0], r[1]) for r in mine)
            return len(mine), 0

        with mock.patch.object(psec, "scan", scan_with_link), mock.patch.object(
            psec, "linked_rows", linked
        ), mock.patch.object(psec, "redact_rows", redact):
            psec.body()
        self.assertEqual(asked, [{source}])
        self.assertEqual(redacted, [("mempalace_closets", "c1"), ("mempalace_drawers", "d1")])

    def test_a_run_stopped_by_its_budget_is_a_warn(self):
        with mock.patch.object(psec, "scan", self._scan(complete=False, stopped=True)):
            psec.body()
        self.assertTrue(self.lines[0].startswith("CHECK palace-secrets warn"), self.lines[0])
        self.assertIn("stopped at its", self.lines[0])

    def _stopped(self, invocation, result, code="killed", status="TERM"):
        env = {"INVOCATION_ID": invocation, "SERVICE_RESULT": result, "EXIT_CODE": code, "EXIT_STATUS": status}
        with mock.patch.dict(os.environ, env), mock.patch.object(
            psec, "run", lambda name, body: self.fail("--stopped ran the check")
        ):
            self.assertEqual(psec.main(["--stopped"]), 0)

    def test_a_run_leaves_a_receipt_and_its_stop_post_stays_silent(self):
        with mock.patch.object(psec, "scan", self._scan()), mock.patch.dict(os.environ, {"INVOCATION_ID": "inv1"}):
            psec.main([])
        self.assertEqual(len(self.lines), 1)
        self.assertEqual((self.state / "run" / "line-written").read_text(encoding="ascii"), "inv1")
        self._stopped("inv1", "signal")  # even a signal after the line: the line stands
        self.assertEqual(len(self.lines), 1)

    def test_an_invocation_with_no_receipt_gets_a_fail_line(self):
        psec.write_receipt("an-earlier-run")
        for result, advice in (("timeout", "PALACE_SECRETS_SHARDS"), ("signal", "journal"), ("success", "journal")):
            self.lines.clear()
            self._stopped("inv2", result)
            self.assertEqual(len(self.lines), 1, result)
            self.assertTrue(self.lines[0].startswith("CHECK palace-secrets fail"), self.lines[0])
            self.assertIn("scan completion not confirmed", self.lines[0])
            self.assertIn(advice, self.lines[0])

    def test_outside_systemd_only_success_counts_as_a_line(self):
        self._stopped("", "success", "exited", "0")
        self.assertEqual(self.lines, [])
        self._stopped("", "timeout")
        self.assertEqual(len(self.lines), 1)

    def test_the_stopped_line_carries_only_systemds_words(self):
        text = psec.stopped_line("", "timeout;rm -rf /", "killed\n", "TERM$(x)")
        said = re.search(r"service ended \((.*?)\) with", text).group(1)
        self.assertEqual(said, "timeoutrm -rf killed TERMx")  # letters, digits, space, - and _ only
        self.assertIn("no result", psec.stopped_line("x", "", "", ""))


class PalaceSecretsProbeWait(unittest.TestCase):
    """A not-measured miner control says what the wait saw at its deadline (counts only)."""

    def _wait(self, rows):
        conn = mock.MagicMock()
        with mock.patch.object(psec, "_rows_for", return_value=rows), mock.patch.object(psec.time, "sleep"), \
                mock.patch.object(psec.time, "time", side_effect=[0, 0, 10**9]):
            return psec.probe_wait(conn, Path("/p/x.jsonl"), {}, None, deadline=1)

    def test_not_mined(self):
        state, why = self._wait([])
        self.assertEqual(state, "not measured")
        self.assertIn("not mined: 0 drawers", why)

    def test_fewer_chunks_than_chunk_total(self):
        state, why = self._wait([("d1", "doc", "{}", 2)])
        self.assertEqual(state, "not measured")
        self.assertIn("1 of 2 chunk(s) filed", why)

    def test_drawers_without_chunk_total(self):
        self.assertIn("1 drawer(s) without chunk_total", self._wait([("d1", "doc", "{}", None)])[1])

    def test_all_filed_but_not_stable_names_the_unmet_condition(self):
        # review #344 r1 (2): the deadline expired on stability, not on the count
        # (4d141a62: the wait always takes two reads, so "not stable" now means the count changed between them)
        first = [("d1", "doc", "{}", 2), ("d2", "doc", "{}", 2)]
        second = first + [("d3", "doc", "{}", 3)]
        with mock.patch.object(psec, "_rows_for", side_effect=[first, second]), mock.patch.object(psec.time, "sleep"), \
                mock.patch.object(psec.time, "time", return_value=10**9):   # past the deadline throughout
            state, why = psec.probe_wait(mock.MagicMock(), Path("/p/x.jsonl"), {}, None, deadline=1)
        self.assertEqual(state, "not measured")
        self.assertIn("3 of 3 filed, count not yet stable", why)

    def test_a_slow_first_read_still_gets_its_second_read(self):
        # CodeRabbit #364: a time floor let a first query slower than the floor end the wait after one read
        rows = [("d1", "doc", "{}", 1)]
        clock = iter([5000, 5000 + 120, 5000 + 130, 5000 + 140, 5000 + 150])   # the first read takes 120 s
        judged = ("ok", "judged")
        with mock.patch.object(psec, "_rows_for", return_value=rows) as reads, mock.patch.object(psec.time, "sleep"), \
                mock.patch.object(psec.time, "time", side_effect=lambda: next(clock)), \
                mock.patch.object(psec, "judge_probe", return_value=judged):
            got = psec.probe_wait(mock.MagicMock(), Path("/p/x.jsonl"), {}, None, deadline=1)
        self.assertEqual(got, judged)
        self.assertEqual(reads.call_count, 2)

    def test_a_deadline_the_scan_used_up_still_reads_a_filed_probe(self):
        # 4d141a62, 2026-11-28 15:08: the deadline is set before the scan of 1.58 M drawers (~28 min), so it had
        # passed when probe_wait began; the loop never read once and said "not mined: 0 drawers" while the probe had
        # been filed 41 s into the run. A probe that is filed must be judged however late the wait starts.
        rows = [("d1", "doc", "{}", 1)]
        clock = iter(range(5000, 5000 + 1000, 10))   # starts 4,999 s after the deadline; 10 s per call
        judged = ("ok", "judged")
        with mock.patch.object(psec, "_rows_for", return_value=rows) as reads, \
                mock.patch.object(psec.time, "sleep"), mock.patch.object(psec.time, "time", side_effect=lambda: next(clock)), \
                mock.patch.object(psec, "judge_probe", return_value=judged):
            got = psec.probe_wait(mock.MagicMock(), Path("/p/x.jsonl"), {}, None, deadline=1)
        self.assertEqual(got, judged)
        self.assertEqual(reads.call_count, 2)   # two reads: the stability rule, no more

    def test_a_late_wait_with_nothing_filed_still_ends_promptly(self):
        """Control: the floor is two reads, not a second full wait."""
        clock = iter(range(5000, 5000 + 1000, 10))
        with mock.patch.object(psec, "_rows_for", return_value=[]) as reads, mock.patch.object(psec.time, "sleep"), \
                mock.patch.object(psec.time, "time", side_effect=lambda: next(clock)):
            state, why = psec.probe_wait(mock.MagicMock(), Path("/p/x.jsonl"), {}, None, deadline=1)
        self.assertEqual(state, "not measured")
        self.assertIn("not mined: 0 drawers", why)
        self.assertLessEqual(reads.call_count, 4)

    def test_an_ok_probe_names_its_lane_the_backlog_and_the_request_path_instrument(self):
        # review #344 r1 (1)+(3): the probe lane (p-1 since Flow 31d7d1dc, p1 before) hides the p2 backlog unless
        # the line names it; the request path is
        # the daemon watchdog's job, not this probe's
        txt = psec.lane_text({"queued_by_priority": {"2": 14, "-1": 0}, "oldest_waiting_s": {"2": 1800},
                              "queue_read_errors": 0})
        self.assertEqual(txt, "probe lane p-1 · queue depth 14 · oldest p2 item waiting 1800s · request path: daemon watchdog")
        self.assertIn("no p2 item waiting", psec.lane_text({"queued_by_priority": {}, "oldest_waiting_s": {}, "queue_read_errors": 0}))
        self.assertIn("queue: unavailable (incomplete status)", psec.lane_text(None))
        self.assertTrue(psec.lane_text(None).startswith("probe lane p-1 · "))
        out = psec.assess({}, 0, 0, 10, 0, 0, ("ok", txt), True)
        self.assertIn("miner redaction: ok (probe lane p-1 · queue depth 14", out)

    def test_an_unavailable_queue_snapshot_is_warn_never_depth_0(self):
        # review #344 r2: a 503 (or timeout, or a body without the fields) must not read as an empty queue
        import urllib.error
        err = urllib.error.HTTPError("http://x/mine/status", 503, "unavailable", {}, None)
        with mock.patch.object(psec, "_daemon", side_effect=err):
            body, why = psec.queue_status("k")
        self.assertIsNone(body)
        self.assertEqual(why, "HTTP 503")
        with mock.patch.object(psec, "_daemon", side_effect=TimeoutError()):
            self.assertEqual(psec.queue_status("k")[1], "TimeoutError")
        with mock.patch.object(psec, "_daemon", return_value=(200, {})):
            self.assertEqual(psec.queue_status("k")[1], "incomplete status")
        txt = psec.lane_text(None, "HTTP 503")
        self.assertNotIn("depth 0", txt)
        self.assertIn("queue: unavailable (HTTP 503)", txt)
        out = psec.assess({}, 0, 0, 10, 0, 0, ("ok", txt), True)
        self.assertTrue(out.startswith("CHECK palace-secrets warn"), out)
        ok = psec.lane_text({"queued_by_priority": {"2": 0}, "oldest_waiting_s": {}, "queue_read_errors": 0})
        self.assertTrue(psec.assess({}, 0, 0, 10, 0, 0, ("ok", ok), True).startswith("CHECK palace-secrets ok"))

    def test_an_incomplete_queue_status_is_unavailable_and_warn(self):
        # review #344 r3: oldest_waiting_s missing or non-numeric must not read ok
        for body in ({"queued_by_priority": {"2": 3}},
                     {"queued_by_priority": {"2": 3}, "oldest_waiting_s": {"2": "soon"}},
                     {"queued_by_priority": {"2": "3"}, "oldest_waiting_s": {"2": 10}},
                     {"queued_by_priority": {"2": True}, "oldest_waiting_s": {}}):
            with mock.patch.object(psec, "_daemon", return_value=(200, body)):
                got, why = psec.queue_status("k")
            self.assertIsNone(got, body)
            self.assertEqual(why, "incomplete status")
            txt = psec.lane_text(body)
            self.assertIn("queue: unavailable (incomplete status)", txt)
            self.assertTrue(psec.assess({}, 0, 0, 10, 0, 0, ("ok", txt), True).startswith("CHECK palace-secrets warn"))

    def test_a_priority_with_entries_needs_an_oldest_wait(self):
        # review #344 r4: p2 has entries but no oldest wait: incomplete, never ok
        for body in ({"queued_by_priority": {"2": 3}, "oldest_waiting_s": {}, "queue_read_errors": 0},
                     {"queued_by_priority": {"1": 1, "2": 3}, "oldest_waiting_s": {"1": 5}, "queue_read_errors": 0},
                     {"queued_by_priority": {"2": 3}, "oldest_waiting_s": {"2": 9}}):
            with mock.patch.object(psec, "_daemon", return_value=(200, body)):
                self.assertEqual(psec.queue_status("k"), (None, "incomplete status"), body)
            txt = psec.lane_text(body)
            self.assertIn("queue: unavailable (incomplete status)", txt)
            self.assertTrue(psec.assess({}, 0, 0, 10, 0, 0, ("ok", txt), True).startswith("CHECK palace-secrets warn"))
        whole = {"queued_by_priority": {"1": 0, "2": 3}, "oldest_waiting_s": {"2": 9}, "queue_read_errors": 0}
        self.assertIsNone(psec.queue_gap(whole))

    def test_queue_read_errors_are_unavailable_and_warn(self):
        # review #344 r4: an unreadable queue file must not read as an empty queue
        body = {"queued_by_priority": {}, "oldest_waiting_s": {}, "queue_read_errors": 1}
        with mock.patch.object(psec, "_daemon", return_value=(200, body)):
            self.assertEqual(psec.queue_status("k"), (None, "1 read errors"))
        txt = psec.lane_text(body)
        self.assertIn("queue: unavailable (1 read errors)", txt)
        self.assertNotIn("depth 0", txt)
        self.assertTrue(psec.assess({}, 0, 0, 10, 0, 0, ("ok", txt), True).startswith("CHECK palace-secrets warn"))

    def test_no_drawer_text_in_the_reason(self):
        why = self._wait([("d1", "plainlettersecretvalue", "{}", 3)])[1]
        self.assertNotIn("plainlettersecretvalue", why)


class PalaceSecretsClassify(unittest.TestCase):
    """palace-secrets classify: an encoding observation per hit, never a value (Sen 2026-11-17; xreview r1)."""

    @staticmethod
    def _rand(alphabet, n, seed):
        import random

        rnd = random.Random(seed)
        return "".join(rnd.choice(alphabet) for _ in range(n))

    UP = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    PW = "abcdefghijkmnopqrstuvwxyz23456789"

    @staticmethod
    def _b64(obj):
        import base64 as b64

        return b64.b64encode(json.dumps(obj).encode()).decode()

    def _assert_free(self, out, *secrets):
        for sec in secrets:
            self.assertNotIn(sec, out)
            for i in range(0, max(len(sec) - 6, 1), 3):
                self.assertNotIn(sec[i : i + 6], out, "a 6-character fragment leaked")

    def test_prefixes_and_hex_are_observations_never_verdicts(self):
        for value, want in {
            "AKIA" + self._rand(self.UP, 16, 1): "AWS long-term",
            "ASIA" + self._rand(self.UP, 16, 2): "AWS temporary",
            "ghs_" + self._rand(self.UP + self.PW, 36, 3): "installation token (typically 1 h)",
        }.items():
            got = pclass.shape(value)
            self.assertIn(want, got)
            self.assertIn("validity unknown", got)
            self._assert_free(got, value[4:])
        for n in (32, 40, 64):
            h = self._rand("0123456789abcdef", n, n)
            got = pclass.shape(h)
            self.assertEqual(got, f"hex-{n} (hash-like format; validity unknown)")

    def test_only_an_exact_published_example_is_named(self):
        self.assertIn("exact match", pclass.shape("AKIA" + "IOSFODNN7" + "EXAMPLE"))
        live = "AKIA" + self._rand(self.UP, 9, 4) + "EXAMPLE"
        self.assertNotIn("example", pclass.shape(live).lower())

    def test_unknown_json_key_names_are_never_shown(self):
        pw = self._rand(self.PW, 14, 5)
        got = pclass.shape(self._b64({"type": "service_account", "private_key_id": "x", pw: "y"}))
        self.assertIn("keys [type,private_key_id,<other>] type=service_account", got)
        self._assert_free(got, pw)
        cut = self._b64({"kind": "tiles", pw: 1, "more": [1] * 40})
        cut = cut[: len(cut) - len(cut) % 4 - 7]
        got = pclass.shape(cut)
        self.assertIn("keys seen [kind,<other>", got)
        self._assert_free(got, pw)

    def test_a_jwt_shows_only_a_listed_alg_and_an_unverified_exp(self):
        import base64 as b64

        def seg(o):
            return b64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")

        pw = self._rand(self.PW, 12, 6)
        sig = self._rand(self.PW, 43, 7)
        got = pclass.shape(".".join((seg({"alg": "HS256"}), seg({"sub": pw, "exp": 1}), sig)))
        self.assertEqual(got, "jwt alg=HS256, unverified exp claim 1970-01-01 (past)")
        got = pclass.shape(".".join((seg({"alg": pw}), seg({"exp": 10**30}), sig)))
        self.assertEqual(got, "jwt alg=<other>, invalid exp claim")
        got = pclass.shape(".".join((seg({"alg": "none"}), "eyJleHAiOiBOYU59", sig)))  # {"exp": NaN}
        self.assertIn("invalid exp claim", got)
        # xreview r2: a huge integer exp and a non-string alg never raise
        big = b64.urlsafe_b64encode(b'{"exp": 1' + b"0" * 400 + b"}").decode().rstrip("=")
        self.assertEqual(pclass.shape(".".join((seg({"alg": ["HS256"]}), big, sig))), "jwt alg=<other>, invalid exp claim")
        self.assertEqual(pclass.shape(".".join((seg({"alg": {}}), seg({}), sig))), "jwt alg=<other>")
        huge = b64.b64encode(b'{"type": "service_account", "exp": 1' + b"0" * 400 + b"}").decode()
        self.assertIn("invalid exp claim", pclass.shape(huge))

    def test_deeply_nested_json_never_raises(self):
        # xreview r3: json.loads raises RecursionError on deep nesting
        import base64 as b64

        deep = b"[" * 60000 + b"0" + b"]" * 60000
        self.assertIn("base64 of", pclass.shape(b64.b64encode(deep).decode()))
        nested = b'{"a":' * 60000 + b"0" + b"}" * 60000  # starts with eyJ once encoded
        seg = b64.urlsafe_b64encode(nested).decode().rstrip("=")
        self.assertEqual(pclass.shape(".".join((seg, seg, "abc"))), "jwt alg=<other>")

    def test_binary_that_starts_with_a_brace_is_called_binary(self):
        import base64 as b64
        import random

        rnd = random.Random(11)
        raw = b"{" + bytes(rnd.randrange(128, 256) for _ in range(300))
        got = pclass.shape(b64.b64encode(raw).decode())
        self.assertIn("binary", got)
        self.assertNotIn("JSON", got)

    def test_classify_row_end_to_end_with_adversarial_text(self):
        import re as _re

        secret = "AKIA" + self._rand("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", 16, 9)
        pw = self._rand(self.PW, 14, 10)
        pat = _re.compile(r"(?P<_mprkeep>(?!))|(?P<_mpr0>AKIA[A-Z2-7]{16})")
        passes = [(pat, ["aws"])]

        def safe_fn(text):
            return pat.sub("[redacted aws]", text)

        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR_TESTS")) as d:
            proj = Path(d)
            (proj / pw).mkdir()  # xreview r2: a directory that exists is not a safe label
            uuid = "0a1b2c3d-1111-2222-3333-444455556666"
            frag = secret[6:14]
            cases = [
                (f"# deploy notes\nthe key {secret} was printed", {"source_file": f"{d}/{pw}/{uuid}.jsonl"},
                 "transcript session 0a1b2c3d", "# deploy notes"),
                (f"# password: {pw}\n{secret}", {"source_file": f"{d}/{pw}/x.jsonl"}, "other file", "<withheld>"),
                (f"# tab\there {pw}{pw}\n{secret}", {"source_file": f"/elsewhere/{pw}.jsonl"}, "other file", "<withheld>"),
                (f"# {frag}\n{secret}", {}, "none", "<withheld>"),  # a short fragment of the credential
                (f"# notes {pw[:6]}\n{secret}", {}, "none", "<withheld>"),  # digits: not plain words
            ]
            for doc, meta, want_src, want_head in cases:
                lines = pclass.classify_row("mempalace_drawers", "d1", doc, meta, passes, safe_fn, proj)
                self.assertEqual(len(lines), 1)
                cols = lines[0].split("\t")
                self.assertEqual(len(cols), 8)
                self.assertEqual(cols[2], want_src)
                self.assertEqual(cols[3], "document")
                self.assertEqual(cols[7], want_head)
                self._assert_free(lines[0], secret[4:], pw)
            lines = pclass.classify_row(
                "mempalace_drawers", "d2", "", {pw: secret, "topic": secret}, passes, safe_fn, proj
            )
            self.assertEqual([ln.split("\t")[3] for ln in lines], ["metadata.<other>", "metadata.topic"])
            for ln in lines:
                self._assert_free(ln, secret[4:], pw)

    def test_usage_without_a_wing(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pclass.main([]), 22)


def _pg_log(*statements, pid=77, t="22:46:40.123"):
    """A fictional postgres log: a checkpoint record, then per statement an ERROR (cancellation) record and its
    STATEMENT record; a statement given as a list spans continuation lines."""
    head = f"2026-11-18 {t} UTC [{pid}] "
    out = ["2026-11-18 22:40:00.000 UTC [33] LOG:  checkpoint starting: time"]
    for st in statements:
        lines = st if isinstance(st, list) else [st]
        out.append(head + "ERROR:  canceling statement due to statement timeout")
        out.append(head + "STATEMENT:  " + lines[0])
        out.extend("\t" + x for x in lines[1:])
    return out


class PgIdleBackends(unittest.TestCase):
    """palace-pg-idle-backends: counts and the oldest idle age from one row; never an address, a name or a query."""

    def test_a_quiet_palace_is_ok(self):
        state, fact = pgi.assess(pgi.parse("9|7|0|2|71800|0\n"))
        self.assertEqual(state, "ok")
        self.assertEqual(
            fact,
            "9 client backend(s): 7 idle, 0 idle in transaction, 2 active; "
            "idle or idle in transaction: oldest 19 h, 0 over 24 h",
        )
        self.assertRegex(checklib.line(pgi.NAME, state, fact), SHAPE)

    def test_more_idle_backends_than_the_limit_warn(self):
        self.assertEqual(pgi.assess(pgi.parse("10|9|0|1|60|0"))[0], "warn")
        self.assertEqual(pgi.assess(pgi.parse("9|8|0|1|60|0"))[0], "ok")  # the limit itself is still ok
        self.assertEqual(pgi.assess(pgi.parse("9|8|0|1|60|0"), warn_count=7)[0], "warn")

    def test_one_backend_idle_over_the_age_warns(self):
        state, fact = pgi.assess(pgi.parse("3|1|0|2|90000|1"))
        self.assertEqual(state, "warn")
        self.assertIn("1 over 24 h", fact)

    def test_the_age_named_is_the_one_asked(self):
        self.assertIn("1 over 6 h", pgi.assess(pgi.parse("3|1|0|2|90000|1"), age_h=6)[1])

    def test_an_unreadable_answer_fails_never_reads_as_zero(self):
        for out in ("", "9|7|0|2|71800", "9|7|0|2|x|0", "9|7|0|2|1|0\n9|7|0|2|1|0", "2|7|0|2|1|0", "9|1|0|2|1|3"):
            with self.subTest(out=out):
                self.assertIsNone(pgi.parse(out))
                self.assertEqual(pgi.assess(pgi.parse(out))[0], "fail")
        self.assertEqual(pgi.assess(None)[0], "fail")

    def test_invalid_thresholds_are_refused(self):
        for env in ({"PG_IDLE_WARN_COUNT": "-1"}, {"PG_IDLE_MAX_AGE_H": "0"}, {"PG_IDLE_WARN_COUNT": "x"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                with self.assertRaises(ValueError):
                    pgi.thresholds()

    def test_a_failed_docker_call_is_a_fail_line(self):
        lines = []
        with mock.patch.object(pgi, "_query", return_value=None), mock.patch.object(
            pgi, "emit", lambda name, text: lines.append(text)
        ):
            pgi.body()
        self.assertEqual(len(lines), 1)
        self.assertIn(" fail · pg_stat_activity could not be read", lines[0])

    def test_the_query_names_no_client_and_reads_only(self):
        sql = pgi.sql(24)
        for word in ("client_addr", "application_name", "usename", "query", "INSERT", "UPDATE", "DELETE"):
            self.assertNotIn(word, sql.replace("pg_backend_pid", ""))
        self.assertIn("hours => 24", sql)

    def test_the_query_counts_over_the_age_it_is_given(self):
        sql = pgi.sql(6)
        self.assertIn("hours => 6)", sql)
        self.assertNotIn("hours => 24", sql)

    def test_a_backend_idle_in_transaction_over_the_age_warns(self):
        # total|idle|idle-in-transaction|active|oldest-s|over: the one backend over the age is idle in a transaction
        state, fact = pgi.assess(pgi.parse("1|0|1|0|90000|1"))
        self.assertEqual(state, "warn", fact)
        self.assertIn("1 over 24 h", fact)

    def test_the_query_counts_both_idle_states_over_the_age(self):
        sql = pgi.sql(24)
        cut = sql.index("make_interval")
        over = sql[sql.rindex("count(*)", 0, cut) : cut]  # the over-age count's own FILTER clause
        self.assertIn("idle in transaction", over, "the over-age count must cover idle in transaction")
        self.assertIn("state = 'idle'", over)
        oldest = sql[sql.index("max(") : sql.index("::bigint")]
        self.assertIn("idle in transaction", oldest, "the oldest age must cover idle in transaction")

    def test_a_probe_that_exits_non_zero_is_a_fail_never_its_output(self):
        # psql printed a well-formed row, then failed: the row is not read as the answer
        done = subprocess.CompletedProcess([], 1, stdout="1|1|0|0|0|0\n", stderr="ERROR")
        lines = []
        with mock.patch.object(pgi.subprocess, "run", return_value=done), mock.patch.object(
            pgi, "emit", lambda name, text: lines.append(text)
        ):
            self.assertIsNone(pgi._query(24))
            pgi.body()
        self.assertEqual(len(lines), 1)
        self.assertIn(" fail · pg_stat_activity could not be read", lines[0])

    def test_a_probe_that_cannot_start_is_a_fail(self):
        for exc in (OSError("no docker"), subprocess.TimeoutExpired("docker", 60)):
            with self.subTest(exc=type(exc).__name__), mock.patch.object(pgi.subprocess, "run", side_effect=exc):
                self.assertIsNone(pgi._query(24))

    def test_unset_thresholds_are_the_documented_defaults(self):
        env = {k: v for k, v in os.environ.items() if k not in ("PG_IDLE_WARN_COUNT", "PG_IDLE_MAX_AGE_H")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(pgi.thresholds(), (8, 24))

    def test_the_body_judges_by_the_thresholds_set_not_the_defaults(self):
        # no backend is over the age (the oldest is 5 h, the limit 6 h), so only the count set here can warn
        env = {"PG_IDLE_WARN_COUNT": "2", "PG_IDLE_MAX_AGE_H": "6"}
        for row, state in (("3|3|0|0|18000|0\n", "warn"), ("1|1|0|0|18000|0\n", "ok")):  # 3 > 2; the default is 8
            asked, lines = [], []

            def query(age_h, row=row, asked=asked):
                asked.append(age_h)
                return row

            with self.subTest(row=row), mock.patch.dict(os.environ, env), mock.patch.object(
                pgi, "_query", query
            ), mock.patch.object(pgi, "emit", lambda name, text, lines=lines: lines.append(text)):
                pgi.body()
                self.assertEqual(asked, [6])
                self.assertEqual(len(lines), 1)
                self.assertIn(f" {state} · ", lines[0])
                self.assertIn("0 over 6 h", lines[0])

    def test_a_bad_threshold_value_is_a_fail_line_not_the_default(self):
        for env in ({"PG_IDLE_WARN_COUNT": "x"}, {"PG_IDLE_MAX_AGE_H": ""}, {"PG_IDLE_MAX_AGE_H": "0"}):
            lines = []
            with self.subTest(env=env), mock.patch.dict(os.environ, env), mock.patch.object(
                pgi, "_query", side_effect=AssertionError("queried with a bad threshold")
            ), mock.patch.object(pgi, "emit", lambda name, text, lines=lines: lines.append(text)):
                pgi.body()
                self.assertEqual(len(lines), 1)
                self.assertIn(" fail · invalid thresholds", lines[0])

    def test_the_user_unit_loads_the_checks_env_file(self):
        # a PG_IDLE_* threshold set where docs/CHECKS.md says to set it reaches the timer's run; no secrets file
        unit = (CHECKS.parent / "systemd" / "palace-check-pg-idle-backends.service").read_text(encoding="utf-8")
        env_files = [ln.split("=", 1)[1].strip() for ln in unit.splitlines() if ln.startswith("EnvironmentFile=")]
        self.assertEqual(env_files, ["%h/.config/palace-checks/env"])


class PgTimeouts(unittest.TestCase):
    """palace-pg-timeouts: cancellation RECORDS by fixed kind code, paired by backend pid; never statement text."""

    WING = "SELECT wing, count(*) FROM mempalace_drawers GROUP BY wing ORDER BY count(*) DESC"
    GRAPH = ["", "SELECT", "room,", "array_agg(DISTINCT wing ORDER BY wing) AS wings,", "FROM g GROUP BY room"]
    META = "SELECT id, NULL::text, wing, room, metadata FROM \"mempalace_drawers\" WHERE (metadata->>$1 = $2) ORDER BY id LIMIT $3"
    PAGE = "SELECT id, document, wing, room, metadata FROM \"mempalace_drawers\" WHERE ((\"wing\" = $1) AND (\"room\" = $2)) ORDER BY id LIMIT $3"

    def test_kinds_are_counted_including_a_multi_line_statement(self):
        c = pgt.cancellations(_pg_log(self.WING, self.GRAPH, self.META, self.PAGE, self.PAGE))
        self.assertEqual(c["status-wing-count"], 1)
        self.assertEqual(c["graph-room-aggregate"], 1)
        self.assertEqual(c["metadata-lookup"], 1)
        self.assertEqual(c["wing-page"], 2)
        self.assertEqual(sum(c.values()), 5)

    def test_the_phrase_inside_a_statement_or_detail_is_not_a_cancellation(self):
        log = _pg_log("SELECT 'canceling statement due to statement timeout'")
        log.append("2026-11-18 22:46:41.000 UTC [77] DETAIL:  parameters: $1 = 'canceling statement due to statement timeout'")
        log.append("\tcanceling statement due to statement timeout")  # a continuation line of drawer text
        self.assertEqual(sum(pgt.cancellations(log).values()), 1)

    def test_statements_pair_with_their_own_backend(self):
        a = "2026-11-18 22:46:40.100 UTC [101] "
        b = "2026-11-18 22:46:40.100 UTC [202] "
        log = [
            a + "ERROR:  canceling statement due to statement timeout",
            b + "ERROR:  canceling statement due to statement timeout",
            b + "STATEMENT:  " + self.WING,
            a + "STATEMENT:  " + self.META,
        ]
        c = pgt.cancellations(log)
        self.assertEqual(c["status-wing-count"], 1)
        self.assertEqual(c["metadata-lookup"], 1)

    def test_a_cancellation_without_a_statement_is_unknown(self):
        log = ["2026-11-18 22:46:40.100 UTC [5] ERROR:  canceling statement due to statement timeout",
               "2026-11-18 22:46:41.100 UTC [5] LOG:  disconnection: session time"]
        self.assertEqual(pgt.cancellations(log)["unknown"], 1)

    def test_wrapped_sql_and_misleading_literals(self):
        wrapped = ["SELECT wing,", "   count(*)   FROM   mempalace_drawers", "GROUP   BY wing"]
        insert = "INSERT INTO \"mempalace_drawers\" (id, document) VALUES ($1, 'array_agg(DISTINCT wing text')"
        literal_only = "SELECT 1 WHERE 'x' = 'metadata->> cypher( <=>'"
        c = pgt.cancellations(_pg_log(wrapped, insert, literal_only))
        self.assertEqual(c["status-wing-count"], 1)
        self.assertEqual(c["drawer-insert"], 1)
        self.assertEqual(c["other"], 1)

    def test_a_long_statement_is_not_truncated(self):
        long = ["SELECT"] + [f"  col{i}," for i in range(80)] + ["  array_agg(DISTINCT wing ORDER BY wing)", "FROM g"]
        self.assertEqual(pgt.cancellations(_pg_log(long))["graph-room-aggregate"], 1)

    def test_pairing_has_no_window(self):
        a = "2026-11-18 22:46:40.100 UTC [101] "
        log = [a + "ERROR:  canceling statement due to statement timeout"]
        log += [f"2026-11-18 22:46:40.200 UTC [{300 + i}] LOG:  connection received" for i in range(500)]
        log += [a + "DETAIL:  while scanning", a + "STATEMENT:  " + self.META]
        self.assertEqual(dict(pgt.cancellations(log)), {"metadata-lookup": 1})

    def test_a_backend_that_moves_on_without_a_statement_is_unknown_once(self):
        a = "2026-11-18 22:46:40.100 UTC [101] "
        log = [a + "ERROR:  canceling statement due to statement timeout", a + "LOG:  duration: 1 ms",
               a + "STATEMENT:  " + self.META]
        self.assertEqual(dict(pgt.cancellations(log)), {"unknown": 1})

    def test_escape_and_dollar_quoted_literals_are_masked(self):
        esc = "SELECT E'can\\'t metadata->>' AS x"
        dollar = "SELECT $body$ metadata->> <=> cypher( $body$ AS y"
        cyph = "SELECT * FROM cypher('mempalace_kg', $$ MATCH (n) WHERE n.x = 'metadata->>' RETURN n $$) AS (n agtype)"
        c = pgt.cancellations(_pg_log(esc, dollar, cyph, self.PAGE))
        self.assertEqual(c["other"], 2)
        self.assertEqual(c["kg-cypher"], 1)
        self.assertEqual(c["wing-page"], 1)  # $1 / $2 parameters are not dollar quotes
        # bare $$…$$ directly, with nothing misleading in ordinary quotes (xreview r3)
        self.assertEqual(pgt.kind("SELECT $$ metadata->> $$"), "other")
        self.assertEqual(pgt.kind("SELECT * FROM cypher('g', $$ array_agg(DISTINCT wing) $$)"), "kg-cypher")
        self.assertEqual(pgt.kind("SELECT $q$ <=> $q$, $$ ts_rank_cd $$"), "other")
        self.assertEqual(pgt.kind('SELECT id FROM "mempalace_drawers" WHERE ("wing" = $1) AND id > $2'), "wing-page")

    def test_thresholds(self):
        self.assertEqual(pgt.assess(_pg_log())[0], "ok")
        self.assertEqual(pgt.assess(_pg_log(*[self.WING] * 10))[0], "ok")
        self.assertEqual(pgt.assess(_pg_log(*[self.WING] * 11))[0], "warn")
        state, fact = pgt.assess(_pg_log(*[self.WING] * 60))
        self.assertEqual(state, "fail")
        self.assertIn("60 statement timeout(s)", fact)
        self.assertRegex(checklib.line(pgt.NAME, state, fact), SHAPE)
        self.assertEqual(pgt.assess(_pg_log(self.WING, self.WING), ok_per_h=0, fail_per_h=2)[0], "fail")

    def test_invalid_thresholds_are_a_fail_line_not_a_crash(self):
        for ok, fail in (("x", "60"), ("-1", "60"), ("10", "10"), ("20", "5")):
            with mock.patch.dict(os.environ, {"PG_TIMEOUTS_OK_PER_H": ok, "PG_TIMEOUTS_FAIL_PER_H": fail}):
                with self.assertRaises(ValueError):
                    pgt.thresholds()
                with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": d}), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(pgt.run(pgt.NAME, pgt.body), 0)
                self.assertIn("fail · invalid thresholds", out.getvalue())

    def test_unreadable_is_fail_and_an_empty_window_is_blind_warn(self):
        self.assertEqual(pgt.assess(None)[0], "fail")
        self.assertEqual(pgt.assess([])[0], "warn")
        self.assertEqual(pgt.assess(["\tjust a continuation"])[0], "warn")

    def test_no_statement_text_or_parameter_reaches_the_line(self):
        secret = "plainlettersecretvalue"
        st = f"SELECT count(*) FROM mempalace_drawers WHERE wing=$1 AND document ~ '{secret}'"
        log = _pg_log(st, f"UPDATE x SET y = '{secret}'")
        log.append("2026-11-18 22:46:40.123 UTC [77] DETAIL:  parameters: $1 = '" + secret + "'")
        state, fact = pgt.assess(log)
        self.assertNotIn(secret, fact)
        self.assertNotIn("SELECT", fact)
        self.assertIn("2 statement timeout(s)", fact)

    def test_reads_the_container_log_for_the_window(self):
        self.assertEqual(pgt.LOG_CMD[:2], ["docker", "logs"])
        self.assertIn(f"{pgt.WINDOW_MIN}m", pgt.LOG_CMD)


class PalaceBackup(unittest.TestCase):
    """palace-backup: the schedule, the newest dump, its change, the unit's result, integrity bound to its dump."""

    NOW = 1_800_000_000.0
    TRIG = NOW - 8 * 3600                       # last night's trigger, 8 h ago

    def unit(self, **kw):
        u = {"Result": "success", "ExecMainStatus": "0", "ActiveState": "inactive",
             "LastTriggerUSec": f"@{int(self.TRIG)}", "ExecMainExitTimestamp": f"@{int(self.TRIG + 600)}",
             "TimerNext": f"@{int(self.TRIG + 86400)}", "TimerActive": "active", "TimerEnabled": "enabled"}
        u.update(kw)
        return u

    def _dumps(self, sizes, newest_mtime=None):
        newest = self.TRIG + 600 if newest_mtime is None else newest_mtime
        n = len(sizes)
        return [(f"mempalace-202611{10 + i:02d}.sql.gz", s, newest - 86400 * (n - 1 - i)) for i, s in enumerate(sizes)]

    def good(self, found):
        """A completed run's fields (wrapped as last_completed by ``wrap``)."""
        name, size, mtime = found[-1]
        return {"result": "ok", "dump": name, "size": size, "mtime": mtime,
                "started": self.NOW - 2 * 86400, "at": self.NOW - 2 * 86400}

    @staticmethod
    def wrap(rec, running_since=None):
        return None if rec is None else {"last_completed": rec, "running_since": running_since}

    def _assess(self, sizes, unit=None, integrity="good", current="same", newest_mtime=None, timer="active"):
        found = self._dumps(sizes, newest_mtime)
        rec = self.wrap(self.good(found)) if integrity == "good" else integrity
        rec = self.wrap(rec) if rec and "result" in rec else rec
        cur = (found[-1][1], found[-1][2]) if current == "same" else current
        return pbk.assess(found, self.NOW, unit or self.unit(), timer, rec, cur)

    def test_a_fresh_growing_dump_set_is_ok(self):
        state, fact = self._assess([4_000_000_000, 4_100_000_000, 4_200_000_000])
        self.assertEqual(state, "ok", fact)
        self.assertIn("4.20 GB", fact)
        self.assertIn("3 kept", fact)

    def test_no_dump_fails(self):
        self.assertEqual(pbk.assess([], self.NOW, self.unit(), "active", None)[0], "fail")

    def test_a_missed_night_fails_although_yesterdays_dump_is_young(self):
        # review r1 (1): the timer fired 8 h ago, nothing ran; yesterday's dump is 20 h old (< 26 h)
        unit = self.unit(ExecMainExitTimestamp=f"@{int(self.TRIG - 86400 + 600)}")
        state, fact = self._assess([4e9, 4e9, 4e9], unit=unit, newest_mtime=self.TRIG - 12 * 3600)
        self.assertEqual(state, "fail", fact)
        self.assertIn("no dump run finished after the scheduled", fact)
        self.assertIn("wrote no dump", fact)

    def test_a_dump_still_running_soon_after_its_trigger_warns_never_ok(self):
        # review r2 (1): a hung backup inside the grace window must not read ok on yesterday's dump
        trig = self.NOW - 1800
        unit = self.unit(ActiveState="active", LastTriggerUSec=f"@{int(trig)}", TimerNext=f"@{int(trig + 86400)}",
                         ExecMainExitTimestamp=f"@{int(trig - 86400 + 600)}")
        state, fact = self._assess([4e9, 4e9, 4e9], unit=unit, newest_mtime=trig - 86400 + 600)
        self.assertEqual(state, "warn", fact)
        self.assertIn("backup still running since", fact)

    def test_a_timer_that_never_fired_last_night_fails(self):
        # review r4: last trigger two days old, last night's scheduled time passed with no run: never ok
        two_days = self.TRIG - 2 * 86400
        unit = self.unit(LastTriggerUSec=f"@{int(two_days)}", ExecMainExitTimestamp=f"@{int(two_days + 600)}")
        state, fact = self._assess([4e9, 4e9, 4e9], unit=unit, newest_mtime=two_days + 600)
        self.assertEqual(state, "fail", fact)
        self.assertIn("no dump run finished after the scheduled", fact)
        self.assertIn("wrote no dump", fact)

    def test_the_scheduled_run_not_yet_finished_inside_its_grace_warns(self):
        sched = self.NOW - 1800
        unit = self.unit(LastTriggerUSec=f"@{int(sched - 86400)}", TimerNext=f"@{int(sched + 86400)}",
                         ExecMainExitTimestamp=f"@{int(sched - 86400 + 600)}")
        state, fact = self._assess([4e9] * 3, unit=unit, newest_mtime=sched - 86400 + 600)
        self.assertEqual(state, "warn", fact)
        self.assertIn("has not finished yet", fact)

    def test_an_inactive_or_disabled_timer_fails_on_its_own(self):
        self.assertEqual(self._assess([4e9] * 3, unit=self.unit(TimerActive="inactive"))[0], "fail")
        self.assertEqual(self._assess([4e9] * 3, unit=self.unit(TimerEnabled="disabled"))[0], "fail")
        self.assertEqual(self._assess([4e9] * 3, unit=self.unit(TimerNext=""))[0], "fail")

    def test_the_integrity_mode_judges_the_state_after_its_run(self):
        # review r2 (2): the run takes up to an hour; the line must use a fresh inventory and unit state
        before = [("mempalace-20261119.sql.gz", 4e9, self.NOW - 30 * 3600)]
        after = before + [("mempalace-20261120.sql.gz", 4.1e9, self.NOW - 60)]
        unit_before = {"Result": "success", "ExecMainStatus": "0", "ActiveState": "inactive",
                       "LastTriggerUSec": f"@{int(self.NOW - 54 * 3600)}",
                       "ExecMainExitTimestamp": f"@{int(self.NOW - 54 * 3600 + 600)}"}
        unit_after = {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "inactive",
                      "LastTriggerUSec": f"@{int(self.NOW - 3600)}",
                      "ExecMainExitTimestamp": f"@{int(self.NOW - 60)}"}
        shows = iter([unit_before, {}, unit_after, {}])
        lines = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": d, "PALACE_BACKUP_DIR": d}), \
                mock.patch.object(pbk, "dumps", side_effect=[before, after]), \
                mock.patch.object(pbk, "show", side_effect=lambda *a: dict(next(shows))), \
                mock.patch.object(pbk, "integrity_run", return_value=None), \
                mock.patch.object(pbk.subprocess, "run", return_value=mock.Mock(stdout="active\n")), \
                mock.patch.object(pbk.dt, "datetime", wraps=dt.datetime) as fake_dt, \
                mock.patch.object(pbk, "emit", side_effect=lambda _n, text: lines.append(text)):
            fake_dt.now.return_value = dt.datetime.fromtimestamp(self.NOW)
            pbk.body(True)
        self.assertEqual(len(lines), 1)
        self.assertIn("newest 20261120", lines[0])
        self.assertIn("last run failed", lines[0])

    def test_a_timer_that_stopped_triggering(self):
        old = self.NOW - 60 * 3600
        unit = self.unit(LastTriggerUSec=f"@{int(old)}", ExecMainExitTimestamp=f"@{int(old + 600)}")
        self.assertEqual(self._assess([4e9] * 3, unit=unit, newest_mtime=old + 600)[0], "fail")

    def test_shrinking_warns_then_fails(self):
        self.assertEqual(self._assess([4e9, 4e9, 3.7e9])[0], "warn")
        self.assertEqual(self._assess([4e9, 4e9, 3.0e9])[0], "fail")

    def test_a_tiny_dump_fails(self):
        self.assertEqual(self._assess([5e6, 5e6, 5e6])[0], "fail")

    def test_a_failed_unit_run_fails(self):
        state, fact = self._assess([4e9] * 3, unit=self.unit(Result="exit-code", ExecMainStatus="1"))
        self.assertEqual(state, "fail")
        self.assertIn("last run failed", fact)

    def test_few_dumps_warn(self):
        self.assertEqual(self._assess([4e9, 4e9])[0], "warn")

    def test_integrity_is_bound_to_the_dump_it_read(self):
        # review r1 (2): the recorded dump was truncated or rewritten since its ok
        state, fact = self._assess([4e9] * 3, current=(1_000_000, self.TRIG))
        self.assertEqual(state, "fail", fact)
        self.assertIn("changed since its integrity run", fact)

    def test_an_older_dumps_integrity_is_named_as_not_the_newest(self):
        found = self._dumps([4e9] * 3)
        rec = dict(self.good(found), dump=found[-2][0], size=found[-2][1], mtime=found[-2][2])
        state, fact = pbk.assess(found, self.NOW, self.unit(), "active", self.wrap(rec), (found[-2][1], found[-2][2]))
        self.assertEqual(state, "ok", fact)
        self.assertIn("(not the newest)", fact)

    def test_a_killed_integrity_run_does_not_leave_an_old_ok_standing(self):
        # review r1 (4): the run marks running_since first; killed, that mark stays and fails the line
        found = self._dumps([4e9] * 3)
        rec = self.wrap(self.good(found), running_since=self.NOW - 3 * 3600)
        state, fact = self._assess([4e9] * 3, integrity=rec)
        self.assertEqual(state, "fail", fact)
        self.assertIn("never finished", fact)
        rec["running_since"] = self.NOW - 600
        state, fact = self._assess([4e9] * 3, integrity=rec)
        self.assertEqual(state, "ok", fact)
        self.assertIn("integrity re-run in progress since", fact)

    def test_a_rerun_in_progress_never_hides_a_recorded_failure(self):
        # review r3: a failed run, then a re-run starts: the daily line still fails on the last completed result
        found = self._dumps([4e9] * 3)
        failed = dict(self.good(found), result="fail", why="gzip exit 1")
        state, fact = self._assess([4e9] * 3, integrity=self.wrap(failed, running_since=self.NOW - 300))
        self.assertEqual(state, "fail", fact)
        self.assertIn("the last integrity run failed", fact)
        self.assertIn("re-run in progress", fact)

    def test_starting_a_run_keeps_the_last_completed_result(self):
        # review r3: integrity_run must not overwrite last_completed before its own run completes
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": d}):
            pbk.write_integrity({"last_completed": {"result": "fail", "dump": "mempalace-20261119.sql.gz"},
                                 "running_since": None})
            seen = []

            def look(_path, opener=None):
                seen.append(pbk.read_integrity())
                return "ok", "whole stream, closing line last"
            found = [("mempalace-20261120.sql.gz", 4e9, self.NOW - 3600)]
            Path(d, found[0][0]).write_bytes(b"x")      # readable, so integrity_of (mocked) runs
            with mock.patch.object(pbk, "integrity_of", side_effect=look):
                pbk.integrity_run(Path(d), found, {"ActiveState": "inactive"}, self.NOW)
            self.assertEqual(seen[0]["last_completed"]["result"], "fail")     # during the run
            self.assertEqual(seen[0]["running_since"], self.NOW)
            after = pbk.read_integrity()
            self.assertEqual(after["last_completed"]["result"], "ok")        # a completed run replaces it
            self.assertIsNone(after["running_since"])

    def test_integrity_missing_old_or_failed(self):
        self.assertEqual(self._assess([4e9] * 3, integrity=None)[0], "warn")
        self.assertEqual(self._assess([4e9] * 3, integrity={"running_since": self.NOW - 60})[0], "warn")
        found = self._dumps([4e9] * 3)
        old = dict(self.good(found), at=self.NOW - 10 * 86400)
        self.assertEqual(self._assess([4e9] * 3, integrity=old)[0], "warn")
        bad = dict(self.good(found), result="fail")
        self.assertEqual(self._assess([4e9] * 3, integrity=bad)[0], "fail")

    def test_the_integrity_run_defers_while_the_dump_runs_or_settles(self):
        # review r1 (3): no lock across the system dump unit, so the reader refuses a running or fresh dump
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": d}):
            found = [("mempalace-20261120.sql.gz", 4e9, self.NOW - 3600)]
            why = pbk.integrity_run(Path(d), found, {"ActiveState": "active"}, self.NOW)
            self.assertIn("dump unit is running", why)
            found = [("mempalace-20261120.sql.gz", 4e9, self.NOW - 120)]
            self.assertIn("under 10 min old", pbk.integrity_run(Path(d), found, {"ActiveState": "inactive"}, self.NOW))
            self.assertIsNone(pbk.read_integrity())

    def _opener(self, data, rc=0):
        class Proc:
            def __init__(self):
                self.stdout = io.BytesIO(data)

            def wait(self):
                return rc
        return lambda _p: Proc()

    def test_integrity_needs_the_whole_stream_and_the_closing_line_last(self):
        whole = b"x" * (3 << 20) + b"\n--\n-- PostgreSQL database dump complete\n--\n\n"
        self.assertEqual(pbk.integrity_of(Path("d"), self._opener(whole))[0], "ok")
        self.assertEqual(pbk.integrity_of(Path("d"), self._opener(b"x" * (3 << 20)))[0], "fail")
        self.assertEqual(pbk.integrity_of(Path("d"), self._opener(whole, rc=1)), ("fail", "gzip exit 1"))
        # review r1 (5): the phrase inside the last 4 KB but not as the last line is not a finished dump
        inside = b"x" * (3 << 20) + b"\n-- PostgreSQL database dump complete\nINSERT INTO t VALUES (1);\n"
        self.assertEqual(pbk.integrity_of(Path("d"), self._opener(inside))[0], "fail")
        quoted = b"x" * (3 << 20) + b"\nCOPY x FROM stdin;\nnote: PostgreSQL database dump complete\n"
        self.assertEqual(pbk.integrity_of(Path("d"), self._opener(quoted))[0], "fail")
        # pg_dump >= 17.6 (the real dumps, 11-20): one \unrestrict line follows the closing comment
        restricted = whole + b"\\unrestrict Zx9kQ2\n\n"
        self.assertEqual(pbk.integrity_of(Path("d"), self._opener(restricted))[0], "ok")
        twice = whole + b"\\unrestrict a\n\\unrestrict b\n"
        self.assertEqual(pbk.integrity_of(Path("d"), self._opener(twice))[0], "fail")

    # The dump's globals file (mempalace-globals-<date>.sql.gz: the role and its settings, no passwords) is half of
    # the backup: a rebuild from the database dump alone lacks the role's statement_timeout (restore drill
    # 2026-11-29, review of the dump script, r1).
    def test_the_newest_dump_without_its_globals_file_warns(self):
        found = self._dumps([4e9] * 3)
        rec = self.wrap(self.good(found))
        state, fact = pbk.assess(found, self.NOW, self.unit(), "active", rec, (found[-1][1], found[-1][2]),
                                 globals_ok=False)
        self.assertEqual(state, "warn", fact)
        self.assertIn("no globals file", fact)
        ok, fact = pbk.assess(found, self.NOW, self.unit(), "active", rec, (found[-1][1], found[-1][2]),
                              globals_ok=True)
        self.assertEqual(ok, "ok", fact)
        self.assertIn("globals present", fact)

    def test_a_failed_globals_integrity_fails(self):
        found = self._dumps([4e9] * 3)
        done = dict(self.good(found), globals="fail")
        state, fact = pbk.assess(found, self.NOW, self.unit(), "active", self.wrap(done),
                                 (found[-1][1], found[-1][2]), globals_ok=True)
        self.assertEqual(state, "fail", fact)
        self.assertIn("globals file failed its integrity check", fact)

    def test_globals_integrity_needs_the_whole_stream_and_the_role(self):
        role = b"--\n-- PostgreSQL database cluster dump\n--\nCREATE ROLE palace;\nALTER ROLE palace SET x TO '1';\n"
        self.assertEqual(pbk.globals_integrity_of(Path("g"), self._opener(role))[0], "ok")
        self.assertEqual(pbk.globals_integrity_of(Path("g"), self._opener(b"-- cluster dump\n"))[0], "fail")
        self.assertEqual(pbk.globals_integrity_of(Path("g"), self._opener(role, rc=1)), ("fail", "gzip exit 1"))
        # review #367 r1: the reader drains to the end (a reader that stops at 1 MiB leaves gzip blocked on a full
        # pipe), so a role line past the first MiB is still found and the whole stream is consumed
        big = io.BytesIO(b"-- x\n" * (1 << 19) + b"CREATE ROLE palace;\n")

        class Proc:
            stdout = big

            def wait(self):
                return 0 if big.tell() == len(big.getvalue()) else 141      # SIGPIPE-like when left unread
        self.assertEqual(pbk.globals_integrity_of(Path("g"), lambda _p: Proc()), ("ok", "role present"))

    def test_an_unreadable_dump_is_blind_not_an_integrity_failure(self):
        # 2026-12-15: root-only 0600 dumps, read by a check running as the checks owner, were "integrity fail"
        found = [("mempalace-20261120.sql.gz", 4, self.NOW - 3600)]
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": d}):
            Path(d, found[0][0]).write_bytes(b"x")
            Path(d, "mempalace-globals-20261120.sql.gz").write_bytes(b"x")
            real_open = open

            def denied(path, *a, **k):
                if str(path).endswith(".sql.gz"):
                    raise PermissionError(13, "Permission denied")
                return real_open(path, *a, **k)
            with mock.patch("builtins.open", denied), \
                    mock.patch.object(pbk, "integrity_of", side_effect=AssertionError("gzip must not run")), \
                    mock.patch.object(pbk, "globals_integrity_of", side_effect=AssertionError("gzip must not run")):
                pbk.integrity_run(Path(d), found, {"ActiveState": "inactive"}, self.NOW)
            done = pbk.read_integrity()["last_completed"]
        self.assertEqual((done["result"], done["why"]), ("unreadable", "unreadable (permission)"))
        self.assertEqual((done["globals"], done["globals_why"]), ("unreadable", "unreadable (permission)"))
        found = self._dumps([4e9] * 3)
        rec = dict(self.good(found), result="unreadable", why="unreadable (permission)", globals="unreadable",
                   globals_why="unreadable (permission)")
        state, fact = pbk.assess(found, self.NOW, self.unit(), "active", self.wrap(rec),
                                 (found[-1][1], found[-1][2]), globals_ok=True)
        self.assertEqual(state, "fail", fact)
        self.assertIn("the check cannot read the dump: unreadable (permission) (blind, not an integrity failure)", fact)
        self.assertIn("the check cannot read the globals file: unreadable (permission)", fact)
        self.assertNotIn("the last integrity run failed", fact)
        self.assertNotIn("globals file failed its integrity check", fact)

    def test_unreadable_names_the_reason_and_passes_a_readable_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "f")
            p.write_bytes(b"x")
            self.assertIsNone(pbk.unreadable(p))
            self.assertEqual(pbk.unreadable(Path(d, "missing")), "unreadable (FileNotFoundError)")
            with mock.patch("builtins.open", side_effect=PermissionError(13, "denied")):
                self.assertEqual(pbk.unreadable(p), "unreadable (permission)")

    def test_a_readable_corrupt_dump_is_still_an_integrity_failure(self):
        found = [("mempalace-20261120.sql.gz", 4, self.NOW - 3600)]
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": d}), \
                mock.patch.object(pbk, "integrity_of", return_value=("fail", "gzip exit 1")):
            Path(d, found[0][0]).write_bytes(b"x")
            pbk.integrity_run(Path(d), found, {"ActiveState": "inactive"}, self.NOW)
            self.assertEqual(pbk.read_integrity()["last_completed"]["result"], "fail")

    def test_the_integrity_run_records_the_globals_result(self):
        found = [("mempalace-20261120.sql.gz", 4, self.NOW - 3600)]
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": d}), \
                mock.patch.object(pbk, "integrity_of", return_value=("ok", "x")):
            Path(d, found[0][0]).write_bytes(b"x")
            pbk.integrity_run(Path(d), found, {"ActiveState": "inactive"}, self.NOW)
            self.assertEqual(pbk.read_integrity()["last_completed"]["globals"], "absent")
            Path(d, "mempalace-globals-20261120.sql.gz").write_bytes(b"x")
            with mock.patch.object(pbk, "globals_integrity_of", return_value=("ok", "role present")):
                pbk.integrity_run(Path(d), found, {"ActiveState": "inactive"}, self.NOW)
            self.assertEqual(pbk.read_integrity()["last_completed"]["globals"], "ok")

    def test_only_dump_names_count_and_oldest_first(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("mempalace-20261120.sql.gz", "mempalace-20261118.sql.gz", ".mempalace-20261121.sql.gz.tmp",
                      "other.sql.gz"):
                Path(d, n).write_bytes(b"x")
            self.assertEqual([x[0] for x in pbk.dumps(Path(d))],
                             ["mempalace-20261118.sql.gz", "mempalace-20261120.sql.gz"])


    # --- the off-host copy (Flow 223d9387: a failed copy on the backup server alerted nobody) ---

    OFF_UNIT = {"LoadState": "loaded", "Result": "success", "ExecMainStatus": "0", "ActiveState": "inactive"}

    def _off(self, found, copies=None, **unit):
        u = dict(self.OFF_UNIT, **unit)
        return {"copies": [found[-2][:2] + (0.0,), found[-1][:2] + (0.0,)] if copies is None else copies, "unit": u}

    def _assess_off(self, off, sizes=(4e9, 4.1e9, 4.2e9)):
        found = self._dumps(list(sizes))
        if callable(off):
            off = off(found)
        return pbk.assess(found, self.NOW, self.unit(), "active", self.wrap(self.good(found)),
                          (found[-1][1], found[-1][2]), None, off)

    def test_offhost_not_configured_says_nothing(self):
        state, fact = self._assess_off(None)
        self.assertEqual(state, "ok", fact)
        self.assertNotIn("off-host", fact)

    def test_offhost_newest_same_size_and_a_good_unit_is_ok(self):
        state, fact = self._assess_off(lambda f: self._off(f))
        self.assertEqual(state, "ok", fact)
        self.assertIn("off-host copy 20261112 same size", fact)
        self.assertIn("off-host unit last result success (exit 0)", fact)

    def test_offhost_behind_the_newest_dump_fails_and_warns_while_the_copy_runs(self):
        behind = lambda f, **u: self._off(f, copies=[f[-2][:2] + (0.0,)], **u)
        state, fact = self._assess_off(lambda f: behind(f))
        self.assertEqual(state, "fail", fact)
        self.assertIn("the newest off-host copy is 20261111, not the newest dump", fact)
        state, fact = self._assess_off(lambda f: behind(f, ActiveState="activating"))
        self.assertEqual(state, "warn", fact)
        self.assertIn("off-host copy still running", fact)

    def test_offhost_unit_active_after_its_run_is_not_a_copy_in_progress(self):
        # r1 F1: a oneshot with RemainAfterExit=yes (or a long-running unit) reads "active" once finished;
        # only "activating" is a copy in progress, so a copy behind or missing must still fail
        behind = self._assess_off(lambda f: self._off(f, copies=[f[-2][:2] + (0.0,)], ActiveState="active"))
        self.assertEqual(behind[0], "fail", behind[1])
        none = self._assess_off(lambda f: self._off(f, copies=[], ActiveState="active"))
        self.assertEqual(none[0], "fail", none[1])

    def test_offhost_size_differs_while_the_copy_runs_warns(self):
        # r1 F3: the docstring's rule (a copy still running only warns) holds on the size branch too
        state, fact = self._assess_off(lambda f: self._off(f, copies=[(f[-1][0], f[-1][1] - 1, 0.0)],
                                                           ActiveState="activating"))
        self.assertEqual(state, "warn", fact)
        self.assertIn("differs in size", fact)

    def test_offhost_size_differs_fails(self):
        state, fact = self._assess_off(lambda f: self._off(f, copies=[(f[-1][0], f[-1][1] - 1, 0.0)]))
        self.assertEqual(state, "fail", fact)
        self.assertIn("differs in size", fact)

    def test_offhost_unit_failed_fails_although_the_copy_is_there(self):
        state, fact = self._assess_off(lambda f: self._off(f, Result="exit-code", ExecMainStatus="1"))
        self.assertEqual(state, "fail", fact)
        self.assertIn("the off-host copy unit's last run failed", fact)

    def test_offhost_unit_not_loaded_fails_whatever_result_it_shows(self):
        # systemctl show on a unit that does not exist prints Result=success ExecMainStatus=0
        state, fact = self._assess_off(lambda f: self._off(f, LoadState="not-found"))
        self.assertEqual(state, "fail", fact)
        self.assertIn("the off-host copy unit is not-found", fact)

    def test_offhost_unreadable_or_empty_fails(self):
        state, fact = self._assess_off({"error": "ssh exit 255"})
        self.assertEqual(state, "fail", fact)
        self.assertIn("the off-host copy could not be read: ssh exit 255", fact)
        state, fact = self._assess_off(lambda f: self._off(f, copies=[]))
        self.assertEqual(state, "fail", fact)
        self.assertIn("no off-host copy", fact)
        state, fact = self._assess_off(lambda f: self._off(f, copies=[], ActiveState="activating"))
        self.assertEqual(state, "warn", fact)

    def test_parse_offhost_shapes(self):
        unit = "Result=success\nExecMainStatus=0\nLoadState=loaded\nActiveState=inactive\n"
        out = pbk.parse_offhost("mempalace-20261230.sql.gz 7346400883 1798626951.8594\n"
                                "mempalace-20261229.sql.gz 7092546671 1798541124.12\n---\n" + unit)
        self.assertEqual([c[:2] for c in out["copies"]],
                         [("mempalace-20261229.sql.gz", 7092546671), ("mempalace-20261230.sql.gz", 7346400883)])
        self.assertEqual(out["unit"]["LoadState"], "loaded")
        self.assertEqual(pbk.parse_offhost("---\n" + unit)["copies"], [])
        self.assertEqual(pbk.parse_offhost("!find-failed\n---\n" + unit),
                         {"error": "the copy directory could not be listed"})
        self.assertEqual(pbk.parse_offhost("secret.txt 12 1.0\n---\n" + unit), {"error": "unexpected output"})
        self.assertEqual(pbk.parse_offhost("mempalace-20261230.sql.gz 1 1.0\n"), {"error": "unexpected output"})
        self.assertEqual(pbk.parse_offhost(""), {"error": "unexpected output"})

    def test_read_offhost_refuses_settings_it_cannot_trust_before_any_ssh(self):
        bad = [("-oProxyCommand=x", "/d", "database-backup.service"), ("host", "rel/dir", "database-backup.service"),
               ("host", "/d/../etc", "database-backup.service"), ("host", "/d;rm", "database-backup.service"),
               ("host", "/d", "x.timer"), ("host", "/d", "a b.service"), ("", "/d", "database-backup.service"),
               # r1 F2: re.match with $ accepted a trailing newline
               ("host\n", "/d", "database-backup.service"), ("host", "/d\n", "database-backup.service"),
               ("host", "/d", "database-backup.service\n")]
        with mock.patch.object(pbk.subprocess, "run", side_effect=AssertionError("ssh ran")):
            for args in bad:
                self.assertEqual(pbk.read_offhost(*args), {"error": "the off-host settings are not understood"},
                                 args)

    def test_read_offhost_argv_and_a_failed_ssh(self):
        seen = []

        def fake(argv, **kw):
            seen.append((argv, kw.get("input")))
            return mock.Mock(returncode=0, stdout="---\nLoadState=loaded\n")
        with mock.patch.object(pbk.subprocess, "run", side_effect=fake):
            pbk.read_offhost("backuphost", "/srv/dumps", "database-backup.service")
        argv, script = seen[0]
        self.assertEqual(argv[:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--"])
        self.assertEqual(argv[6:], ["backuphost", "bash", "-s", "--", "/srv/dumps", "database-backup.service"])
        self.assertIn("sudo -n find", script)
        with mock.patch.object(pbk.subprocess, "run", return_value=mock.Mock(returncode=255, stdout="x")):
            self.assertEqual(pbk.read_offhost("h", "/d", "database-backup.service"), {"error": "ssh exit 255"})
        with mock.patch.object(pbk.subprocess, "run", side_effect=pbk.subprocess.TimeoutExpired("ssh", 90)):
            self.assertEqual(pbk.read_offhost("h", "/d", "database-backup.service"),
                             {"error": "ssh failed (TimeoutExpired)"})

    def _body_line(self, env):
        found = self._dumps([4e9, 4.1e9, 4.2e9])
        lines, calls = [], []

        def fake_read(*a):
            calls.append(a)
            return {"error": "ssh exit 255"}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, dict({"PALACE_CHECKS_DIR": d, "PALACE_BACKUP_DIR": d}, **env)), \
                mock.patch.object(pbk, "dumps", return_value=found), \
                mock.patch.object(pbk, "show", side_effect=lambda *a: dict(self.unit())), \
                mock.patch.object(pbk, "read_offhost", side_effect=fake_read), \
                mock.patch.object(pbk.dt, "datetime", wraps=dt.datetime) as fake_dt, \
                mock.patch.object(pbk, "emit", side_effect=lambda _n, text: lines.append(text)):
            if not env:
                os.environ.pop("PALACE_BACKUP_OFFHOST_HOST", None)
            fake_dt.now.return_value = dt.datetime.fromtimestamp(self.NOW)
            pbk.body(False)
        return lines[0], calls

    def test_body_reads_offhost_only_when_configured(self):
        line, calls = self._body_line({})
        self.assertEqual(calls, [])
        self.assertNotIn("off-host", line)
        line, calls = self._body_line({"PALACE_BACKUP_OFFHOST_HOST": "backuphost",
                                       "PALACE_BACKUP_OFFHOST_DIR": "/srv/dumps"})
        self.assertEqual(calls, [("backuphost", "/srv/dumps", "database-backup.service")])
        self.assertIn("off-host copy could not be read", line)
        self.assertNotIn("backuphost", line)
        self.assertNotIn("/srv/dumps", line)

class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    """Records every statement; the 30 s role timeout cancels a VACUUM unless this session lifted it."""

    def __init__(self, reloptions=None, dead=7):
        self.sql, self.timeout_off, self.reloptions, self.dead = [], False, reloptions, dead

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if sql == "SET statement_timeout = 0":
            self.timeout_off = True
        if sql.startswith("VACUUM") and not self.timeout_off:
            raise RuntimeError("canceling statement due to statement timeout")
        if sql == "SHOW statement_timeout":
            return _FakeCursor(("0",) if self.timeout_off else ("30s",))
        return _FakeCursor((self.dead, self.reloptions))


class PalaceVacuum(unittest.TestCase):
    """palace-vacuum: the session lifts the role's statement_timeout before any VACUUM (2026-11-21)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(self.tmp)})
        p.start()
        self.addCleanup(p.stop)

    def _run(self, argv, conn):
        with contextlib.redirect_stdout(io.StringIO()):
            pvac.main(argv, connect=lambda: conn)
        return (self.tmp / "palace-vacuum.line").read_text().strip()

    def test_the_timeout_is_lifted_first_and_only_with_set(self):
        sql = pvac.statements(["mempalace_kg.MENTIONS"])
        self.assertEqual(sql[0], "SET statement_timeout = 0")
        self.assertTrue(sql[1].startswith("SET lock_timeout"))
        self.assertEqual(sql[2], 'VACUUM (ANALYZE) "mempalace_kg"."MENTIONS"')
        self.assertFalse(any("ALTER ROLE" in s.upper() for s in sql))

    def test_a_vacuum_runs_past_the_role_timeout(self):
        conn = _FakeConn()
        out = self._run(["mempalace_drawers", "mempalace_kg.Drawer"], conn)
        self.assertTrue(out.startswith("CHECK palace-vacuum ok"), out)
        vac = [i for i, s in enumerate(conn.sql) if s.startswith("VACUUM")]
        self.assertEqual(len(vac), 2)
        self.assertLess(conn.sql.index("SET statement_timeout = 0"), vac[0])

    def test_autovacuum_left_off_is_a_warning(self):
        out = self._run([], _FakeConn(reloptions=["autovacuum_enabled=false"]))
        self.assertTrue(out.startswith("CHECK palace-vacuum warn"), out)
        self.assertIn("autovacuum OFF on public.mempalace_drawers", out)

    def test_a_name_that_is_not_a_plain_identifier_never_reaches_postgres(self):
        conn = _FakeConn()
        out = self._run(['mempalace_drawers"; DROP TABLE x; --'], conn)
        self.assertTrue(out.startswith("CHECK palace-vacuum fail"), out)
        self.assertEqual(conn.sql, [])
        for bad in ("a.b.c", "", "1abc", "sch.ta-ble"):
            with self.assertRaises(ValueError):
                pvac.parse_table(bad)

    def test_a_session_where_the_timeout_did_not_lift_fails_before_any_vacuum(self):
        class Ignored(_FakeConn):
            def execute(self, sql, params=None):
                if sql == "SET statement_timeout = 0":
                    self.sql.append(sql)  # accepted, but a pooler reset it
                    return _FakeCursor(None)
                return super().execute(sql, params)

        conn = Ignored()
        out = self._run([], conn)
        self.assertTrue(out.startswith("CHECK palace-vacuum fail · RuntimeError"), out)
        self.assertFalse(any(s.startswith("VACUUM") for s in conn.sql))

    def test_postgres_raising_is_a_fail_line_with_no_text_from_it(self):
        class Boom(_FakeConn):
            def execute(self, sql, params=None):
                raise RuntimeError("secret-looking detail")

        out = self._run([], Boom())
        self.assertTrue(out.startswith("CHECK palace-vacuum fail · RuntimeError"), out)
        self.assertNotIn("secret-looking", out)


class UnitDrift(unittest.TestCase):
    """palace-unit-drift: the installed unit against the repo's, drop-ins named, no unit text in the line."""

    REPO = b"[Service]\nMemoryMax=6G\nEnvironment=EXAMPLE_NOTE=alpha-text\n"
    CTL = "/etc/systemd/system.control/palace-daemon.service.d/"
    # the Watch's parser (plan.realm.watch checks.py LINE): exactly one fact segment between two " · "
    WATCH_LINE = re.compile(r"CHECK (\S+) (ok|warn|fail) · (.*?) · (.*)", re.S)

    def test_identical_with_nothing_on_top_is_ok(self):
        state, fact, _ = udrift.judge(self.REPO, self.REPO, [], False)
        self.assertEqual(state, "ok", fact)

    def test_line_endings_and_final_newlines_are_drift(self):
        for installed in (self.REPO.rstrip(b"\n"), self.REPO + b"\n", self.REPO.replace(b"\n", b"\r\n")):
            state, fact, _ = udrift.judge(installed, self.REPO, [], False)
            self.assertEqual(state, "fail", installed)
            self.assertIn("differs from the repo's from byte", fact)

    def test_the_first_differing_offset_is_reported(self):
        self.assertEqual(udrift.first_difference(b"abcX", b"abcY"), 3)
        self.assertEqual(udrift.first_difference(b"abc", b"abc\n"), 3)
        self.assertIsNone(udrift.first_difference(b"abc", b"abc"))
        fact = udrift.judge(self.REPO.replace(b"6G", b"4G"), self.REPO, [], False)[1]
        self.assertIn(f"from byte {self.REPO.index(b'6G')}", fact)

    def test_a_pending_reload_shows_on_a_differing_and_a_missing_unit(self):
        for installed in (self.REPO.replace(b"6G", b"4G"), None):
            state, fact, _ = udrift.judge(installed, self.REPO, [self.CTL + "50-MemoryMax.conf"], True)
            self.assertEqual(state, "fail")
            self.assertIn("systemd needs a daemon-reload", fact)
            self.assertIn("50-MemoryMax.conf (set-property)", fact)

    def _body_line(self, props, installed):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        frag = tmp / "palace-daemon.service"
        if installed is not None:
            frag.write_bytes(installed)
        props = {"FragmentPath": str(frag), **props}
        with mock.patch.object(udrift, "show", return_value=props), \
             mock.patch.object(udrift, "REPO_UNIT", tmp / "repo.service"), \
             mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp / "c")}):
            (tmp / "repo.service").write_bytes(self.REPO)
            with contextlib.redirect_stdout(io.StringIO()):
                udrift.body()
            return (tmp / "c" / "palace-unit-drift.line").read_text().strip()

    def test_body_reads_both_set_property_files_from_show_and_publishes_one_fact(self):
        out = self._body_line({
            "DropInPaths": f"{self.CTL}50-MemoryMax.conf {self.CTL}50-MemorySwapMax.conf "
                           "/etc/systemd/system/palace-daemon.service.d/zzz-watchdog-345.conf",
            "NeedDaemonReload": "yes",
        }, self.REPO.replace(b"\n", b"\r\n"))
        m = self.WATCH_LINE.fullmatch(out)
        self.assertIsNotNone(m, out)
        self.assertEqual(out.count(" · "), 2, out)
        self.assertEqual(m.group(1, 2), ("palace-unit-drift", "fail"))
        for want in ("50-MemoryMax.conf (set-property)", "50-MemorySwapMax.conf (set-property)",
                     "zzz-watchdog-345.conf", "3 drop-in(s)", "daemon-reload", "from byte"):
            self.assertIn(want, m.group(3))

    def test_body_ok_line_has_the_watch_shape(self):
        out = self._body_line({"DropInPaths": "", "NeedDaemonReload": "no"}, self.REPO)
        m = self.WATCH_LINE.fullmatch(out)
        self.assertIsNotNone(m, out)
        self.assertEqual((m.group(2), out.count(" · ")), ("ok", 2))

    def test_a_drop_in_on_an_identical_unit_is_a_named_warning(self):
        state, fact, _ = udrift.judge(self.REPO, self.REPO, ["/etc/systemd/system/x.service.d/zz-trial.conf"], False)
        self.assertEqual(state, "warn")
        self.assertIn("zz-trial.conf", fact)
        self.assertNotIn("/etc/", fact)

    def test_a_set_property_override_is_named_as_one(self):
        state, fact, _ = udrift.judge(self.REPO, self.REPO, [
            "/etc/systemd/system.control/palace-daemon.service.d/50-MemoryMax.conf",
            "/etc/systemd/system/palace-daemon.service.d/zz-trial.conf",
        ], False)
        self.assertEqual(state, "warn")
        self.assertIn("50-MemoryMax.conf (set-property)", fact)
        self.assertNotIn("zz-trial.conf (set-property)", fact)

    def test_a_pending_reload_is_a_warning(self):
        self.assertEqual(udrift.judge(self.REPO, self.REPO, [], True)[0], "warn")

    def test_a_different_file_fails_with_a_count_and_never_its_text(self):
        installed = self.REPO.replace(b"6G", b"4G").replace(b"alpha-text", b"omega-text")
        state, fact, _ = udrift.judge(installed, self.REPO, ["/a/b/memory.conf"], False)
        self.assertEqual(state, "fail")
        self.assertIn("(4 line(s) differ)", fact)
        self.assertIn("memory.conf", fact)
        for text in ("4G", "6G", "omega-text", "alpha-text", "EXAMPLE_NOTE"):
            self.assertNotIn(text, fact)

    def test_whitespace_counts_as_drift(self):
        self.assertEqual(udrift.judge(self.REPO + b"\n# note\n", self.REPO, [], False)[0], "fail")

    def test_a_unit_that_is_not_a_file_fails(self):
        self.assertEqual(udrift.judge(None, self.REPO, [], False)[0], "fail")

    def test_the_check_compares_against_the_unit_in_its_own_tree(self):
        self.assertEqual(udrift.REPO_UNIT, CHECKS.parent.parent / "palace-daemon.service")
        self.assertTrue(udrift.REPO_UNIT.is_file())


class DaemonRestarts(unittest.TestCase):
    """CHECK palace-daemon-restarts: each failed transition by kind, the watchdog's own named from its
    per-event trigger log, systemd's NRestarts, and a journal proven readable."""

    T = 1795400000.0

    def _j(self, dt_s, msg):
        return f"{self.T + dt_s:.6f} palace-host systemd[1]: palace-daemon.service: {msg}"

    def _rec(self, dt_s, **kw):
        return {"trigger": "pinned-memory", "at": self.T + dt_s, "swap": 3 << 30, "swap_max": 3 << 30,
                "pinned_s": 300, "high_events": 9, "stalled_ticks": 5, "good_ticks": 0, **kw}

    def test_a_pinned_memory_request_is_named_with_its_trigger(self):
        lines = [self._j(0, "Watchdog request (last status: n/a)!"),
                 self._j(1, "Failed with result 'watchdog'.")]
        stops = drest.classify(lines, [self._rec(-5)])
        self.assertEqual([(k, d) for _a, k, d in stops],
                         [("watchdog: pinned-memory", "swap 3072 of 3072 MiB, pinned 300 s")])
        out = drest.build(stops, True, nrestarts=1)
        self.assertRegex(out, SHAPE)
        self.assertIn("warn", out.split(" · ")[0])
        self.assertIn("watchdog: pinned-memory ×1", out)
        self.assertIn("systemd NRestarts 1", out)

    def test_the_journal_wording_systemd_really_writes(self):
        """Captured from a transient Type=notify unit that sent WATCHDOG=trigger through sd_watchdog.sd_notify
        (systemd 259, 2026-12-15), the unit name swapped in."""
        lines = [self._j(0, "Watchdog request (last status: <unset>)!"),
                 self._j(0.01, "Killing process 1936601 (python3) with signal SIGABRT."),
                 self._j(0.02, "Main process exited, code=killed, status=6/ABRT"),
                 self._j(0.03, "Failed with result 'watchdog'.")]
        stops = drest.classify(lines, [self._rec(-3)])
        self.assertEqual([k for _a, k, _d in stops], ["watchdog: pinned-memory"])

    def test_two_triggers_each_name_their_own_request(self):
        """The old single file kept only the last trigger; the log names both."""
        lines = [self._j(0, "Watchdog request (last status: n/a)!"), self._j(1, "Failed with result 'watchdog'."),
                 self._j(900, "Watchdog request (last status: n/a)!"), self._j(901, "Failed with result 'watchdog'.")]
        stops = drest.classify(lines, [self._rec(-5, pinned_s=310), self._rec(895, pinned_s=420)])
        self.assertEqual([d for _a, _k, d in stops],
                         ["swap 3072 of 3072 MiB, pinned 310 s", "swap 3072 of 3072 MiB, pinned 420 s"])

    def test_a_record_after_the_request_or_too_old_does_not_name_it(self):
        lines = [self._j(0, "Watchdog request (last status: n/a)!"), self._j(1, "Failed with result 'watchdog'.")]
        for rec in (self._rec(5), self._rec(-121)):
            self.assertEqual([k for _a, k, _d in drest.classify(lines, [rec])], ["watchdog: requested"])
        self.assertEqual([k for _a, k, _d in drest.classify(lines, [self._rec(-120)])], ["watchdog: pinned-memory"])

    def test_a_timeout_is_a_hang(self):
        lines = [self._j(0, "Watchdog timeout (limit 3min)!"), self._j(1, "Failed with result 'watchdog'.")]
        self.assertEqual([k for _a, k, _d in drest.classify(lines, [self._rec(-5)])], ["watchdog: hang"])

    def test_other_results_count_and_three_stops_fail(self):
        lines = [self._j(0, "Failed with result 'oom-kill'."), self._j(10, "Failed with result 'signal'."),
                 self._j(20, "Watchdog timeout (limit 3min)!"), self._j(21, "Failed with result 'watchdog'."),
                 "garbage line", self._j(30, "Started palace-daemon.service")]
        stops = drest.classify(lines, [])
        self.assertEqual([k for _a, k, _d in stops], ["oom-kill", "signal", "watchdog: hang"])
        self.assertTrue(drest.build(stops, True).startswith("CHECK palace-daemon-restarts fail · 3 "))

    def test_none_is_ok_and_an_unread_journal_is_not(self):
        out = drest.build([], True, nrestarts=0)
        self.assertTrue(out.startswith("CHECK palace-daemon-restarts ok · no failed transition"))
        self.assertIn("NRestarts 0", out)
        self.assertIn("NRestarts ?", drest.build([], True))
        out = drest.build([], False, "rc 1: boom")
        self.assertTrue(out.startswith("CHECK palace-daemon-restarts fail · "))
        self.assertIn("rc 1: boom", out)

    def test_the_journal_counts_as_read_only_with_a_system_manager_line(self):
        ok = lambda _cmd: (0, f"{self.T:.6f} palace-host systemd[1]: Started x.timer.\n", "")
        self.assertEqual(drest.journal_readable(ok), (True, ""))
        # rc 0 and nothing shown: a user without journal access, or an empty window: not a zero
        empty = lambda _cmd: (0, "-- No entries --\n", "")
        readable, why = drest.journal_readable(empty)
        self.assertFalse(readable)
        self.assertIn("no line from the system manager", why)
        self.assertEqual(drest.journal_readable(lambda _cmd: (1, "", "denied"))[0], False)
        partial = (1, f"{self.T:.6f} palace-host systemd[1]: Started x.timer.\n", "some files unreadable")
        self.assertEqual(drest.journal_readable(lambda _cmd: partial), (False, "rc 1: some files unreadable"))

        def gone(_cmd):
            raise FileNotFoundError("journalctl")

        self.assertEqual(drest.journal_readable(gone), (False, "FileNotFoundError"))
        self.assertIn("_PID=1", drest.MARKER_CMD)

    def _main(self, marker, journal, nrest="2\n"):
        def fake(cmd):
            if cmd == drest.MARKER_CMD:
                return marker
            if cmd == drest.JOURNAL_CMD:
                return journal
            if cmd == drest.NRESTARTS_CMD:
                return (0, nrest, "")
            raise AssertionError(cmd)

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with mock.patch.object(drest, "_run", side_effect=fake), \
             mock.patch.object(drest, "TRIGGER_PATH", tmp / "none.jsonl"), \
             mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}), \
             contextlib.redirect_stdout(io.StringIO()):
            drest.main()
        return (tmp / "palace-daemon-restarts.line").read_text().strip()

    def test_main_needs_the_access_proof_before_it_says_ok(self):
        pid1 = (0, f"{self.T:.6f} palace-host systemd[1]: Started x.timer.\n", "")
        quiet = (0, "", "")
        self.assertTrue(self._main(pid1, quiet).startswith("CHECK palace-daemon-restarts ok · "))
        self.assertIn("NRestarts 2", self._main(pid1, quiet))
        unread = self._main((0, "-- No entries --\n", ""), quiet)
        self.assertTrue(unread.startswith("CHECK palace-daemon-restarts fail · "), unread)
        failed = (0, self._j(0, "Failed with result 'oom-kill'.") + "\n", "")
        self.assertTrue(self._main(pid1, failed).startswith("CHECK palace-daemon-restarts warn · 1 "))
        self.assertTrue(self._main(pid1, (1, "", "denied")).startswith("CHECK palace-daemon-restarts fail · "))

    def test_nrestarts_is_read_from_systemd(self):
        self.assertEqual(drest.nrestarts(lambda _cmd: (0, "3\n", "")), 3)
        self.assertIsNone(drest.nrestarts(lambda _cmd: (1, "", "no unit")))
        self.assertIsNone(drest.nrestarts(lambda _cmd: (1, "3\n", "failed")))
        self.assertIsNone(drest.nrestarts(lambda _cmd: (0, "x\n", "")))

    def test_bad_trigger_records_are_skipped_and_counted(self):
        good = self._rec(-5)
        bad = [dict(good, trigger="other"), dict(good, at=float("nan")), dict(good, at=True),
               dict(good, swap=-1), dict(good, pinned_s=2**60), dict(good, swap_max="3G"), [1, 2],
               dict(good, trigger=[]), dict(good, trigger={}), dict(good, stalled_ticks=-1),
               {k: v for k, v in good.items() if k != "good_ticks"}]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watchdog-triggers.jsonl"
            p.write_text("\n".join([json.dumps(good)] + [json.dumps(b) for b in bad] + ["{not json", "[" * 100000])
                         + "\n")
            recs, n_bad = drest.read_triggers(p)
            self.assertEqual((len(recs), n_bad), (1, len(bad) + 2))
            self.assertEqual(drest.read_triggers(Path(d) / "absent"), ([], 0))
        self.assertIn("9 unreadable trigger record(s)", drest.build([], True, nrestarts=0, bad_records=9))

    def test_it_reads_the_log_the_watchdog_writes(self):
        import sd_watchdog

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "watchdog-triggers.jsonl")
            for s in (301, 302):
                sd_watchdog.record_trigger("pinned-memory", {"pinned_s": s, "swap": 1, "swap_max": 1, "stalled_ticks": 5, "good_ticks": 0}, p)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            recs, bad = drest.read_triggers(Path(p))
        self.assertEqual(([r["pinned_s"] for r in recs], bad), ([301, 302], 0))
        self.assertEqual(Path(sd_watchdog.TRIGGER_PATH), drest.TRIGGER_PATH)

    def test_the_log_keeps_its_last_lines_and_never_follows_a_link(self):
        import sd_watchdog

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "watchdog-triggers.jsonl")
            with mock.patch.object(sd_watchdog, "TRIGGER_KEEP", 3):
                for s in range(5):
                    sd_watchdog.record_trigger("pinned-memory", {"pinned_s": s, "swap": 1, "swap_max": 1, "stalled_ticks": 5, "good_ticks": 0}, p)
            recs, _ = drest.read_triggers(Path(p))
            self.assertEqual([r["pinned_s"] for r in recs], [2, 3, 4])
            victim = os.path.join(d, "victim")
            with open(victim, "w") as f:
                f.write("keep")
            link = os.path.join(d, "linked.jsonl")
            os.symlink(victim, link)
            sd_watchdog.record_trigger("pinned-memory", {"pinned_s": 1, "swap": 1, "swap_max": 1, "stalled_ticks": 5, "good_ticks": 0}, link)
            with open(victim) as f:
                self.assertEqual(f.read(), "keep")

class RssStep(unittest.TestCase):
    """palace-rss-step: a step in the daemon's RSS + swap between two 5-minute samples (#323)."""

    GB = rss.GIB
    WATCH_LINE = re.compile(r"CHECK (\S+) (ok|warn|fail) · (.*?) · (.*)", re.S)
    MONO = 100_000.0  # boot-clock seconds: room for a step HOLD_S back
    WALL = 1_797_000_000.0

    def cur(self, rss_gb, swap_gb=0.0, pid=100, start=500):
        return {"pid": pid, "start": start, "rss_kb": int(rss_gb * self.GB), "swap_kb": int(swap_gb * self.GB)}

    def prev(self, rss_gb, ago, swap_gb=0.0, pid=100, start=500, boot="B", **extra):
        return {**self.cur(rss_gb, swap_gb, pid, start), "boot": boot,
                "mono": self.MONO - ago, "at": self.WALL - ago, **extra}

    def held(self, gb, ago):
        return {"kb": int(gb * self.GB), "mono": self.MONO - ago, "at": self.WALL - ago}

    def judge(self, prev, cur, mono=None, boot="B", why=""):
        return rss.judge(prev, cur, boot, self.MONO if mono is None else mono, self.WALL, 2.0, 4.0, why)

    # ── the judge ──────────────────────────────────────────────────────

    def test_the_11_04_step_fails(self):
        # 12:13 1.19 GB -> 12:18 5.38 GB, same process
        state, fact, nxt, keep = self.judge(self.prev(1.19, 300), self.cur(5.38))
        self.assertEqual(state, "fail", fact)
        self.assertIn("+4.19 GiB in 5 min", fact)
        self.assertIn("#323", nxt)
        self.assertEqual(keep["step"]["mono"], self.MONO)

    def test_a_small_rise_is_ok(self):
        state, fact, _, keep = self.judge(self.prev(1.0, 300), self.cur(1.3))
        self.assertEqual(state, "ok", fact)
        self.assertNotIn("step", keep)

    def test_the_step_boundary_is_inclusive(self):
        self.assertEqual(self.judge(self.prev(1.0, 300), self.cur(3.0))[0], "fail")
        below = dict(self.cur(1.0), rss_kb=int(3.0 * self.GB) - 1)
        self.assertEqual(self.judge(self.prev(1.0, 300), below)[0], "ok")

    def test_the_warn_boundary_is_inclusive(self):
        self.assertEqual(self.judge(self.prev(3.9, 300), self.cur(4.0))[0], "warn")
        below = dict(self.cur(3.9), rss_kb=int(4.0 * self.GB) - 1)
        self.assertEqual(self.judge(self.prev(3.9, 300), below)[0], "ok")

    def test_swap_counts_so_reclaim_does_not_hide_growth(self):
        # RSS fell (pushed to swap under MemoryHigh) but the process grew by 2.5 GiB
        state, fact, _, _ = self.judge(self.prev(3.0, 300), self.cur(2.5, swap_gb=3.0))
        self.assertEqual(state, "fail", fact)

    def test_a_restart_is_not_a_step(self):
        state, fact, _, _ = self.judge(self.prev(0.1, 300, pid=1), self.cur(3.0, pid=2))
        self.assertEqual(state, "ok", fact)
        self.assertIn("restarted since the last sample", fact)

    def test_a_restart_that_reuses_the_pid_is_a_restart(self):
        state, fact, _, keep = self.judge(
            self.prev(0.1, 300, start=500, step=self.held(4.0, 600)), self.cur(3.0, start=900))
        self.assertEqual(state, "ok", fact)
        self.assertIn("restarted since the last sample", fact)
        self.assertNotIn("step", keep, "a held step belongs to the old process")

    def test_a_sample_from_another_boot_is_no_baseline(self):
        state, fact, _, _ = self.judge(self.prev(0.1, 300, boot="OLD"), self.cur(3.0), boot="NEW")
        self.assertEqual(state, "ok", fact)
        self.assertIn("since a reboot", fact)

    def test_the_window_boundary(self):
        self.assertEqual(self.judge(self.prev(0.1, rss.WINDOW_S), self.cur(3.0))[0], "fail")
        state, fact, _, _ = self.judge(self.prev(0.1, rss.WINDOW_S + 1), self.cur(3.0))
        self.assertEqual(state, "ok", fact)
        self.assertIn("no sample in the last 15 min", fact)

    def test_the_clock_is_the_boot_clock_not_the_wall(self):
        # The wall clock jumped back an hour; the boot clock says 5 min: still a step.
        p = self.prev(0.1, 300)
        p["at"] = self.WALL + 3600
        self.assertEqual(self.judge(p, self.cur(3.0))[0], "fail")
        # A held step 1 h old on the boot clock holds, whatever the wall says.
        p = self.prev(3.0, 300, step=dict(self.held(4.0, 3600), at=self.WALL + 7 * 3600))
        self.assertEqual(self.judge(p, self.cur(3.1))[0], "warn")

    def test_a_seen_step_holds_the_line_at_warn_then_expires_on_the_boundary(self):
        held = self.held(4.2, 600)
        state, fact, _, keep = self.judge(self.prev(3.0, 300, step=held), self.cur(3.1))
        self.assertEqual(state, "warn", fact)
        self.assertIn("stepped +4.20 GiB", fact)
        self.assertEqual(keep["step"], held)
        edge = self.held(4.2, rss.HOLD_S)
        self.assertEqual(self.judge(self.prev(3.0, 300, step=edge), self.cur(3.1))[0], "warn")
        old = self.held(4.2, rss.HOLD_S + 1)
        state, _, _, keep = self.judge(self.prev(3.0, 300, step=old), self.cur(3.1))
        self.assertEqual(state, "ok")
        self.assertNotIn("step", keep)

    def test_a_restart_drops_a_held_step(self):
        state, _, _, keep = self.judge(self.prev(5.0, 300, pid=1, step=self.held(4.2, 600)), self.cur(0.2, pid=2))
        self.assertEqual(state, "ok")
        self.assertNotIn("step", keep)

    def test_high_memory_without_a_step_warns(self):
        state, fact, _, _ = self.judge(self.prev(5.0, 300, swap_gb=3.0), self.cur(5.1, swap_gb=3.0))
        self.assertEqual(state, "warn", fact)
        self.assertIn("at or above 4 GiB", fact)

    def test_no_process_fails_names_why_and_keeps_no_sample(self):
        state, fact, _, keep = self.judge(self.prev(1.0, 300), None, why="the daemon changed while it was read")
        self.assertEqual(state, "fail")
        self.assertIn("changed while it was read", fact)
        self.assertIsNone(keep)

    def test_a_malformed_sample_is_no_baseline_and_never_raises(self):
        good = self.prev(1.0, 300, step=self.held(3.0, 600))
        breaks = [
            {}, [], "x", {"pid": 100, "at": "bad"},
            {k: v for k, v in good.items() if k != "rss_kb"},
            {k: v for k, v in good.items() if k != "start"},
            {k: v for k, v in good.items() if k != "boot"},
            {k: v for k, v in good.items() if k != "mono"},
            dict(good, rss_kb=-1), dict(good, swap_kb=1.5), dict(good, pid=True), dict(good, pid=0),
            dict(good, mono=float("nan")), dict(good, at=float("inf")), dict(good, mono="1"),
            dict(good, step={"kb": 1}), dict(good, step={"kb": "x", "mono": 1.0, "at": 1.0}),
            dict(good, step=[1]), dict(good, boot=""),
        ]
        for bad in breaks:
            state, fact, _, keep = self.judge(bad, self.cur(5.0))
            self.assertIn("unusable", fact, bad)
            self.assertEqual(state, "warn", bad)  # 5 GiB still warns on its own; no step invented
            self.assertNotIn("step", keep, bad)
        self.assertTrue(rss.valid_sample(good))

    # ── reading the process ────────────────────────────────────────────

    def _proc(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        return tmp

    def _put(self, proc, pid, status, start=500):
        (proc / str(pid)).mkdir(exist_ok=True)
        (proc / str(pid) / "status").write_text(status)
        fields = ["S"] + ["0"] * 18 + [str(start)] + ["0"] * 30
        (proc / str(pid) / "stat").write_text(f"{pid} (python3 (x)) " + " ".join(fields) + "\n")

    def test_read_status_needs_both_fields(self):
        proc = self._proc()
        self._put(proc, 7, "Name:\tpython\nVmRSS:\t  1234 kB\nVmSwap:\t  56 kB\n")
        self.assertEqual(rss.read_status(7, proc), {"rss_kb": 1234, "swap_kb": 56})
        self._put(proc, 8, "Name:\tpython\nState:\tZ (zombie)\n")
        self.assertIsNone(rss.read_status(8, proc))
        self._put(proc, 10, "Name:\tpython\nVmRSS:\t  1234 kB\n")
        self.assertIsNone(rss.read_status(10, proc), "no VmSwap is not a zero-swap reading")
        self._put(proc, 11, "VmRSS:\t  1234 kB\nVmSwap:\t  x kB\n")
        self.assertIsNone(rss.read_status(11, proc))
        self.assertIsNone(rss.read_status(9, proc))
        self.assertIsNone(rss.read_status(0, proc))

    def test_start_time_reads_field_22_past_a_paren_in_the_name(self):
        proc = self._proc()
        self._put(proc, 7, "VmRSS:\t1 kB\nVmSwap:\t0 kB\n", start=4242)
        self.assertEqual(rss.start_time(7, proc), 4242)
        self.assertIsNone(rss.start_time(9, proc))

    def test_collect_reads_one_process(self):
        proc = self._proc()
        self._put(proc, 7, "VmRSS:\t100 kB\nVmSwap:\t5 kB\n", start=11)
        with mock.patch.object(rss, "uptime_clock", return_value=321.0), mock.patch.object(rss.time, "time", return_value=1.7e9):
            cur, why = rss.collect(lambda: 7, proc)
        self.assertEqual((cur, why), ({"pid": 7, "start": 11, "rss_kb": 100, "swap_kb": 5, "mono": 321.0, "at": 1.7e9}, ""))

    def test_collect_stamps_the_memory_read_not_the_start_of_a_slow_collection(self):
        """Each systemctl call may take seconds: the sample's clocks are those of its memory read."""
        proc = self._proc()
        self._put(proc, 7, "VmRSS:\t100 kB\nVmSwap:\t5 kB\n", start=11)
        clock = [890.0]

        def slow_pid():
            clock[0] += 30.0  # a slow systemctl
            return 7

        with mock.patch.object(rss, "uptime_clock", side_effect=lambda: clock[0]), \
             mock.patch.object(rss.time, "time", side_effect=lambda: 1.7e9 + clock[0]):
            cur, _ = rss.collect(slow_pid, proc)
        self.assertEqual((cur["mono"], cur["at"]), (920.0, 1.7e9 + 920.0), "after the first lookup, before the second")
        self.assertEqual(clock[0], 950.0)

    def test_body_judges_over_the_time_between_readings(self):
        """Previous reading at boot second 0; this collection starts at 890 but reads memory at 950:
        the readings are more than 15 min apart, so a 3 GiB rise is no step."""
        tmp = self._proc()
        (tmp / ".palace-rss-step.sample").write_text(json.dumps(
            {"boot": "B", "pid": 100, "start": 500, "rss_kb": self.GB, "swap_kb": 0, "mono": 0.0, "at": 1.7e9}))
        text, _ = self._run_body(tmp, self.cur(4.0), 950.0, started=890.0)
        self.assertIn("no sample in the last 15 min", text)
        self.assertNotIn(" fail · ", text)

    def test_collect_fails_when_the_daemon_changes_under_the_read(self):
        proc = self._proc()
        self._put(proc, 7, "VmRSS:\t100 kB\nVmSwap:\t5 kB\n", start=11)
        pids = iter([7, 8, 7, 8])  # MainPID moves between the two reads, twice
        cur, why = rss.collect(lambda: next(pids), proc)
        self.assertIsNone(cur)
        self.assertIn("changed while it was read", why)

    def test_collect_uses_the_modules_main_pid_by_default(self):
        """The default is looked up at call time, so the unit's MainPID (or a patch of it) is what is read."""
        me = os.getpid()
        with mock.patch.object(rss, "main_pid", return_value=me):
            cur, why = rss.collect()
        self.assertEqual(why, "")
        self.assertEqual(cur["pid"], me)
        self.assertGreater(cur["rss_kb"], 0)

    def test_collect_retries_once(self):
        proc = self._proc()
        self._put(proc, 7, "VmRSS:\t100 kB\nVmSwap:\t5 kB\n", start=11)
        pids = iter([7, 8, 7, 7])
        cur, _ = rss.collect(lambda: next(pids), proc)
        self.assertEqual(cur["pid"], 7)

    # ── the sample file ────────────────────────────────────────────────

    def test_save_writes_a_private_file_and_leaves_no_temp(self):
        tmp = self._proc()
        with mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}), mock.patch("os.umask", return_value=0):
            os.umask(0o022)
            self.assertEqual(rss.save({"a": 1}), "")
        f = tmp / ".palace-rss-step.sample"
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(f.read_text()), {"a": 1})
        self.assertEqual([p.name for p in tmp.iterdir()], [f.name], "no temp file left")

    def test_save_never_follows_a_planted_temp_name(self):
        tmp = self._proc()
        target = tmp / "victim"
        target.write_text("keep")
        os.symlink(target, tmp / ".palace-rss-step.sample.tmp")  # the old fixed temp name
        with mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}):
            self.assertEqual(rss.save({"a": 1}), "")
        self.assertEqual(target.read_text(), "keep")

    def test_a_failed_save_turns_ok_into_warn_and_says_so(self):
        tmp = self._proc()
        with mock.patch.object(rss, "collect", return_value=(dict(self.cur(1.0), mono=1_000.0, at=1.7e9), "")), \
             mock.patch.object(rss, "boot_id", return_value="B"), \
             mock.patch.object(rss, "save", return_value="PermissionError"), \
             mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}):
            with contextlib.redirect_stdout(io.StringIO()):
                rss.body()
        text = (tmp / "palace-rss-step.line").read_text()
        self.assertIn(" warn · ", text)
        self.assertIn("not saved (PermissionError)", text)

    def test_an_unreadable_sample_file_reads_as_unusable(self):
        tmp = self._proc()
        (tmp / ".palace-rss-step.sample").write_text("{not json")
        with mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}):
            self.assertEqual(rss.load_prev(), {})
            (tmp / ".palace-rss-step.sample").write_text("[" * 200_000 + "]" * 200_000)  # RecursionError in json
            self.assertEqual(rss.load_prev(), {})
            text, _ = self._run_body(tmp, self.cur(1.0), 1_000.0)
            self.assertIn("the previous sample is unusable: no baseline", text)
            (tmp / ".palace-rss-step.sample").unlink()
            self.assertIsNone(rss.load_prev())

    def test_the_worst_case_run_fits_the_units_timeout(self):
        unit = (Path(__file__).resolve().parents[1] / "scripts/systemd/palace-check-rss-step.service").read_text()
        self.assertIn("TimeoutStartSec=1min\n", unit)
        self.assertLess(rss.LOCK_WAIT_S + 4 * rss.SYSTEMCTL_TIMEOUT_S, 60 - 10, "lock wait + 2 tries x 2 systemctl")

    # ── end to end ─────────────────────────────────────────────────────

    def test_body_keeps_the_sample_and_the_second_run_sees_the_step(self):
        tmp = self._proc()
        readings = iter([(dict(self.cur(1.2, pid=42), mono=1_000.0, at=1.7e9), ""),
                         (dict(self.cur(5.4, pid=42), mono=1_300.0, at=1.7e9 + 300), "")])
        with mock.patch.object(rss, "collect", side_effect=lambda: next(readings)), \
             mock.patch.object(rss, "boot_id", return_value="B"), \
             mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}):
            lines = []
            for _ in range(2):
                with contextlib.redirect_stdout(io.StringIO()):
                    rss.body()
                lines.append((tmp / "palace-rss-step.line").read_text().strip())
        self.assertIn(" ok · ", lines[0])
        m = self.WATCH_LINE.fullmatch(lines[1])
        self.assertIsNotNone(m, lines[1])
        self.assertEqual(lines[1].count(" · "), 2, lines[1])
        self.assertEqual(m.group(1, 2), ("palace-rss-step", "fail"))
        self.assertTrue((tmp / ".palace-rss-step.sample").is_file())

    def test_a_discovery_error_replaces_an_ok_line_with_a_fail(self):
        tmp = self._proc()
        (tmp / "palace-rss-step.line").write_text("CHECK palace-rss-step ok · old · owner palace lane\n")
        err = rss.subprocess.CalledProcessError(1, ["systemctl"])
        with mock.patch.object(rss, "main_pid", side_effect=err), \
             mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rss.run(rss.NAME, rss.body), 0)
        self.assertIn(" fail · ", (tmp / "palace-rss-step.line").read_text())

    def test_huge_numbers_are_no_baseline_and_never_raise(self):
        good = self.prev(1.0, 300, step=self.held(3.0, 600))
        for bad in (dict(good, mono=10**400), dict(good, at=10**400), dict(good, rss_kb=10**400),
                    dict(good, swap_kb=2**60), dict(good, step=dict(self.held(3.0, 600), at=1e300)),
                    dict(good, step=dict(self.held(3.0, 600), kb=10**400)), dict(good, start=10**400)):
            state, fact, _, keep = self.judge(bad, self.cur(5.0))
            self.assertIn("unusable", fact)
            self.assertNotIn("step", keep)
        self.assertEqual(rss._clock(1e300), "?")

    def _run_body(self, tmp, cur, mono, started=None):
        """One body() whose collect read memory at boot second ``mono`` (and began at ``started``)."""
        with mock.patch.object(rss, "collect", return_value=(dict(cur, mono=mono, at=1.7e9 + mono), "")), \
             mock.patch.object(rss, "boot_id", return_value="B"), \
             mock.patch.object(rss, "uptime_clock", return_value=mono if started is None else started), \
             mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(tmp)}):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rss.body()
        line_file = tmp / "palace-rss-step.line"
        return (line_file.read_text() if line_file.exists() else ""), err.getvalue()

    def test_an_overlapping_run_waits_for_the_lock_and_writes_nothing(self):
        tmp = self._proc()
        held = os.open(tmp / ".palace-rss-step.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, held)
        rss.fcntl.flock(held, rss.fcntl.LOCK_EX)
        orig = rss._lock
        with mock.patch.object(rss, "_lock", lambda p, wait_s=None: orig(p, 0.3)):
            text, err = self._run_body(tmp, self.cur(1.0), 1_000.0)
        self.assertEqual(text, "", "a run that could not take the lock writes no line")
        self.assertFalse((tmp / ".palace-rss-step.sample").exists())
        self.assertIn("another run holds the lock", err)
        rss.fcntl.flock(held, rss.fcntl.LOCK_UN)
        text, _ = self._run_body(tmp, self.cur(1.0), 1_000.0)
        self.assertIn(" ok · ", text)

    def test_a_failed_replace_keeps_the_old_baseline_says_so_and_the_next_run_recovers(self):
        tmp = self._proc()
        text, _ = self._run_body(tmp, self.cur(1.0), 1_000.0)  # sample 1: 1 GiB
        self.assertIn(" ok · ", text)
        sample = tmp / ".palace-rss-step.sample"
        before = sample.read_text()
        real = os.replace

        def refuse_sample(src, dst):
            if str(dst).endswith(".sample"):
                raise PermissionError(13, "refused")
            return real(src, dst)

        with mock.patch.object(rss.os, "replace", side_effect=refuse_sample):
            text, _ = self._run_body(tmp, self.cur(4.5), 1_300.0)  # a 3.5 GiB step that cannot be kept
        self.assertIn(" fail · ", text)
        self.assertIn("not saved (PermissionError)", text)
        self.assertIn("compares with the previous sample", text)
        self.assertIn("the step seen now is not kept", text)
        self.assertEqual(sample.read_text(), before, "the old baseline is intact")
        self.assertEqual(sorted(p.name for p in tmp.iterdir() if p.name.endswith(".tmp")), [], "no temp left")
        text, _ = self._run_body(tmp, self.cur(1.1), 1_500.0)  # recovered: compares with sample 1 (500 s old)
        self.assertIn(" ok · ", text)
        self.assertIn("+0.10 GiB in 8 min", text)

    def test_bad_thresholds_fall_back_to_the_defaults(self):
        for bad in ("x", "0", "-3", "inf", "-inf", "nan"):
            with mock.patch.dict(os.environ, {"PALACE_RSS_STEP_GIB": bad}):
                self.assertEqual(rss.gib_env("PALACE_RSS_STEP_GIB", 2.0), 2.0, bad)

class GsAuthHostOffline(unittest.TestCase):
    """A desktop that is asleep or powered off is a warn ("asleep or off"), not a fail: the service
    on it is not down, nothing on it can be restarted, and the next run reads it again. Only an ssh
    CONNECT that gets no answer counts; a host that answers and refuses is still a fail."""

    def _ssh(self, rc, stderr, stdout=""):
        done = mock.Mock(returncode=rc, stdout=stdout, stderr=stderr)
        with mock.patch.object(gs.subprocess, "run", return_value=done):
            return gs.read_host("h1")

    def test_a_connect_that_gets_no_answer_reads_offline(self):
        for err in (
            "ssh: connect to host 192.0.2.9 port 22: Connection timed out\r\n",
            "ssh: connect to host 192.0.2.9 port 22: No route to host\r\n",
            "ssh: connect to host 192.0.2.9 port 22: Host is down\r\n",
            "ssh: connect to host 192.0.2.9 port 22: Network is unreachable\r\n",
        ):
            with self.subTest(err=err):
                self.assertIs(self._ssh(255, err), gs.OFFLINE)

    def test_a_host_that_answers_is_never_offline(self):
        for err in (
            "ssh: connect to host 192.0.2.9 port 22: Connection refused\r\n",
            "jp@h1: Permission denied (publickey).\r\n",
            "ssh: Could not resolve hostname h1: Name or service not known\r\n",
            "",
        ):
            with self.subTest(err=err):
                self.assertIsNone(self._ssh(255, err))
        # a remote run that fails after connecting is not offline, even if a command it ran
        # printed an ssh-shaped line (only ssh's own exit 255 is a connect failure)
        self.assertIsNone(
            self._ssh(1, "ssh: connect to host 192.0.2.9 port 22: Connection timed out\n")
        )

    def test_an_ssh_that_hangs_is_not_offline(self):
        with mock.patch.object(
            gs.subprocess, "run", side_effect=gs.subprocess.TimeoutExpired("ssh", 60)
        ):
            self.assertIsNone(gs.read_host("h1"))

    def test_offline_warns_and_says_nothing_needs_doing(self):
        out = gs.assess([("main", "required", _host(True)), ("second", "open", gs.OFFLINE)], NOW)
        self.assertRegex(out, SHAPE)
        self.assertTrue(out.startswith("CHECK palace-gs-auth warn"), out)
        self.assertIn("second asleep or off", out)
        self.assertNotIn("unreachable", out)
        self.assertIn("next run reads it again", out)
        self.assertNotIn("restart gnome-speaks", out)

    def test_a_real_failure_elsewhere_still_fails(self):
        out = gs.assess([("main", "required", None), ("second", "open", gs.OFFLINE)], NOW)
        self.assertTrue(out.startswith("CHECK palace-gs-auth fail"), out)
        self.assertIn("main unreachable", out)
        self.assertIn("second asleep or off", out)

    def test_offline_beside_another_warn_keeps_the_warn_advice(self):
        caller = _host(True, [[900.0, "refused"]])
        out = gs.assess([("main", "required", caller), ("second", "open", gs.OFFLINE)], NOW)
        self.assertTrue(out.startswith("CHECK palace-gs-auth warn"), out)
        self.assertIn("find the refused caller", out)

    def test_the_line_never_carries_what_ssh_printed(self):
        r = self._ssh(255, "ssh: connect to host 192.0.2.9 port 22: Connection timed out\r\n")
        out = gs.assess([("second", "open", r)], NOW)
        self.assertNotIn("192.0.2.9", out)
