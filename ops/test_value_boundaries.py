import unittest
from test_value_signals import assess


class BoundaryValueTests(unittest.TestCase):
    def test_unicode_line_boundaries(self):
        sentence = '公共步道提供休息座椅'
        for separator in ('\r', '\r\n', '\x85', '\u2028', '\u2029'):
            with self.subTest(separator=repr(separator)):
                result = assess(separator.join([sentence] * 3), minimum=5)
                self.assertEqual(result['effective_chars'], len(sentence))
                self.assertEqual(result['duplicate_chars'], 2 * len(sentence))
                self.assertEqual(result['score'], 5)

    def test_halfwidth_ideographic_stop(self):
        self.assertEqual(assess('公交入口｡公交入口｡', minimum=4)['score'], 7.5)

    def test_fullwidth_period_at_sentence_boundary(self):
        self.assertEqual(assess('公交入口． 公交入口．', minimum=4)['score'], 7.5)

    def test_decimal_not_a_sentence_boundary(self):
        result = assess('价格3．5元。价格4．5元。', minimum=5)
        self.assertEqual(result['duplicate_chars'], 0)
        self.assertEqual(result['score'], 15)

    def test_distinct_lines_keep_credit(self):
        result = assess('入口连接公交站\u2028步道提供休息座椅', minimum=5)
        self.assertEqual(result['duplicate_chars'], 0)
        self.assertEqual(result['score'], 15)


if __name__ == '__main__':
    unittest.main()
