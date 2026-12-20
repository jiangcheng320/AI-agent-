"""Review boundary using the real budget transport and a local model fixture."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_budgeted_model_client as fixture_module
from content_quality.independent_reviewer import SecondReviewer
from content_quality.release_gate import _second_review_passed
from ttauto.spend_budget import snapshot


class ReviewBudgetBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.BudgetedModelClientTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.ctx = SimpleNamespace(content_type='article', title='fixture', body='fixture',
                                   draft=SimpleNamespace(subtitles=[]), topic={}, assets=[],
                                   media_required=False, mode='dry_run')
        # The HTTP fixture returns a successful chat; replace only the review JSON parser
        # result to supply a known explicit affirmative verdict.
        p = patch('ttauto.writer.service.extract_json_object', return_value={
            'independent_verdict': 'PASS', 'issues': [], 'unsupported_claims': [],
            'title_body_consistent': True})
        p.start()
        self.addCleanup(p.stop)

    def reviewer(self, **changes):
        return SecondReviewer(self.fixture.client(**changes), generator_model='writer-model',
                              generator_provider='fixture')

    def test_offline_transport_is_simulated_and_cannot_count_as_real_review(self):
        budget = Mock(calls=[])
        result = self.reviewer().review(self.ctx, budget=budget)
        self.assertEqual(result.status, 'PASS')
        self.assertIs(result.data['simulated'], True)
        self.assertIs(result.data['second_review']['simulated'], True)
        self.assertIs(budget.reserve.call_args.kwargs['simulated'], True)
        self.assertEqual(len(self.fixture.server.received), 1)
        self.assertFalse(_second_review_passed({'reviewer_results': result.data['second_review']}))

    def test_simulation_disallowed_before_budget_or_http(self):
        budget = Mock(calls=[])
        result = self.reviewer().review(self.ctx, budget=budget, simulated_ok=False)
        self.assertEqual(result.status, 'ERROR')
        self.assertIn('SECOND_REVIEW_SIMULATED', result.error)
        budget.reserve.assert_not_called()
        self.assertEqual(self.fixture.server.received, [])
        self.assertEqual(snapshot(*self.fixture.args)['reserved_fen'], 0)

    def test_non_dry_run_disallows_simulated_review(self):
        self.ctx.mode = 'live'
        result = self.reviewer().review(self.ctx)
        self.assertEqual(result.status, 'ERROR')
        self.assertEqual(self.fixture.server.received, [])

    def test_budget_refusal_is_explicit_and_does_not_suggest_retry(self):
        result = self.reviewer(authorized=False).review(self.ctx)
        self.assertEqual(result.status, 'ERROR')
        self.assertIn('SECOND_REVIEW_BUDGET_BLOCKED', result.error)
        self.assertFalse(result.data['available'])
        self.assertTrue(result.data['simulated'])
        self.assertNotIn('重试', result.findings[0].suggestion)
        self.assertEqual(self.fixture.server.received, [])

    def test_disconnect_then_repeat_refuses_without_second_request(self):
        self.fixture.server.mode = 'disconnect'
        first = self.reviewer().review(self.ctx)
        second = self.reviewer().review(self.ctx)
        self.assertIn('SECOND_REVIEW_FAILED', first.findings[0].code)
        self.assertIn('SECOND_REVIEW_BUDGET_BLOCKED', second.error)
        self.assertEqual(len(self.fixture.server.received), 1)
        self.assertEqual(snapshot(*self.fixture.args)['unknown_count'], 1)

    def test_gate_requires_explicit_non_simulated_pass(self):
        genuine = {'available': True, 'simulated': False, 'verdict': 'PASS'}
        self.assertTrue(_second_review_passed({'reviewer_results': genuine}))
        for patch_values in ({'simulated': True}, {'simulated': None}, {'simulated': 0},
                             {'available': False}, {'available': 'true'}, {'verdict': 'REJECT'},
                             {'verdict': 'NEEDS_HUMAN'}, {'verdict': None}):
            with self.subTest(patch_values=patch_values):
                self.assertFalse(_second_review_passed({'reviewer_results': dict(genuine, **patch_values)}))
        self.assertFalse(_second_review_passed({'reviewer_results': {'available': True}}))
        self.assertFalse(_second_review_passed({'reviewer_results': []}))
        self.assertFalse(_second_review_passed(None))


if __name__ == '__main__':
    unittest.main()
