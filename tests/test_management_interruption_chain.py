"""Audit files through management snapshot and actual HTML renderer."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto.management_snapshot import management_snapshot
from ttauto.management_html import render
from ttauto.reports.interruption import save_interruption_audit


class InterruptionChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.args = dict(queue_path=self.root / 'queue.db', archive_path=self.root / 'archive.db',
                         archive_objects=self.root, budget_path=self.root / 'budget.db',
                         budget_objects=self.root, account_id='a', envelope_id='e', day='2026-12-18',
                         start_date='2026-12-18', end_date='2026-12-18', accounting_offset='+08:00')
        for name in ('_queue', '_finance', '_budget', '_strategy'):
            guard = patch('ttauto.management_snapshot.' + name, return_value=None)
            guard.start()
            self.addCleanup(guard.stop)

    def snapshot(self, **kw):
        return management_snapshot(**dict(self.args, **kw))

    def mixed(self):
        save_interruption_audit({'run_id': 'private-run'}, event='OWNERSHIP_LOST', report_dir=self.root)
        p = save_interruption_audit({'run_id': 'private-bad'}, event='LOCK_REFUSED', report_dir=self.root)
        p.write_text('{', encoding='utf-8')
        (p.parent.parent / 'event-pending').mkdir()
        return json.loads(json.dumps(self.snapshot(interruption_report_dir=self.root)))

    def test_real_file_to_snapshot_to_html(self):
        report = self.mixed()
        page = render(report)
        for label, count in [('扫描条目总数', 3), ('结构有效事件', 1), ('无效事件记录', 1),
                             ('未完成事件记录', 1), ('实例权限失效', 1), ('实例抢锁失败', 0)]:
            self.assertIn(f'<dt>{label}</dt><dd>{count}</dd>', page)
        self.assertIn('INTERRUPTION_RECORD_INVALID', report['alerts'])
        self.assertNotIn('private-run', json.dumps(report) + page)
        self.assertFalse(report['action_authorized'])

    def test_saved_alerts_reconstructed(self):
        report = self.mixed()
        report['alerts'] = []
        page = render(report)
        for message in ('存在历史中断事件记录', '中断审计存在无效记录', '中断审计存在未完成记录'):
            self.assertIn(message, page)

    def test_saved_data_revalidated(self):
        original = self.mixed()
        for key, value in [('entry_count', 9), ('publish_authorized', True), ('valid_count', True)]:
            with self.subTest(key=key):
                report = json.loads(json.dumps(original))
                report['interruption_audit']['data'][key] = value
                page = render(report)
                self.assertIn('中断审计数据不可用', page)
                self.assertNotIn('<dt>扫描条目总数</dt>', page)

    def test_missing_and_unconfigured_are_distinct(self):
        self.assertNotIn('中断审计', render(self.snapshot()))
        report = self.snapshot(interruption_report_dir=self.root)
        self.assertIsNone(report['interruption_audit']['data'])
        self.assertIn('中断审计数据不可用', render(report))
        self.assertFalse((self.root / 'interruption-audit').exists())


if __name__ == '__main__':
    unittest.main()
