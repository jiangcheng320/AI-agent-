"""Run real independent-review classification and merge decisions with offline model fixtures."""
import json
import unittest
from types import SimpleNamespace as NS

from content_quality.independent_reviewer import SecondReviewer
from content_quality.models import CheckResult, Finding, QualityScore, ReviewDecision, ScoreItem
from content_quality.orchestrator import _resolve_second_review


class MockClient:
    spec = NS(model='review-model', provider='fixture')

    def __init__(self, data):
        self.data = data

    def chat(self, system, prompt, *, json_mode):
        return NS(text=json.dumps(self.data), usage={}, latency_ms=0)


class SecondReviewIntegrityTests(unittest.TestCase):
    def review(self, data):
        ctx = NS(content_type='article', title='公交信息', body='站点设有座椅。',
                 draft=NS(subtitles=[]), topic={}, assets=[], media_required=False)
        return SecondReviewer(MockClient(data), generator_model='writer-model',
                              generator_provider='fixture').review(ctx)

    def merge(self, sec, first='PASS'):
        return _resolve_second_review(ReviewDecision(first), {
            'first_check': CheckResult.ok('first_check'), 'independent_reviewer': sec},
            QualityScore(items=[ScoreItem('fixture', 'fixture', 100, 95)]),
            high_risk=False, revision_round=0, pass_min=90)

    def test_explicit_clean_pass_preserved(self):
        for data in ({'independent_verdict': 'PASS', 'issues': [], 'unsupported_claims': [],
                      'title_body_consistent': True}, {'independent_verdict': 'pass'}):
            with self.subTest(data=data):
                sec = self.review(data)
                self.assertEqual(sec.status, 'PASS')
                self.assertTrue(self.merge(sec).releases)

    def test_unknown_and_missing_verdict_blocked(self):
        for data in ({}, {'independent_verdict': ''}, {'independent_verdict': 'OK'},
                     {'independent_verdict': True}, {'independent_verdict': None}):
            with self.subTest(data=data):
                sec = self.review(data)
                self.assertEqual(sec.status, 'ERROR')
                self.assertEqual(self.merge(sec).decision, 'BLOCKED')

    def test_invalid_optional_fields_blocked(self):
        for patch in ({'issues': ['missing finding']}, {'issues': {}},
                      {'unsupported_claims': 'claim'}, {'unsupported_claims': [1]},
                      {'title_body_consistent': 'false'}, {'title_body_consistent': None}):
            with self.subTest(patch=patch):
                sec = self.review(dict({'independent_verdict': 'PASS'}, **patch))
                self.assertEqual(sec.status, 'ERROR')
                self.assertEqual(self.merge(sec).decision, 'BLOCKED')

    def test_revision_and_pending_without_findings_do_not_release(self):
        for verdict in ('REVISE', 'NEEDS_HUMAN'):
            with self.subTest(verdict=verdict):
                sec = self.review({'independent_verdict': verdict})
                self.assertEqual(sec.status, 'NEEDS_REVIEW')
                self.assertEqual(self.merge(sec).decision, 'FAIL_CLOSED')
                self.assertIn('SECOND_REVIEW_CONFLICT', [f.code for f in sec.findings])

    def test_unsupported_claims_or_title_mismatch_not_pass(self):
        for patch in ({'unsupported_claims': ['未获支持的断言']}, {'title_body_consistent': False}):
            with self.subTest(patch=patch):
                sec = self.review(dict({'independent_verdict': 'PASS'}, **patch))
                self.assertEqual(sec.status, 'NEEDS_REVIEW')
                self.assertEqual(self.merge(sec).decision, 'FAIL_CLOSED')

    def test_explicit_reject_remains_reject(self):
        sec = self.review({'independent_verdict': 'REJECT'})
        self.assertEqual(sec.status, 'FAIL')
        self.assertEqual(self.merge(sec).decision, 'REJECT')

    def test_no_nonpass_status_can_release(self):
        for status, expected in (('FAIL', 'FAIL_CLOSED'), ('NOT_APPLICABLE', 'FAIL_CLOSED'),
                                 ('ERROR', 'BLOCKED'), ('NEEDS_REVIEW', 'FAIL_CLOSED')):
            with self.subTest(status=status):
                sec = CheckResult('independent_reviewer', status=status)
                self.assertEqual(self.merge(sec).decision, expected)

    def test_pass_with_conflicting_findings_cannot_release(self):
        for severity, expected in (('blocking', 'REJECT'), ('major', 'FAIL_CLOSED')):
            with self.subTest(severity=severity):
                sec = CheckResult('independent_reviewer', status='PASS',
                                  findings=[Finding('TEST', 'fixture', severity=severity)])
                self.assertEqual(self.merge(sec).decision, expected)

    def test_first_rejection_not_upgraded(self):
        for status in ('PASS', 'FAIL', 'ERROR'):
            with self.subTest(status=status):
                sec = CheckResult('independent_reviewer', status=status)
                self.assertEqual(self.merge(sec, 'REJECT').decision, 'REJECT')


if __name__ == '__main__':
    unittest.main()
