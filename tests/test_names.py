import unicodedata
import unittest

import helpers  # noqa: F401  (sets sys.path)
from ossync.names import compare, loose_key, same_name


class TestNames(unittest.TestCase):
    def test_exact_ignores_unicode_form_only(self):
        nfd = unicodedata.normalize("NFD", "Sáez 2022")
        self.assertTrue(same_name(nfd, "Sáez 2022"))
        self.assertFalse(same_name("Limit Theorems and noise", "Limit Theorems and Noise"))
        self.assertFalse(same_name("Stats ", "Stats"))

    def test_case_only(self):
        score, reason = compare("Limit Theorems and noise", "Limit Theorems and Noise")
        self.assertIn("capitalisation", reason)
        self.assertGreater(score, 0.9)

    def test_separators(self):
        score, reason = compare("Cell_Growth_Organoid", "Cell Growth - Organoid")
        self.assertIn("separators", reason)

    def test_word_order(self):
        _, reason = compare("Chemistry Basics", "Basics Chemistry")
        self.assertIn("order", reason)

    def test_typo(self):
        res = compare("Climate Study - Noise or Drift - Smaple Data",
                      "Climate Study - Noise or Drift - Sample Data")
        self.assertIsNotNone(res)
        self.assertIn("similar", res[1])

    def test_contains(self):
        _, reason = compare("Tours", "Tours & Adventure")
        self.assertIn("contains", reason)
        self.assertIsNotNone(compare("Photos 2", "Photos"))  # cloud-sync conflict copy

    def test_trailing_space(self):
        _, reason = compare("Spanish ", "Spanish")
        self.assertIn("spaces", reason)

    def test_unrelated(self):
        self.assertIsNone(compare("Board Games", "Photos"))
        self.assertIsNone(compare("Stats", "Teach"))

    def test_symbols_and_emoji(self):
        self.assertEqual(loose_key("Sam’s  Adventures 🚀"), loose_key("Sam's Adventures"))
        self.assertEqual(loose_key("ABC (XY & Z)"), "abc xy and z")


if __name__ == "__main__":
    unittest.main()


class TestNamingConvention(unittest.TestCase):
    def test_general_dash_specific_is_not_a_copy(self):
        self.assertIsNone(compare("Side Projects - Sync App", "Side Projects"))
        self.assertIsNone(compare("Stats", "Stats - Experiments"))
        self.assertIsNotNone(compare("Photos 2", "Photos"))
