"""A wing with edge whitespace is stripped before it is slugged (live probe after #461's deploy, 12-26).

``normalize_wing_slug`` turns every character outside [a-z0-9_] into "_", edge whitespace included, so a body
validator that slugged the unstripped value turned "money " into "money_": POST /silent-save answered 500 ("name
contains invalid characters", the store rejects an edge underscore), and the hold gate saw "money_", not "money".
Every write body and every read filter strips first.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

import main
import rooms
from search_models import (
    BackfillAgeBody,
    MemoryBody,
    MineBody,
    SearchAgeFusedBody,
    SearchHybridBody,
    SearchKeywordBody,
    SilentSaveBody,
)
from tests.test_diary_honours_holds import _LockDir

PADDED = ["money ", " money", "\tmoney\n", " money  ", "\u00a0money\u00a0"]


class PaddedWingBodies(unittest.TestCase):
    def test_silent_save_strips_before_it_slugs(self):
        for raw in PADDED + ["dreamteam "]:
            with self.subTest(wing=raw):
                body = SilentSaveBody(entry="e", wing=raw)
                self.assertEqual(body.wing, raw.strip().lower().replace("\u00a0", ""))

    def test_the_other_write_bodies_strip_too(self):
        for raw in PADDED:
            with self.subTest(wing=raw):
                self.assertEqual(MemoryBody(content="c", wing=raw).wing, "money")
                self.assertEqual(MineBody(dir="/x", wing=raw).wing, "money")

    def test_read_filters_strip_too(self):
        for raw in PADDED:
            with self.subTest(wing=raw):
                self.assertEqual(SearchKeywordBody(query="q", wing=raw).wing, "money")
                self.assertEqual(SearchHybridBody(query="q", wing=raw).wing, "money")
                self.assertEqual(SearchAgeFusedBody(query="q", wing=raw).wing, "money")
                self.assertEqual(BackfillAgeBody(wing=raw).wing, "money")

    def test_an_all_whitespace_wing_keeps_its_old_meaning(self):
        self.assertEqual(SilentSaveBody(entry="e", wing="  ").wing, "")
        self.assertEqual(MemoryBody(content="c", wing=" \t").wing, "unknown")
        self.assertEqual(MineBody(dir="/x", wing=" ").wing, "general")
        self.assertIsNone(SearchKeywordBody(query="q", wing="  ").wing)

    def test_inner_whitespace_is_still_slugged_and_the_clean_wing_is_unchanged(self):
        self.assertEqual(SilentSaveBody(entry="e", wing=" my wing ").wing, "my_wing")
        self.assertEqual(SilentSaveBody(entry="e", wing="Money").wing, "money")
        self.assertEqual(SilentSaveBody(entry="e", wing="wing_money").wing, "money")


class PaddedWingReadFilters(unittest.TestCase):
    """Oracle r1 on #465 (low 1): the GET query filters (/list, /search/fast, /search, /window) go through
    rooms.wing_filter_dep -> normalize_wing_filter, which slugged the raw value."""

    def test_the_dependency_strips_a_padded_wing(self):
        for raw in PADDED:
            with self.subTest(wing=raw):
                self.assertEqual(rooms.wing_filter_dep(raw), "money")
                self.assertEqual(rooms.normalize_wing_filter(raw), "money")

    def test_a_whitespace_only_wing_is_no_filter(self):
        for raw in ("  ", "\t\n", "\u00a0"):
            with self.subTest(wing=raw):
                self.assertIsNone(rooms.wing_filter_dep(raw))

    def test_the_slug_itself_has_no_edge_underscore_from_padding(self):
        self.assertEqual(rooms.normalize_wing_slug(" money "), "money")
        self.assertEqual(rooms.normalize_wing_slug(" my wing "), "my_wing")
        self.assertEqual(rooms.normalize_wing_slug("  "), "unknown")
        self.assertEqual(rooms.normalize_wing_slug(rooms.normalize_wing_slug(" Money ")), "money")


class PaddedWingUnderAHold(_LockDir):
    def _save(self, wing):
        body = SilentSaveBody(session_id="s-1", wing=wing, entry="AUTO-SAVE:s-1|checkpoint", agent_name="claude")
        write = mock.AsyncMock(return_value={"success": True, "entry_id": "d1"})
        with mock.patch.object(main, "_check_auth"), mock.patch.object(main, "_do_silent_save_write", write):
            out = asyncio.run(main.silent_save(body, x_api_key="k"))
        return out, write

    def test_a_padded_wing_is_the_held_wing(self):
        self.hold("morpheus-palace-money-pin-hold", "why\nwings: money\n")
        for raw in PADDED:
            with self.subTest(wing=raw):
                out, write = self._save(raw)
                write.assert_not_called()
                self.assertTrue(out["held"])

    def test_a_padded_wing_with_no_hold_is_written_to_the_clean_wing(self):
        out, write = self._save("money ")
        write.assert_called_once()
        self.assertEqual(write.call_args.args[0]["wing"], "money")
        self.assertFalse(out.get("held", False))


if __name__ == "__main__":
    unittest.main()
