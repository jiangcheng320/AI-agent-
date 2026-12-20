import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from ttauto.scheduler.runtime import (
    SchedulerState, STATE_TABLE_SQL, K_LAST_RUN_ID, K_RUN_COUNT,
    K_OWNER, K_STATUS, RUNNING,
)
from ttauto.scheduler.runner import DailyRunner

class Queue:
    def __init__(self,path):
        self.path=path
        self.local=threading.local()
    @property
    def conn(self):
        if not hasattr(self.local,'conn'):
            self.local.conn=sqlite3.connect(self.path,isolation_level=None,timeout=3)
            self.local.conn.row_factory=sqlite3.Row
        return self.local.conn
    def close(self):
        if hasattr(self.local,'conn'):
            self.local.conn.close()
            del self.local.conn
    @contextmanager
    def _tx(self):
        db=self.conn
        db.execute('BEGIN IMMEDIATE')
        try:
            yield db
            db.execute('COMMIT')
        except BaseException:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise

class State(SchedulerState):
    def init_db(self): pass
    def _now(self): return '2026-12-17T18:00:00+08:00'
    def rows(self): return self.get_all()

class RecordTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        path=Path(tmp.name)/'test.db'; self.qa=Queue(path); self.qb=Queue(path)
        self.addCleanup(self.qa.close); self.addCleanup(self.qb.close)
        self.qa.conn.executescript(STATE_TABLE_SQL)
        self.a=State(self.qa); self.b=State(self.qb)
        self.a.set(K_OWNER,'a');self.a.set(K_STATUS,RUNNING)
    def test_legacy_record(self):
        self.a.record_run(run_id='one',status='OK')
        self.assertEqual(self.b.get(K_RUN_COUNT),'1')
    def test_stale_owner_cannot_record(self):
        self.b.set(K_OWNER,'b');before=self.b.rows()
        self.assertFalse(self.a.record_run(run_id='old',status='FAILED',expected_owner='a'))
        self.assertEqual(self.b.rows(),before)
    def test_stopped_cannot_record(self):
        self.a.set(K_STATUS,'STOPPED');before=self.a.rows()
        self.assertFalse(self.a.record_run(run_id='old',status='OK',expected_owner='a'))
        self.assertEqual(self.b.rows(),before)
    def test_atomic_rollback(self):
        before=self.a.rows()
        self.qa.conn.execute("CREATE TRIGGER deny BEFORE INSERT ON scheduler_state WHEN NEW.key='run_count' BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.a.record_run(run_id='x',status='FAILED',error='oops')
        self.assertFalse(self.qa.conn.in_transaction)
        self.assertEqual(self.b.rows(),before)
    def test_concurrent_count(self):
        self.a.record_run(run_id='initial',status='OK')
        read,resume,entered,done=(threading.Event() for _ in range(4));errors=[]
        original=self.a.get
        def paused(k, default=None):
            value=original(k, default)
            if k==K_RUN_COUNT:
                read.set()
                if not resume.wait(5): raise RuntimeError('timeout')
            return value
        self.a.get=paused
        def work(st,q,second=False):
            try:
                if second: entered.set()
                st.record_run(run_id='b' if second else 'a',status='OK')
            except BaseException as e: errors.append(e)
            finally:
                q.close()
                if second: done.set()
        t1=threading.Thread(target=work,args=(self.a,self.qa));t2=threading.Thread(target=work,args=(self.b,self.qb,True))
        t1.start()
        try:
            self.assertTrue(read.wait(5));t2.start();self.assertTrue(entered.wait(5));done.wait(.2)
        finally:
            resume.set();t1.join(5)
            if t2.ident is not None:t2.join(5)
            self.a.get=original
        self.assertFalse(t1.is_alive() or t2.is_alive());self.assertEqual(errors,[])
        self.assertEqual(self.b.get(K_RUN_COUNT),'3')
    def test_finalize_refusal_reports_failure(self):
        runner=object.__new__(DailyRunner);runner.sched=self.a;runner.worker_id='a'
        self.b.set(K_OWNER,'b');before=self.b.rows()
        report=SimpleNamespace(aborted=False,quota_satisfied=False,outcomes=[],failures=[],run_id='old',abort_reason='',warnings=[],real_publish_executed=False)
        self.assertIs(runner._finalize(report,save=False),report)
        self.assertTrue(report.aborted);self.assertTrue(report.warnings)
        self.assertEqual(self.b.rows(),before)
    def test_finalize_authorized(self):
        runner=object.__new__(DailyRunner);runner.sched=self.a;runner.worker_id='a'
        report=SimpleNamespace(aborted=False,quota_satisfied=False,outcomes=[],failures=[],run_id='new',abort_reason='',warnings=[],real_publish_executed=False)
        self.assertIs(runner._finalize(report,save=False),report)
        self.assertFalse(report.aborted);self.assertEqual(self.b.get(K_LAST_RUN_ID),'new')

if __name__=='__main__': unittest.main()
