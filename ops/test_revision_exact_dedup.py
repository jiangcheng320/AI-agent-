"""Deletion requires matching internal text; punctuation can change meaning."""
import unittest
from content_quality.revision_engine import _dedupe_sentences, _dedupe_paragraphs


class RevisionExactDedupTests(unittest.TestCase):
    def test_internal_comma_changes_sentence(self):
        body = '公告的原文表述明确写道不，予以批准。公告的原文表述明确写道不予以批准。'
        self.assertEqual(_dedupe_sentences(body), (body, 0))

    def test_internal_spaces_preserved(self):
        body = '本次会议公布的英文项目名称为AB C。 本次会议公布的英文项目名称为A BC。'
        self.assertEqual(_dedupe_sentences(body), (body, 0))

    def test_question_not_assertion(self):
        body = '本次调查结果是否能够支持相关结论？本次调查结果是否能够支持相关结论。'
        self.assertEqual(_dedupe_sentences(body), (body, 0))

    def test_internal_paragraph_boundaries_preserved(self):
        first = '会议公布本次项目的具体安排。请各单位及时确认详细事项。'
        second = '会议公布本次项目的具体安排，请各单位及时确认详细事项。'
        body = first + '\n\n' + second
        self.assertEqual(_dedupe_paragraphs(body), (body, 0))

    def test_historical_sentence_variant(self):
        text = '王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高'
        self.assertEqual(_dedupe_sentences(text + '。' + text + '！'), (text + '。', 1))

    def test_historical_exact_paragraph(self):
        para = '这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。'
        body = '第一段足够长的内容在这里出现。\n\n' + para + '\n\n' + para
        self.assertEqual(_dedupe_paragraphs(body), (body.rsplit('\n\n', 1)[0], 1))

    def test_short_repetition_unchanged(self):
        body = '甲，乙，丙，丁，戊，己，庚，辛。甲，乙，丙，丁，戊，己，庚，辛。'
        self.assertEqual(_dedupe_sentences(body), (body, 0))

    def test_no_broader_automatic_deletion(self):
        body = '本次活动安排已经正式通知有关部门。\n  本次活动安排已经正式通知有关部门。'
        self.assertEqual(_dedupe_sentences(body), (body.split('\n', 1)[0], 1))


if __name__ == '__main__':
    unittest.main()
