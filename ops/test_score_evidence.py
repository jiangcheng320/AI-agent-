"""Exercise the real scorer with explicit checker-result fixtures, without model calls."""
from types import SimpleNamespace as NS
import unittest

from content_quality.quality_scorer import score, veto


def result(status='PASS', data=None, findings=()):
    return NS(status=status, data={} if data is None else data, findings=list(findings))


def assess(fact=None, originality=None, source=None):
    cfg = NS(limits_for=lambda kind: NS(body_min=10), similarity_fail=.85)
    ctx = NS(config=cfg, content_type='micro_post', body='公交入口设有座椅。步道连接公园。',
             topic={'rank': 1}, media_required=False, assets=[], draft=NS(opening='公交入口'))
    results = {key: value for key, value in [('fact_checker', fact),
               ('originality_checker', originality), ('source_verifier', source)] if value is not None}
    return score(ctx, results)


class ScoreEvidenceTests(unittest.TestCase):
    def test_missing_results_not_credit(self):
        r = assess()
        self.assertEqual(r.get('fact').score, 0)
        self.assertEqual(r.get('originality').score, 0)

    def test_explicit_no_claims_preserves_credit(self):
        r = assess(result('NOT_APPLICABLE', {'reason': 'no claims'}), result(data={'worst_history_ratio': 0.0}))
        self.assertEqual(r.get('fact').score, 20)
        self.assertEqual(r.get('originality').score, 15)

    def test_invalid_fact_counts(self):
        for data in ({}, {'claim_count': 0, 'verified': 0}, {'claim_count': True, 'verified': 1},
                     {'claim_count': 2, 'verified': 3}, {'claim_count': -2, 'verified': -2},
                     {'claim_count': '2', 'verified': 2}, {'claim_count': 2, 'verified': 1.5}):
            with self.subTest(data=data):
                self.assertEqual(assess(result(data=data)).get('fact').score, 0)
        self.assertEqual(assess(result('NOT_APPLICABLE', {'claim_count': 1, 'verified': 1})).get('fact').score, 0)

    def test_invalid_originality_ratio(self):
        for value in (None, True, '0', -0.01, 1.01, float('nan'), float('inf')):
            with self.subTest(value=value):
                self.assertEqual(assess(originality=result(data={'worst_history_ratio': value})).get('originality').score, 0)

    def test_error_does_not_credit_stale_payload(self):
        r = assess(result('ERROR', {'claim_count': 2, 'verified': 2}),
                   result('ERROR', {'worst_history_ratio': 0.0}))
        self.assertEqual(r.get('fact').score, 0)
        self.assertEqual(r.get('originality').score, 0)

    def test_pending_review_discount(self):
        r = assess(result('NEEDS_REVIEW', {'claim_count': 2, 'verified': 2}),
                   result('NEEDS_REVIEW', {'worst_history_ratio': 0.0}))
        self.assertEqual(r.get('fact').score, 12.5)
        self.assertEqual(r.get('originality').score, 7.5)

    def test_valid_partial_evidence_and_penalties(self):
        r = assess(result(data={'claim_count': 4, 'verified': 3}, findings=[NS(severity='minor', code='F')]),
                   result(data={'worst_history_ratio': .425}))
        self.assertAlmostEqual(r.get('fact').score, 17.75)
        self.assertAlmostEqual(r.get('originality').score, 7.5)
        self.assertEqual(r.max_total, 100)

    def test_source_blocking_and_explicit_veto_unchanged(self):
        r = assess(result(data={'claim_count': 1, 'verified': 1}), result(data={'worst_history_ratio': 0.0}),
                   result('FAIL', findings=[NS(severity='blocking', code='SOURCE')]))
        self.assertEqual(r.get('fact').score, 0)
        self.assertEqual(veto(r, ['SOURCE']).total, 0)


if __name__ == '__main__':
    unittest.main()
