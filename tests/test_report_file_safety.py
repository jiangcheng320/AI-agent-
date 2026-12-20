"""Report file safety with actual files and isolated SQLite transactions."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ttauto.reports import atomic_files, generator
from ttauto.scheduler.runner import DailyRunner
from ttauto.scheduler.runtime import K_OWNER, K_STATUS, RUNNING
from test_scheduler_record_atomicity import Queue, State


class ReportFileSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.qa, self.qb = Queue(self.root / 'state.db'), Queue(self.root / 'state.db')
        self.addCleanup(self.qa.close)
        self.addCleanup(self.qb.close)
        from ttauto.scheduler.runtime import STATE_TABLE_SQL
        self.qa.conn.executescript(STATE_TABLE_SQL)
        self.a, self.b = State(self.qa), State(self.qb)
        self.a.set(K_OWNER, 'a')
        self.a.set(K_STATUS, RUNNING)
        self.a.record_run(run_id='old', status='OK', expected_owner='a')

    def report(self, run_id):
        return {'run_id': run_id, 'started_at': '2026-12-17T18:00:00+08:00'}

    def daily(self, run_id):
        return generator.save_daily_report(self.report(run_id), report_dir=self.root)

    def test_replace_failure_preserves_previous_file(self):
        p = self.root / 'report.json'
        generator.write_json(p, {'old': True})
        before = p.read_bytes()
        with patch.object(atomic_files.os, 'replace', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                generator.write_json(p, {'new': True})
        self.assertEqual(p.read_bytes(), before)
        self.assertFalse(list(self.root.glob('.report-*.tmp')))

    def test_fsync_failure_preserves_previous_file(self):
        p = self.root / 'report.md'
        p.write_text('old', encoding='utf-8')
        with patch.object(atomic_files.os, 'fsync', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                atomic_files.atomic_write_text(p, 'new')
        self.assertEqual(p.read_text(encoding='utf-8'), 'old')
        self.assertFalse(list(self.root.glob('.report-*.tmp')))

    def test_successful_daily_and_run_reports(self):
        daily = self.daily('old')
        run = generator.save_scheduler_run(self.report('old'), report_dir=self.root)
        for result in (daily, run):
            self.assertIn('old', Path(result['markdown']).read_text(encoding='utf-8'))
            self.assertEqual(json.loads(Path(result['json']).read_text(encoding='utf-8'))['run_id'], 'old')
        self.assertFalse(list(self.root.glob('.report-*.tmp')))

    def test_new_owner_denies_old_daily_write(self):
        self.b.set(K_OWNER, 'b')
        self.b.record_run(run_id='new', status='OK', expected_owner='b')
        p = Path(self.daily('new')['json'])
        self.assertFalse(self.a.write_daily_if_current(owner='a', run_id='old', write=lambda: self.daily('old')))
        self.assertEqual(json.loads(p.read_text(encoding='utf-8'))['run_id'], 'new')

    def test_same_owner_newer_run_denies_old_daily_write(self):
        self.b.record_run(run_id='new', status='OK', expected_owner='a')
        p = Path(self.daily('new')['json'])
        self.assertFalse(self.a.write_daily_if_current(owner='a', run_id='old', write=lambda: self.daily('old')))
        self.assertEqual(json.loads(p.read_text(encoding='utf-8'))['run_id'], 'new')

    def test_guard_failure_releases_transaction(self):
        def fail():
            raise OSError('fixture')
        with self.assertRaises(OSError):
            self.a.write_daily_if_current(owner='a', run_id='old', write=fail)
        self.assertFalse(self.qa.conn.in_transaction)
        self.assertTrue(self.b.record_run(run_id='new', status='OK', expected_owner='a'))

    def test_daily_writer_serializes_new_summary(self):
        started, resume, entered, done = (threading.Event() for _ in range(4))
        errors, results = [], []
        def write():
            started.set()
            if not resume.wait(5):
                raise RuntimeError('fixture timeout')
            self.daily('old')
        def first():
            try:
                results.append(self.a.write_daily_if_current(owner='a', run_id='old', write=write))
            except BaseException as exc:
                errors.append(exc)
            finally:
                self.qa.close()
        def second():
            try:
                entered.set()
                results.append(self.b.record_run(run_id='new', status='OK', expected_owner='a'))
                results.append(self.b.write_daily_if_current(owner='a', run_id='new', write=lambda: self.daily('new')))
            except BaseException as exc:
                errors.append(exc)
            finally:
                self.qb.close()
                done.set()
        t1 = threading.Thread(target=first)
        t2 = threading.Thread(target=second)
        t1.start()
        try:
            self.assertTrue(started.wait(5))
            t2.start()
            self.assertTrue(entered.wait(5))
            self.assertFalse(done.wait(0.2))
        finally:
            resume.set()
            t1.join(5)
            if t2.ident is not None:
                t2.join(5)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [True, True, True])
        self.assertEqual(json.loads((self.root / 'daily-2026-12-17.json').read_text(encoding='utf-8'))['run_id'], 'new')


    def finalizer(self):
        runner = object.__new__(DailyRunner)
        runner.sched, runner.worker_id = self.a, 'a'
        report = SimpleNamespace(aborted=False, quota_satisfied=False, outcomes=[],
                                 failures=[], run_id='old', abort_reason='', warnings=[],
                                 real_publish_executed=False,
                                 to_dict=lambda: self.report('old'))
        return runner, report

    def test_finalize_writes_daily_for_current_run(self):
        runner, report = self.finalizer()
        with patch.object(generator, 'REPORTS_DIR', self.root):
            runner._finalize(report)
        self.assertFalse(report.aborted)
        self.assertEqual(json.loads((self.root / 'daily-2026-12-17.json').read_text(encoding='utf-8'))['run_id'], 'old')

    def test_finalize_retains_run_file_but_denies_stale_daily(self):
        runner, report = self.finalizer()
        actual_save = generator.save_scheduler_run
        def save_then_takeover(payload):
            paths = actual_save(payload, report_dir=self.root)
            self.b.set(K_OWNER, 'b')
            self.b.record_run(run_id='new', status='OK', expected_owner='b')
            self.daily('new')
            return paths
        with patch('ttauto.reports.save_scheduler_run', side_effect=save_then_takeover), \
                patch.object(generator, 'REPORTS_DIR', self.root):
            runner._finalize(report)
        self.assertTrue(report.warnings)
        self.assertEqual(json.loads((self.root / 'scheduler-old.json').read_text(encoding='utf-8'))['run_id'], 'old')
        self.assertEqual(json.loads((self.root / 'daily-2026-12-17.json').read_text(encoding='utf-8'))['run_id'], 'new')


if __name__ == '__main__':
    unittest.main()
