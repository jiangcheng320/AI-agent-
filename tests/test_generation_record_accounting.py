import json
import sqlite3
import unittest
from types import SimpleNamespace

from ttauto.scheduler.quota import DailyQuota, compute_daily_counters

DAY = '2026-12-16'


class GenerationAccountingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute('CREATE TABLE tasks(task_id TEXT, task_type TEXT, trend_id TEXT, status TEXT, content_type TEXT, created_at TEXT, payload_json TEXT)')
        self.q = SimpleNamespace(conn=self.db, count_by_status=lambda: {})

    def add(self, key, *, ok=True, outer='article', inner='article', status='READY', day=DAY, omit_ok=False):
        gen = {'generated_at': day + 'T08:00:00+08:00'}
        if not omit_ok:
            gen['ok'] = ok
        content = {'title': '测试标题', 'body': '测试正文'}
        if inner is not None:
            content['content_type'] = inner
        payload = {'generation': gen, 'content': content}
        self.db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?)',
                        (key, 'hotspot', key, status, outer, DAY, json.dumps(payload)))

    def counters(self):
        return compute_daily_counters(self.q, DailyQuota(), day=DAY)

    def test_exact_success_and_failure_flags(self):
        self.add('success')
        self.add('failure', ok=False)
        for i, value in enumerate(('false', 'true', 1, 0, None)):
            self.add(str(i), ok=value)
        self.add('missing', omit_ok=True)
        c = self.counters()
        self.assertEqual(c.model_calls, 8)
        self.assertEqual(c.generated_total, 1)
        self.assertEqual(c.model_call_failed, 1)
        self.assertEqual(c.generation_unverified, 6)
        self.assertEqual(c.publish_candidates, 1)

    def test_conflicting_or_unrecognized_type_is_not_success(self):
        self.add('conflict', outer='article', inner='micro_post')
        self.add('unknown', outer='other', inner='other')
        self.add('missing', outer='', inner=None)
        c = self.counters()
        self.assertEqual(c.generated_total, 0)
        self.assertEqual(c.quality_passed, 0)
        self.assertEqual(c.generation_unverified, 3)
        self.assertEqual(c.publish_candidates, 0)

    def test_sqlite_row_column_fallback(self):
        self.add('article', inner=None)
        self.add('micro', outer='micro_post', inner=None)
        c = self.counters()
        self.assertEqual(c.generated_by_type, {'article': 1, 'micro_post': 1})
        self.assertEqual(c.quality_ok_by_type, c.generated_by_type)
        self.assertEqual(c.publishable_by_type, c.generated_by_type)

    def test_valid_quality_block_not_model_failure(self):
        self.add('blocked', status='FAILED')
        c = self.counters()
        self.assertEqual((c.generated_total, c.quality_blocked, c.model_call_failed), (1, 1, 0))
        self.assertEqual(c.generation_unverified, 0)

    def test_timestamp_converted_before_counting(self):
        self.add("one")
        for zone, expected in [("Asia/Shanghai", 1), ("UTC", 0)]:
            self.q.timezone = zone
            raw = json.dumps({"generation": {"generated_at": "2026-12-15T19:00:00Z", "ok": True}})
            self.db.execute("UPDATE tasks SET payload_json=?", (raw,))
            c = self.counters()
            self.assertEqual((c.generated_total, c.model_calls), (expected, expected))

    def test_uncertain_entries_hold_capacity_without_claiming_success_or_cost(self):
        self.db.execute("ALTER TABLE tasks ADD COLUMN updated_at TEXT")
        for raw in ('{"generation":', '{"generation":null}', '{"generation":{"ok":true}}',
                    '{"generation":{"ok":true,"generated_at":"2026-12-16invalid"}}',
                    '{"generation":{"ok":true,"generated_at":"2026-12-16T11:00:00"}}',
                    '{"generation":{"generated_at":"2026-12-16T01:00:00+08:00","ok":true,"ok":false}}'):
            with self.subTest(raw=raw):
                self.db.execute("DELETE FROM tasks")
                self.db.execute("INSERT INTO tasks(payload_json,updated_at) VALUES(?,?)",
                                (raw, DAY+"T02:00:00+08:00"))
                c = self.counters()
                self.assertEqual((c.generated_total, c.model_calls, c.generation_unverified), (0, 0, 1))
                self.assertEqual(c.generation_admission_remaining, c.quota.generation_cap - 1)
                self.db.execute("UPDATE tasks SET updated_at='2026-12-15T15:59:59Z'")
                self.assertEqual(self.counters().generation_unverified, 0)

    def test_other_day_not_counted(self):
        self.add('old', ok='false', day='2026-12-15')
        self.add('today')
        c = self.counters()
        self.assertEqual((c.model_calls, c.generated_total, c.generation_unverified), (1, 1, 0))


if __name__ == '__main__':
    unittest.main()
