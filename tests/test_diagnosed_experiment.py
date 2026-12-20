import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import test_diagnosed_allocation as fixture
from ttauto import operations_experiment as experiment


class DiagnosedExperimentTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.DiagnosedAllocationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.populate()
        self.registry = self.f.root / 'proposals.sqlite'
        experiment.initialize(self.registry)

    def register(self):
        return experiment.register(self.registry, self.f.db, self.f.objects, 'a',
                                   '2026-12-15', '2026-12-17', '+08:00', self.f.plan)

    def review(self, proposal):
        return experiment.review(self.registry, self.f.db, self.f.objects, proposal['proposal_id'])

    def follow(self):
        for day in (18, 19, 20):
            self.f.save(day)

    def test_registry_idempotence_and_missing_observation(self):
        p = self.register()
        self.assertEqual(p, self.register())
        self.assertEqual((p['observation_start'], p['observation_end']), ('2026-12-18', '2026-12-20'))
        self.f.save(18)
        r = self.review(p)
        self.assertEqual(r['signal'], 'INSUFFICIENT_OBSERVATION')
        self.assertIsNone(r['observed_account_components'])
        self.assertFalse(r['implementation_verified'])

    def test_complete_observation_and_negative_stop(self):
        p = self.register()
        self.follow()
        before = self.registry.read_bytes(), self.f.db.read_bytes()
        r = self.review(p)
        self.assertEqual(r['baseline_declared_account_net_fen'], -360)
        self.assertEqual(r['observation_declared_account_net_fen'], -90)
        self.assertEqual(r['observed_change_fen'], 270)
        self.assertEqual(r['signal'], 'REVIEW_STOP')
        self.assertEqual(r['observed_account_components'], {
            'baseline_revenue_fen': 6840, 'baseline_cost_fen': 7200,
            'observation_revenue_fen': 7110, 'observation_cost_fen': 7200,
            'revenue_change_fen': 270, 'cost_change_fen': 0})
        self.assertFalse(r['causal_effect_verified'])
        self.assertFalse(r['action_authorized'])
        self.assertEqual(r, self.review(p))
        self.assertEqual(before, (self.registry.read_bytes(), self.f.db.read_bytes()))

    def test_legacy_review_shape_unchanged(self):
        self.f.plan.pop('allocation_policy')
        p = self.register()
        self.follow()
        self.assertNotIn('observed_account_components', self.review(p))

    def test_overlap_refused(self):
        self.register()
        self.f.plan['remaining_budget_fen'] = 101
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            self.register()

    def test_changed_baseline_refused(self):
        p = self.register()
        with closing(sqlite3.connect(self.f.db)) as db, db:
            db.execute("UPDATE bundles SET report_json='{}'")
        with self.assertRaisesRegex(ValueError, 'report or metadata mismatch'):
            self.review(p)

    def test_component_reconciliation_refuses_inconsistent_read(self):
        p = self.register()
        self.follow()
        actual = experiment.digest
        def changed(*args):
            result = actual(*args)
            if args[3:5] == ('2026-12-15', '2026-12-17'):
                result['declared_finance_subtotals']['revenue']['actual_fen'] += 1
            return result
        with patch.object(experiment, 'digest', side_effect=changed), self.assertRaisesRegex(ValueError, 'component'):
            self.review(p)


if __name__ == '__main__':
    unittest.main()
