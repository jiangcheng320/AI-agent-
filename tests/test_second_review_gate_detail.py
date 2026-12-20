"""Actual ReleaseGate.check must not trust contradictory second-review summaries."""
import copy
import unittest
from types import SimpleNamespace

from content_quality.release_gate import ReleaseGate


class SecondReviewGateDetailTests(unittest.TestCase):
    def record(self):
        review = dict(available=True, simulated=False, verdict='PASS', model='reviewer',
                      provider='fixture', issue_count=0, issues=[], unsupported_claims=[],
                      title_body_consistent=True, error='')
        return dict(version=1, completed=True, final_decision='PASS', blocking_reasons=[],
                    fact_check_results=[], reviewer_results=dict(review, required=True),
                    checks=[dict(checker='independent_reviewer', status='PASS', error='', findings=[],
                                 data=dict(available=True, simulated=False, model='reviewer',
                                           provider='fixture', second_review=copy.deepcopy(review)))])

    def gate(self, record, **changes):
        recorder = SimpleNamespace(latest_matching=lambda *args: record)
        return ReleaseGate(recorder).check(**dict(dict(content_id='task', content_sha256='hash',
                                 second_review_required=True, second_review_done=True), **changes))

    def reject(self, record, **changes):
        result = self.gate(record, **changes)
        self.assertFalse(result.ok)
        self.assertIn('second_review_done', result.failed_check_names())

    def test_consistent_detail_passes_diagnostic_not_authorization(self):
        result = self.gate(self.record())
        self.assertTrue(result.ok)
        self.assertFalse(result.trusted)
        with self.assertRaises(PermissionError):
            self.gate(self.record(), trusted=True)

    def test_missing_and_duplicate_checks_rejected(self):
        for kind in ('missing', 'duplicate'):
            with self.subTest(kind=kind):
                record = self.record()
                record['checks'] = [] if kind == 'missing' else record['checks'] * 2
                self.reject(record)

    def test_nonpassing_or_conflicting_finding_rejected(self):
        for key, value in [('status', 'ERROR'), ('status', 'NEEDS_REVIEW'),
                           ('findings', [{'code': 'conflict'}]), ('error', 'failure')]:
            with self.subTest(key=key, value=value):
                record = self.record()
                record['checks'][0][key] = value
                self.reject(record)

    def test_simulated_and_identity_conflicts_rejected(self):
        for target, key, value in [('data', 'simulated', True), ('data', 'available', 1),
                                   ('detail', 'simulated', True), ('detail', 'model', 'other'),
                                   ('detail', 'provider', ''), ('detail', 'verdict', 'REJECT')]:
            with self.subTest(target=target, key=key):
                record = self.record()
                data = record['checks'][0]['data']
                (data if target == 'data' else data['second_review'])[key] = value
                self.reject(record)

    def test_unknown_title_and_unsupported_claims_rejected(self):
        for key, value in [('title_body_consistent', None), ('unsupported_claims', ['unknown']),
                           ('issue_count', False), ('issues', [{}])]:
            with self.subTest(key=key):
                record = self.record()
                record['reviewer_results'][key] = value
                record['checks'][0]['data']['second_review'][key] = value
                self.reject(record)

    def test_actual_attempt_cannot_be_hidden_by_required_flag(self):
        record = self.record()
        record['reviewer_results']['required'] = False
        record['checks'][0]['data']['simulated'] = True
        self.reject(record, second_review_required=False, second_review_done=False)

    def test_optional_review_without_attempt_remains_compatible(self):
        record = self.record()
        record['reviewer_results'] = {'required': False}
        record['checks'] = []
        self.assertTrue(self.gate(record, second_review_required=False, second_review_done=False).ok)

    def test_completed_must_be_boolean_true(self):
        for value in ('false', 1):
            record = self.record()
            record['completed'] = value
            result = self.gate(record)
            self.assertFalse(result.ok)
            self.assertIn('review_completed', result.failed_check_names())

    def test_record_change_during_gate_is_rejected(self):
        record = self.record()
        expected = copy.deepcopy(record)
        record['version'] = 2
        result = self.gate(record, _expected_record=expected)
        self.assertFalse(result.ok)
        self.assertIn('review_record_consistent', result.failed_check_names())


if __name__ == '__main__':
    unittest.main()
