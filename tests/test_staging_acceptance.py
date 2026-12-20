import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from ops import staging_acceptance as acc


def empty_report():
    data = {'production': {'task_count': 0, 'held_release_count': 0, 'invalid_payload_count': 0,
                            'generated_unclassified': 0, 'generated_scripts_by_type': dict.fromkeys(('article','micro_post','video'), 0),
                            'local_ready_candidates_by_type': dict.fromkeys(('article','micro_post'), 0)},
            'finance': {'archived_period_coverage_complete': False, 'bundle_count': 0,
                        'declared_reconciled_net_fen': None, 'missing_intervals': [{'start': 'a', 'end': 'b'}]},
            'budget': {'attempt_count': 0, 'complete_locally_matched_cost_fen': None,
                       'budget_snapshot': {'cap_fen': 0, 'remaining_admission_fen': 0, 'blocked': True}},
            'strategy': {'archived_period_coverage_complete': False, 'review_signals_by_type': None, 'action_authorized': False}}
    return {'schema': 'management-snapshot-v1', 'account_id': acc.staging.ACCOUNT, 'read_only': True,
            'publish_authorized': False, 'payment_authorized': False, 'action_authorized': False,
            'sections': {k: {'status': 'READ_OK', 'data': v} for k, v in data.items()},
            'alerts': ['FINANCE_INCOMPLETE', 'BUDGET_ADMISSION_BLOCKED', 'STRATEGY_HISTORY_INCOMPLETE']}


class AcceptanceTests(unittest.TestCase):
    def test_empty_snapshot_contract(self):
        r = empty_report()
        before = copy.deepcopy(r)
        acc._require_empty_snapshot(r)
        self.assertEqual(r, before)

    def test_unknown_profit_and_no_budget_required(self):
        for section, key, value in (('finance', 'declared_reconciled_net_fen', 0),
                                    ('production', 'task_count', 1),
                                    ('strategy', 'review_signals_by_type', []),
                                    ('budget', 'budget_snapshot', {'cap_fen': 1, 'remaining_admission_fen': 1, 'blocked': False})):
            r = empty_report()
            r['sections'][section]['data'][key] = value
            with self.subTest(section=section), self.assertRaises(ValueError):
                acc._require_empty_snapshot(r)

    def test_unavailable_permission_and_alerts(self):
        for change in (lambda r: r['sections']['production'].update(status='UNAVAILABLE_OR_INVALID'),
                       lambda r: r.update(payment_authorized=True), lambda r: r.update(alerts=[])):
            r = empty_report()
            change(r)
            with self.assertRaises(ValueError):
                acc._require_empty_snapshot(r)

    def test_wrong_checkout_never_initializes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch.object(acc.staging, 'initialize') as init:
                with self.assertRaisesRegex(ValueError, 'selected checkout'):
                    acc.accept({}, root, root, '0' * 40, root / 'config', '2026-12-16')
                init.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])

    def test_wrong_package_origin_refused(self):
        root = Path(acc.__file__).resolve().parents[1]
        with patch.object(acc.importlib.util, 'find_spec', return_value=SimpleNamespace(origin='/other/ttauto/__init__.py')):
            with self.assertRaisesRegex(ValueError, 'application package'):
                acc._bound_checkout(root)

    def test_invalid_date_no_initialization(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(acc, '_bound_checkout', return_value=Path(tmp)), patch.object(acc.staging, 'initialize') as init:
            with self.assertRaises(ValueError):
                acc.accept({}, Path(tmp), Path(tmp).resolve(), '0' * 40, Path(tmp) / 'config', 'bad')
            init.assert_not_called()


if __name__ == '__main__':
    unittest.main()
