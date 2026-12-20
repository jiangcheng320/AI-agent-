"""Check real draft conversion without silently losing model-provided list content."""
import json
import unittest

from ttauto.writer import ARTICLE, MICRO_POST, VIDEO, ContentDraft
from ttauto.writer.model_client import ModelInvalidResponse
from ttauto.writer.service import draft_from_payload, extract_json_object


class DraftListIntegrityTests(unittest.TestCase):
    def convert(self, kind, payload, output_format='article'):
        raw = json.dumps(payload, ensure_ascii=False)
        return draft_from_payload(kind, extract_json_object(raw),
                                  topic={'source_url': 'https://example.invalid/source'},
                                  model_label='fixture-model', output_format=output_format)

    def test_article_keeps_all_fact_and_heading_records(self):
        facts = [{'claim': '事实甲', 'evidence': '依据甲'}, {'claim': '事实乙', 'evidence': '依据乙'}]
        headings = [{'heading': '小标题', 'points': ['要点甲', '要点乙']}]
        draft = self.convert(ARTICLE, {'title': '公交信息', 'body': '正文。', 'facts': facts,
                                       'subheadings': headings, 'tags': ['交通', '生活']})
        self.assertIsInstance(draft, ContentDraft)
        self.assertEqual(draft.to_dict()['facts'], facts)
        self.assertEqual(draft.to_dict()['subheadings'], headings)
        for word in ('事实甲', '依据乙', '小标题', '要点乙'):
            self.assertIn(word, draft.text_for_review())

    def test_video_keeps_narration_and_subtitles(self):
        shots = [{'index': 1, 'shot': '入口画面', 'narration': '口播内容甲'},
                 {'index': 2, 'shot': '步道画面', 'narration': '口播内容乙'}]
        draft = self.convert(VIDEO, {'title': '公交信息', 'script': '正文。', 'caption': '配文',
                                     'shots': shots, 'subtitles': ['字幕甲', '字幕乙'],
                                     'material_requirements': ['入口图', '步道图']})
        self.assertEqual(draft.shots, shots)
        self.assertEqual(draft.material_requirements, ['入口图', '步道图'])
        for word in ('口播内容甲', '口播内容乙', '字幕甲', '字幕乙'):
            self.assertIn(word, draft.text_for_review())

    def test_micro_and_weitoutiao_compatibility(self):
        micro = self.convert(MICRO_POST, {'opening': '首句', 'body': '正文。', 'tags': ' 交通 '})
        self.assertEqual(micro.tags, ['交通'])
        self.assertEqual(micro.opening, '首句')
        facts = [{'claim': '公交站', 'evidence': '原文'}]
        short = self.convert(ARTICLE, {'body': '公交站开放。乘客可乘车。', 'facts': facts}, 'weitoutiao')
        self.assertEqual(short.title, '公交站开放。')
        self.assertEqual(short.facts, facts)
        self.assertEqual(short.extra['output_format'], 'weitoutiao')

    def test_optional_null_and_empty_lists_keep_legacy_defaults(self):
        draft = self.convert(ARTICLE, {'title': '公交信息', 'body': '正文。', 'facts': None,
                                       'subheadings': [], 'tags': None})
        self.assertEqual((draft.facts, draft.subheadings, draft.tags), ([], [], []))
        video = self.convert(VIDEO, {'title': '公交信息', 'script': '正文。'})
        self.assertEqual((video.shots, video.subtitles, video.material_requirements), ([], [], []))

    def test_malformed_article_object_lists_rejected(self):
        for field in ('facts', 'subheadings'):
            for value in ({'claim': '甲'}, '甲', 1, [{'claim': '甲'}, '乙'], [None]):
                with self.subTest(field=field, value=value), self.assertRaises(ModelInvalidResponse):
                    self.convert(ARTICLE, {'title': '公交信息', 'body': '正文。', field: value})

    def test_malformed_weitoutiao_facts_rejected(self):
        with self.assertRaises(ModelInvalidResponse):
            self.convert(ARTICLE, {'body': '公交站开放。', 'facts': [{'claim': '甲'}, '乙']}, 'weitoutiao')

    def test_malformed_video_shots_rejected(self):
        for value in ({'narration': '口播'}, ['口播'], [{'narration': '甲'}, '乙']):
            with self.subTest(value=value), self.assertRaises(ModelInvalidResponse):
                self.convert(VIDEO, {'title': '公交信息', 'script': '正文。', 'shots': value})

    def test_malformed_text_lists_rejected(self):
        for field in ('tags', 'subtitles', 'material_requirements'):
            for value in (True, {'text': '甲'}, ['甲', 2], ['甲', None], [{'text': '甲'}]):
                with self.subTest(field=field, value=value), self.assertRaises(ModelInvalidResponse):
                    self.convert(VIDEO, {'title': '公交信息', 'script': '正文。', field: value})


if __name__ == '__main__':
    unittest.main()
