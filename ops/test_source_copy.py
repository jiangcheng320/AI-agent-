import importlib.util
from pathlib import Path
import re
import unittest

spec = importlib.util.spec_from_file_location("source_copy", Path(__file__).resolve().parents[1] / "content_quality" / "source_copy.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def norm(text):
    return re.sub(r"[\s，。]", "", text)


def compare(body, topic):
    return module.news_body_matches(body, topic, normalize=norm)


class SourceCopyTests(unittest.TestCase):
    def test_primary_body(self):
        matches = compare("新闻正文原始材料", {"news": {"content": "新闻正文原始材料"}})
        self.assertEqual(matches[0][0], "news")
        self.assertEqual(matches[0][2], 1.0)

    def test_supplementary_body(self):
        matches = compare("文章正文", {"news": {"content": "其他内容"}, "merged_sources": ["legacy", {"content": "文章正文"}]})
        self.assertEqual(matches[1][0], "merged_sources[1]")
        self.assertEqual(matches[1][2], 1.0)

    def test_legacy_corroborating_field(self):
        self.assertEqual(compare("文字", {"corroborating_sources": [{"content": "文字"}]})[0][2], 1.0)

    def test_long_excerpt_not_diluted(self):
        body = "独立材料的具体叙述" * 12
        source = "前言" * 400 + body + "后记" * 400
        match = compare(body, {"news": {"content": source}})[0]
        self.assertLess(match[2], 0.6)
        self.assertTrue(match[3])

    def test_short_excerpt_not_exact_excerpt_flag(self):
        match = compare("短引用", {"news": {"content": "前面的话短引用后面的话"}})[0]
        self.assertFalse(match[3])

    def test_dedup_normalized_bodies(self):
        topic = {"news": {"content": "正文。"}, "merged_sources": [{"content": "正 文"}], "corroborating_sources": [{"content": "正文"}]}
        self.assertEqual(len(compare("正文", topic)), 1)

    def test_missing_or_bad_content(self):
        self.assertEqual(compare("正文", {"news": {"content": 123}, "merged_sources": [{}, None, {"content": " 。 "}]}), [])
        self.assertEqual(compare("", {"news": {"content": "正文"}}), [])

    def test_unadmitted_body_not_exempt(self):
        match = compare("原文", {"news": {"content": "原文", "content_status": "FAILED"}})[0]
        self.assertEqual(match[2], 1.0)

    def test_unrelated(self):
        match = compare("甲乙丙丁", {"news": {"content": "天地玄黄"}})[0]
        self.assertEqual(match[2], 0.0)
        self.assertFalse(match[3])


if __name__ == "__main__":
    unittest.main()
