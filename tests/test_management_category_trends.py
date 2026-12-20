"""Check category management summaries against imported evidence and rendered HTML."""
import json
import unittest

import test_category_trend_integration as fixture
from ttauto.management_snapshot import _strategy
from ttauto.management_html import render


class CategoryManagementTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CategoryTrendIntegrationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def summary(self):
        return _strategy(self.f.f.db, self.f.f.shared, 'a', '2026-12-15', '2026-12-17', '+08:00')

    def document(self, data):
        return dict(schema='management-snapshot-v1', generation_day='2026-12-15',
                    start_date='2026-12-15', end_date='2026-12-17', read_only=True,
                    publish_authorized=False, payment_authorized=False, action_authorized=False,
                    alerts=[], sections={'strategy': {'status': 'READ_OK', 'data': data}})

    def test_imported_domains_reach_page_without_work_identity(self):
        for day in (15, 16, 17):
            self.f.save(day)
        before = self.f.f.db.read_bytes()
        data = self.summary()
        groups = {g['category']: g['signal'] for g in data['review_signals_by_category']}
        self.assertEqual(groups, {'科技': 'REVIEW_POSITIVE_IMPROVING_BALANCE',
                                 '生活': 'REVIEW_PERSISTENT_NEGATIVE_BALANCE'})
        page = render(self.document(data))
        self.assertIn('<dt>科技</dt><dd>正余额改善：进一步验证</dd>', page)
        self.assertIn('<dt>生活</dt><dd>持续负余额：复核投入</dd>', page)
        self.assertNotIn('work-0', page + json.dumps(data))
        self.assertNotIn('category:work-', page + json.dumps(data))
        self.assertFalse(data['action_authorized'])
        self.assertEqual(before, self.f.f.db.read_bytes())

    def test_missing_category_remains_unclassified(self):
        self.f.save(15)
        self.f.save(16, missing=True)
        self.f.save(17)
        page = render(self.document(self.summary()))
        self.assertIn('<dt>科技</dt><dd>可比数据不足</dd>', page)
        self.assertIn('<dt>未分类</dt><dd>可比数据不足</dd>', page)

    def test_gap_not_positive_or_negative_signal(self):
        self.f.save(15)
        self.f.save(17)
        data = self.summary()
        self.assertIsNone(data['review_signals_by_category'])
        self.assertIn('未知或无可比记录', render(self.document(data)))

    def test_legacy_snapshot_no_category_panel(self):
        self.assertNotIn('领域经营复核', render(self.document({'action_authorized': False})))

    def test_untrusted_label_escaped_and_authority_denied(self):
        label = '<script>alert(1)</script>'
        data = {'action_authorized': False, 'review_signals_by_category': [
            {'category': label, 'signal': 'REVIEW_POSITIVE_IMPROVING_BALANCE'}]}
        page = render(self.document(data))
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)
        self.assertNotIn(label, page)
        data['action_authorized'] = True
        page = render(self.document(data))
        self.assertNotIn('&lt;script&gt;', page)
        self.assertIn('数据不可用或无效', page)

    def test_category_display_limit_explicit(self):
        data = {'action_authorized': False, 'review_signals_by_category': [
            {'category': 'domain-' + str(i), 'signal': 'OBSERVE_NO_CLEAR_TREND'} for i in range(101)]}
        page = render(self.document(data))
        self.assertIn('<dt>domain-99</dt>', page)
        self.assertNotIn('<dt>domain-100</dt>', page)
        self.assertIn('另有未展示领域', page)


if __name__ == '__main__':
    unittest.main()
