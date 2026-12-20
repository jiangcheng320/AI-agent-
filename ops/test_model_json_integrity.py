"""Check shared model JSON decoding and its independent-review consumer."""
import unittest
from types import SimpleNamespace as NS

from ttauto.writer.model_client import ModelEmptyResponse, ModelInvalidResponse
from ttauto.writer.service import extract_json_object
from content_quality.independent_reviewer import SecondReviewer
from content_quality.models import CheckResult, QualityScore, ReviewDecision, ScoreItem
from content_quality.orchestrator import _resolve_second_review


class MockRawClient:
    spec = NS(model='review-model', provider='fixture')

    def __init__(self, raw):
        self.raw = raw

    def chat(self, system, prompt, *, json_mode):
        return NS(text=self.raw, usage={}, latency_ms=0)


class ModelJsonIntegrityTests(unittest.TestCase):
    def review(self, raw):
        ctx = NS(content_type='article', title='公交信息', body='站点设有座椅。',
                 draft=NS(subtitles=[]), topic={}, assets=[], media_required=False)
        sec = SecondReviewer(MockRawClient(raw), generator_model='writer-model',
                             generator_provider='fixture').review(ctx)
        decision = _resolve_second_review(ReviewDecision('PASS'), {
            'first_check': CheckResult.ok('first_check'), 'independent_reviewer': sec},
            QualityScore(items=[ScoreItem('fixture', 'fixture', 100, 95)]),
            high_risk=False, revision_round=0, pass_min=90)
        return sec, decision

    def test_legacy_valid_wrappers_and_values(self):
        for raw in ('{"a":1}', '```json\n{"a":1}\n```', '```\n{"a":1}\n```', '前缀 {"a":1} 后缀'):
            with self.subTest(raw=raw):
                self.assertEqual(extract_json_object(raw), {'a': 1})
        self.assertEqual(extract_json_object('{"number":1.25e2,"empty":null,"text":"NaN"}'),
                         {'number': 125.0, 'empty': None, 'text': 'NaN'})

    def test_empty_and_invalid(self):
        with self.assertRaises(ModelEmptyResponse):
            extract_json_object('   ')
        for raw in ('no json here', '[1,2,3]', '{"a":}', '{"a":1}{"b":2}'):
            with self.subTest(raw=raw), self.assertRaises(ModelInvalidResponse):
                extract_json_object(raw)

    def test_duplicate_top_level_keys(self):
        for raw in ('{"a":1,"a":2}', '```json\n{"a":1,"a":2}\n```', '前缀 {"a":1,"a":2} 后缀'):
            with self.subTest(raw=raw), self.assertRaises(ModelInvalidResponse):
                extract_json_object(raw)

    def test_nested_duplicate_and_escaped_key(self):
        for raw in ('{"a":{"b":1,"b":2}}', '{"a":1,"\\u0061":2}'):
            with self.subTest(raw=raw), self.assertRaises(ModelInvalidResponse):
                extract_json_object(raw)

    def test_nonfinite_values_including_overflow(self):
        for value in ('NaN', 'Infinity', '-Infinity', '1e9999', '-1e9999'):
            with self.subTest(value=value), self.assertRaises(ModelInvalidResponse):
                extract_json_object('前缀 {"a":[' + value + ']} 后缀')

    def test_nontext_invalid(self):
        for value in (None, 123, {}, b'{"a":1}'):
            with self.subTest(value=value), self.assertRaises(ModelInvalidResponse):
                extract_json_object(value)

    def test_conflicting_review_verdict_cannot_pass(self):
        for raw in ('{"independent_verdict":"REJECT","independent_verdict":"PASS"}',
                    '前缀 {"independent_verdict":"NEEDS_HUMAN","independent_verdict":"PASS"} 后缀',
                    '{"independent_verdict":"PASS","extra":1e9999}'):
            with self.subTest(raw=raw):
                sec, decision = self.review(raw)
                self.assertEqual(sec.status, 'ERROR')
                self.assertEqual(decision.decision, 'BLOCKED')

    def test_valid_review_remains_pass(self):
        sec, decision = self.review('```json\n{"independent_verdict":"PASS","issues":[],"title_body_consistent":true}\n```')
        self.assertEqual(sec.status, 'PASS')
        self.assertTrue(decision.releases)


if __name__ == '__main__':
    unittest.main()
