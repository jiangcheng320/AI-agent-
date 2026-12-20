import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path

from ttauto.runtime_health import runtime_snapshot
from ttauto.management_html import render, main
from test_management_html import fixture

NOW = "2026-12-16T08:00:00+08:00"


class RuntimeHealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "queue.sqlite"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE scheduler_state(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at TEXT NOT NULL)")
        self.put(status="RUNNING", owner="private-owner", host="private-host", pid="123", stop_requested="0",
                 heartbeat_at="2026-12-16T07:59:30+08:00")

    def put(self, **values):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT OR REPLACE INTO scheduler_state VALUES(?,?,?)", [(k,v,NOW) for k,v in values.items()])

    def report(self, **kwargs):
        return runtime_snapshot(self.db, now=NOW, **kwargs)

    def test_fresh_read_only_and_private(self):
        before = self.db.read_bytes()
        r = self.report()
        self.assertEqual(r["state"], "HEARTBEAT_FRESH")
        self.assertEqual(r["heartbeat_age_seconds"], 30)
        self.assertFalse(r["process_identity_verified"])
        self.assertFalse(r["runtime_health_verified"])
        self.assertNotIn("private-", json.dumps(r))
        self.assertEqual(self.db.read_bytes(), before)

    def test_stale_and_boundary(self):
        self.assertEqual(self.report(stale_seconds=30)["state"], "HEARTBEAT_FRESH")
        self.assertEqual(self.report(stale_seconds=29)["state"], "HEARTBEAT_STALE")

    def test_stop_requested_and_stopped(self):
        self.put(stop_requested="1")
        self.assertEqual(self.report()["state"], "STOP_REQUESTED")
        self.put(status="STOPPED", owner="", pid="")
        self.assertEqual(self.report()["state"], "STOPPED_RECORDED")

    def test_future_and_naive_heartbeat(self):
        self.put(heartbeat_at="2026-12-16T08:00:01+08:00")
        self.assertEqual(self.report()["state"], "CLOCK_INCONSISTENT")
        self.assertIsNone(self.report()["heartbeat_age_seconds"])
        self.put(heartbeat_at="2026-12-16T08:00:00")
        self.assertEqual(self.report()["state"], "STATE_UNKNOWN")

    def test_invalid_state_fields(self):
        for key, bad, good in (("pid","-1","123"),("host","","private-host"),("status","private-state","RUNNING"),("stop_requested","maybe","0")):
            self.put(**{key: bad})
            self.assertEqual(self.report()["state"], "STATE_UNKNOWN")
            self.put(**{key: good})
        for threshold in (True,0,-1,86401):
            with self.assertRaises(ValueError):
                self.report(stale_seconds=threshold)

    def test_missing_empty_and_missing_table(self):
        missing = self.db.with_name("missing.sqlite")
        self.assertEqual(runtime_snapshot(missing, now=NOW)["state"], "UNAVAILABLE")
        self.assertFalse(missing.exists())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM scheduler_state")
        self.assertEqual(self.report()["state"], "STATE_UNKNOWN")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE scheduler_state")
        self.assertEqual(self.report()["state"], "UNAVAILABLE")

    def test_html_runtime_and_legacy(self):
        self.assertNotIn("调度状态", render(fixture()))
        page = render(fixture(), self.report())
        self.assertIn("心跳新鲜（进程身份未核验）", page)
        self.assertIn("<dt>心跳年龄（秒）</dt><dd>30</dd>", page)
        self.assertNotIn("private-", page)
        self.assertIn("调度状态需复核", render(fixture(), self.report(stale_seconds=29)))

    def test_cli_actual_db(self):
        self.put(status="STOPPED")
        path = self.db.with_suffix(".json")
        path.write_text(json.dumps(fixture()), encoding="utf-8")
        before = self.db.read_bytes()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main([str(path), "--scheduler-db", str(self.db)]), 0)
        self.assertIn("记录为已停止", out.getvalue())
        self.assertEqual(self.db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
