"""normalize_wing_slug is idempotent (Flow 31a3cd82, from pd#464 Oracle r1 M1).

It stripped one leading ``wing_`` BEFORE turning every other character into "_", so "Wing Wing Money" became
``wing_wing_money`` and a second pass made it ``wing_money``: a hold on ``money`` and a write into it disagreed
depending on how many times the name had been through the function. Every caller (the write bodies, the read
filters, the hold gates in main.py) goes through this one function, so fixing it keeps them consistent.
"""

import unittest

import rooms

TRICKY = [
    "Wing Wing Money",
    "wing_wing_money",
    "WING_Wing_WING_money",
    "wing wing wing money",
    "wing-wing-money",
    "  Wing Money  ",
    "wing__money",
    "wing_",
    "wing_wing_",
    "Wing Wing",
    "wing",
    "wing_unknown",
    "money",
    "Money Pit",
    "wing_money pit",
    "wing.money",
    "wing/wing/money",
    "wing_wing_wing_wing_wing_money",
    "WING MONEY",
    "wingmoney",
    "wing_wingmoney",
    "_wing_money",
    "wing_ money",
    "",
    "   ",
    "unknown",
]


class WingSlugIdempotent(unittest.TestCase):
    def test_normalizing_twice_changes_nothing(self):
        for name in TRICKY:
            with self.subTest(name=name):
                once = rooms.normalize_wing_slug(name)
                self.assertEqual(rooms.normalize_wing_slug(once), once)

    def test_the_filter_is_idempotent_too(self):
        for name in TRICKY:
            with self.subTest(name=name):
                once = rooms.normalize_wing_filter(name)
                self.assertEqual(rooms.normalize_wing_filter(once), once)

    def test_wing_wing_money_is_money(self):
        self.assertEqual(rooms.normalize_wing_slug("Wing Wing Money"), "money")

    def test_any_number_of_leading_prefixes_collapse_the_same_way(self):
        for n in range(1, 6):
            with self.subTest(prefixes=n):
                self.assertEqual(rooms.normalize_wing_slug("wing_" * n + "money"), "money")
                self.assertEqual(rooms.normalize_wing_slug(" ".join(["Wing"] * n) + " Money"), "money")

    def test_a_prefix_only_name_is_unknown(self):
        for name in ("wing_", "wing_wing_", "WING_WING_"):
            with self.subTest(name=name):
                self.assertEqual(rooms.normalize_wing_slug(name), "unknown")

    def test_a_bare_wing_word_is_a_name_not_a_prefix(self):
        # "Wing Wing" is wing_wing: one prefix, then the name "wing" (no trailing underscore to strip)
        self.assertEqual(rooms.normalize_wing_slug("Wing Wing"), "wing")
        self.assertEqual(rooms.normalize_wing_slug("wing"), "wing")

    def test_names_without_a_leading_prefix_are_untouched(self):
        self.assertEqual(rooms.normalize_wing_slug("Money Pit"), "money_pit")
        self.assertEqual(rooms.normalize_wing_slug("wingmoney"), "wingmoney")
        self.assertEqual(rooms.normalize_wing_slug("palace_daemon"), "palace_daemon")


if __name__ == "__main__":
    unittest.main()
