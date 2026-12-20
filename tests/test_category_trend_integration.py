"""Exercise category trends from real imported bundles, not fabricated trend reports."""
import hashlib
import unittest

import test_category_import as fixture
from ttauto.operations_archived_trends import archived_trends
from ttauto.operations_import import import_bundle


class CategoryTrendIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CategoryImportTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def save(self, day, *, missing=False, changed=False, unknown=False):
        f = self.f
        start = f'2026-12-{day:02d}'
        end = f'2026-12-{day+1:02d}'
        f.finance.update(start=start, end=start, records=[])
        f.metrics.update(start=start + 'T00:00:00+08:00', end=end + 'T00:00:00+08:00', snapshots=[])
        f.index.update(files={}, receipts={})
        f.dest = f.root / ('bundle-' + start)
        for kind in ('revenue', 'cost'):
            f.put('coverage-' + kind, (start + kind).encode())
        for n in range(6):
            work = 'work-' + str(n)
            category = '科技' if n < 3 else '生活'
            if changed and n == 0:
                category = '财经'
            for kind, amount in (('revenue', 500 + (day - 15) * 100 if n < 3 else 100), ('cost', 300)):
                ref = start + work + kind
                state = 'unknown' if unknown and n == 0 and kind == 'cost' else 'actual'
                f.finance['records'].append(dict(account_id='a', date=start, kind=kind, state=state,
                    source='fixture', record_id=ref, evidence_ref=ref, work_id=work,
                    amount_fen=None if state == 'unknown' else amount))
                f.put(ref, ref.encode())
            for suffix, value, stamp in (('start', (day - 15) * 10, f.metrics['start']),
                                         ('end', (day - 14) * 10, f.metrics['end'])):
                ref = start + work + suffix
                f.metrics['snapshots'].append(dict(account_id='a', source='fixture', work_id=work,
                    content_type='article', observed_at=stamp, evidence_ref=ref, cumulative={'reads': value}))
                f.put(ref, ref.encode())
            ref = 'receipt:' + work
            f.index['receipts'][work] = ref
            f.put(ref, fixture.encode(dict(schema='work-receipt-v1', account_id='a', remote_id=work,
                task_id='task-' + work, content_type='article', status='PUBLISHED', dry_run=False,
                origin='platform_export', published_at='2026-12-14T10:00:00+08:00')))
            if not (missing and n == 0):
                f.put('category:' + work, fixture.encode(dict(schema='work-category-evidence-v1',
                    account_id='a', work_id=work, category=category)))
        f.prepare()
        return import_bundle(f.db, f.dest, f.shared)['bundle_id']

    def report(self):
        return archived_trends(self.f.db, self.f.shared, 'a', '2026-12-15', '2026-12-17', '+08:00')

    def groups(self):
        return {g['label'][0]: g for g in self.report()['trend_report']['by_category']}

    def test_positive_and_negative_domains_from_imported_evidence(self):
        ids = [self.save(day) for day in (15, 16, 17)]
        before = self.f.db.read_bytes()
        report = self.report()
        self.assertEqual(report['bundle_ids'], ids)
        groups = {g['label'][0]: g for g in report['trend_report']['by_category']}
        self.assertEqual(groups['科技']['signal'], 'REVIEW_POSITIVE_IMPROVING_BALANCE')
        self.assertEqual(groups['生活']['signal'], 'REVIEW_PERSISTENT_NEGATIVE_BALANCE')
        self.assertEqual([p['complete_attributed_balance_fen'] for p in groups['科技']['periods']], [600, 900, 1200])
        self.assertEqual([p['complete_attributed_balance_fen'] for p in groups['生活']['periods']], [-600, -600, -600])
        self.assertEqual(report['trend_report']['declared_account_net_for_supplied_contiguous_periods_fen'], 900)
        self.assertIsNone(groups['科技']['net_profit_fen'])
        self.assertFalse(report['action_authorized'])
        self.assertFalse(report['category_authenticity_verified'])
        self.assertEqual(len(report['trend_report']['periods'][0]['category_evidence']), 6)
        self.assertEqual(before, self.f.db.read_bytes())

    def test_missing_category_is_not_inferred(self):
        self.save(15)
        self.save(16, missing=True)
        self.save(17)
        groups = self.groups()
        self.assertEqual(groups['科技']['signal'], 'INSUFFICIENT_COMPARABLE_DATA')
        self.assertIn('work_set_changed', groups['科技']['limitations'])
        self.assertIn('unclassified_segment', groups[None]['limitations'])
        self.assertEqual(groups['生活']['signal'], 'REVIEW_PERSISTENT_NEGATIVE_BALANCE')

    def test_category_change_refuses_comparison(self):
        self.save(15)
        self.save(16, changed=True)
        self.save(17)
        with self.assertRaisesRegex(ValueError, 'category changed'):
            self.report()

    def test_tampered_category_refuses_comparison(self):
        for day in (15, 16, 17):
            self.save(day)
        raw = fixture.encode(dict(schema='work-category-evidence-v1', account_id='a', work_id='work-0', category='科技'))
        (self.f.shared / hashlib.sha256(raw).hexdigest()).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'category evidence digest mismatch'):
            self.report()

    def test_missing_period_blocks_all_trends(self):
        self.save(15)
        self.save(17)
        report = self.report()
        self.assertFalse(report['archived_period_coverage_complete'])
        self.assertIsNone(report['trend_report'])

    def test_unknown_cost_blocks_positive_signal(self):
        self.save(15)
        self.save(16, unknown=True)
        self.save(17)
        groups = self.groups()
        self.assertEqual(groups['科技']['signal'], 'INSUFFICIENT_COMPARABLE_DATA')
        self.assertIn('missing_or_incomplete_balance', groups['科技']['limitations'])
        self.assertIsNone(self.report()['trend_report']['declared_account_net_for_supplied_contiguous_periods_fen'])


if __name__ == '__main__':
    unittest.main()
