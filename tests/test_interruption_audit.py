import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ttauto.reports import generator, interruption
from ttauto.scheduler.runner import DailyRunner
from ttauto.scheduler.runtime import K_OWNER, K_STATUS, RUNNING, STATE_TABLE_SQL
from test_scheduler_record_atomicity import Queue, State


class InterruptionAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.q = Queue(self.root / 'state.db')
        self.addCleanup(self.q.close)
        self.q.conn.executescript(STATE_TABLE_SQL)
        self.state = State(self.q)
        self.state.set(K_OWNER, 'new-owner')
        self.state.set(K_STATUS, RUNNING)
        self.runner = object.__new__(DailyRunner)
        self.runner.sched, self.runner.worker_id = self.state, 'old-owner'
        p = patch.object(generator, 'REPORTS_DIR', self.root)
        p.start()
        self.addCleanup(p.stop)

    def report(self):
        return {'run_id': 'run-1', 'model_calls': 2, 'outcomes': [{'body': 'SECRET'}],
                'abort_reason': 'SECRET', 'real_publish_executed': False}

    def events(self):
        return sorted(self.root.glob('interruption-audit/event-*/event.json'))

    def save(self, event='OWNERSHIP_LOST'):
        return interruption.save_interruption_audit(self.report(), event=event, report_dir=self.root)

    def finalizer_report(self):
        return SimpleNamespace(aborted=False, quota_satisfied=False, outcomes=[], failures=[],
                               run_id='run-1', abort_reason='', warnings=[], real_publish_executed=False,
                               to_dict=self.report)

    def test_whitelist_and_known_attempts(self):
        path = self.save()
        text = path.read_text(encoding='utf-8')
        value = json.loads(text)
        self.assertNotIn('SECRET', text)
        self.assertEqual(value['pipeline_attempts'], 2)
        self.assertEqual(value['returned_outcomes'], 1)
        self.assertFalse(value['daily_update_authorized_by_audit'])
        self.assertFalse(value['shared_summary_verified_by_audit'])

    def test_repeated_and_concurrent_events_do_not_overwrite(self):
        first = self.save()
        before = first.read_bytes()
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(lambda _: self.save(), range(12)))
        self.assertEqual(len(set(paths + [first])), 13)
        self.assertEqual(len(self.events()), 13)
        self.assertEqual(first.read_bytes(), before)

    def test_invalid_event_and_identifier_rejected(self):
        for event, run_id in [('UNKNOWN', 'run-1'), ('OWNERSHIP_LOST', '../escape')]:
            with self.subTest(event=event), self.assertRaises(ValueError):
                interruption.save_interruption_audit({'run_id': run_id}, event=event, report_dir=self.root)
        self.assertFalse(self.events())

    def test_unknown_counts_remain_unknown(self):
        path = interruption.save_interruption_audit({'run_id': 'run-2', 'model_calls': True},
                    event='LOCK_REFUSED', report_dir=self.root)
        value = json.loads(path.read_text(encoding='utf-8'))
        self.assertIsNone(value['pipeline_attempts'])
        self.assertIsNone(value['returned_outcomes'])
        self.assertIsNone(value['real_publish_executed'])

    def test_atomic_failure_preserves_previous_event(self):
        first = self.save()
        before = first.read_bytes()
        with patch.object(interruption, 'atomic_write_text', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(self.events(), [first])
        self.assertEqual(first.read_bytes(), before)
        self.assertEqual(len(list(first.parent.parent.iterdir())), 1)

    def test_finalize_refusal_persists_only_audit(self):
        before = self.state.get_all()
        daily = self.root / 'daily-2026-12-17.json'
        daily.write_text('new', encoding='utf-8')
        report = self.finalizer_report()
        self.assertIs(self.runner._finalize(report), report)
        self.assertTrue(report.aborted)
        self.assertEqual(self.state.get_all(), before)
        self.assertEqual(daily.read_text(encoding='utf-8'), 'new')
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(json.loads(self.events()[0].read_text(encoding='utf-8'))['event'], 'SUMMARY_NOT_COMMITTED')

    def test_save_false_has_no_file_side_effect(self):
        self.runner._finalize(self.finalizer_report(), save=False)
        self.assertFalse(self.events())

    def test_audit_failure_reports_warning_and_does_not_touch_state(self):
        before = self.state.get_all()
        report = self.finalizer_report()
        with patch.object(interruption, 'save_interruption_audit', side_effect=OSError('fixture')):
            self.runner._finalize(report)
        self.assertTrue(report.aborted)
        self.assertTrue(any('独立中断审计写入失败' in w for w in report.warnings))
        self.assertEqual(self.state.get_all(), before)
        self.assertFalse(self.events())


if __name__ == '__main__':
    unittest.main()
