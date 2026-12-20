import unittest
from test_value_signals import assess


class UnicodeValueTests(unittest.TestCase):
    def test_width_variants_not_new_information(self):
        result = assess("公交ＡＢＣ１２３。公交ABC123。", minimum=5)
        self.assertEqual(result["effective_chars"], 8)
        self.assertEqual(result["duplicate_chars"], 8)
        self.assertEqual(result["score"], 7.5)

    def test_casefold_variants(self):
        result = assess("Straße入口。STRASSE入口。", minimum=5)
        self.assertEqual(result["effective_chars"], 8)
        self.assertEqual(result["duplicate_chars"], 9)

    def test_compatibility_expansion_never_inflates_length(self):
        result = assess("ﬃ。", minimum=10)
        self.assertEqual(result["effective_chars"], 1)
        self.assertEqual(result["normalized_chars"], 1)
        self.assertAlmostEqual(result["score"], 1.5)

    def test_shortest_variant_order_independent(self):
        a = assess("ﬃ入口。ffi入口。", minimum=10)
        b = assess("ffi入口。ﬃ入口。", minimum=10)
        self.assertEqual(a, b)
        self.assertEqual(a["effective_chars"], 3)
        self.assertEqual(a["duplicate_chars"], 5)

    def test_distinct_numbers_remain_distinct(self):
        result = assess("公交１２路。公交13路。", minimum=5)
        self.assertEqual(result["effective_chars"], 10)
        self.assertEqual(result["score"], 15)


if __name__ == "__main__":
    unittest.main()
