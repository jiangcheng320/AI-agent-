import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("value_signals", Path(__file__).resolve().parents[1] / "content_quality" / "value_signals.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def assess(body, minimum=60, reported=0, heat=True):
    return module.value_score(body, minimum, 15, filler_phrases=("众所周知", "可以说"),
                              existing_filler_count=reported, has_heat=heat)


class ValueTests(unittest.TestCase):
    def test_formatting_not_information(self):
        self.assertEqual(assess(" 。！？\n" * 100)["score"], 0)

    def test_empty_even_without_minimum(self):
        self.assertEqual(assess("", minimum=0)["score"], 0)

    def test_repeated_sentence_not_full_length(self):
        sentence = "河岸步道开放后居民能够沿河散步"
        result = assess((sentence + "。") * 10)
        self.assertEqual(result["effective_chars"], len(sentence))
        self.assertEqual(result["duplicate_chars"], 9 * len(sentence))
        self.assertLess(result["score"], 2)

    def test_punctuation_case_whitespace_variants(self):
        result = assess("ABC，新闻。abc 新闻！")
        self.assertEqual(result["duplicate_chars"], 5)
        self.assertEqual(result["diversity"], 0.5)

    def test_repetition_after_minimum_still_penalized(self):
        body = "河岸步道方便居民散步。公共交通可抵达入口。"
        original = assess(body, minimum=10)
        repeated = assess(body + body, minimum=10)
        self.assertEqual(original["score"], 15)
        self.assertEqual(repeated["score"], 7.5)

    def test_repeated_filler_count(self):
        result = assess("众所周知，众所周知，可以说。河岸步道方便居民散步。", minimum=5)
        self.assertEqual(result["filler_occurrences"], 3)
        self.assertEqual(result["score"], 11)

    def test_reported_filler_not_ignored(self):
        result = assess("河岸步道方便居民散步。", minimum=5, reported=2)
        self.assertEqual(result["score"], 12)

    def test_missing_heat_penalty_preserved(self):
        body = "河岸步道方便居民散步。"
        self.assertEqual(assess(body, minimum=5, heat=False)["score"], 14)

    def test_normal_text_can_reach_maximum(self):
        self.assertEqual(assess("公共步道提供休息座椅。入口连接公交站。", minimum=10)["score"], 15)

    def test_never_above_legacy(self):
        for body in ("", "你好！" * 20, "。" * 80, "众所周知" * 20, "公共步道提供休息座椅。"):
            for minimum in (0, 10, 60):
                for reported in (0, 1, 3):
                    for heat in (True, False):
                        legacy = 15 * (min(1, len(body) / max(1, minimum)) if minimum else 1)
                        legacy -= min(4, reported * 1.5) + (0 if heat else 1)
                        self.assertLessEqual(assess(body, minimum, reported, heat)["score"], max(0, legacy))


if __name__ == "__main__":
    unittest.main()
