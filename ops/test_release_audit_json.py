"""Malformed active-task payloads must not disappear from the risk inventory."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from content_quality.video_release_hold import VIDEO_HOLD, TYPE_HOLD, audit_release_states


class ReleaseAuditJsonTests(unittest.TestCase):
    def audit(self, records):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'queue.sqlite'
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('CREATE TABLE tasks(task_id TEXT PRIMARY KEY,status TEXT,content_type TEXT,payload_json TEXT)')
                db.executemany('INSERT INTO tasks VALUES(?,?,?,?)', records)
            before = path.read_bytes()
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('PRAGMA query_only=ON')
                report = audit_release_states(db)
            self.assertEqual(before, path.read_bytes())
            self.assertFalse(report['publish_authorized'])
            return report

    def assert_held(self, raw, kind='article', code=TYPE_HOLD):
        result = self.audit([('task', 'READY', kind, raw)])
        self.assertEqual(result['held_tasks'], [{'task_id': 'task', 'status': 'READY', 'code': code}])
        self.assertEqual(result['by_status']['READY']['text_type_only'], 0)

    def test_duplicate_content_type(self):
        self.assert_held('{"content":{"content_type":"video","content_type":"article"}}')

    def test_duplicate_content_object(self):
        self.assert_held('{"content":{"content_type":"video"},"content":{"content_type":"article"}}')

    def test_duplicate_nested_metadata(self):
        self.assert_held('{"content":{"content_type":"article"},"review":{"ok":false,"ok":true}}')

    def test_nonstandard_constants(self):
        for constant in ('NaN', 'Infinity', '-Infinity'):
            with self.subTest(constant=constant):
                self.assert_held('{"content":{"content_type":"article"},"score":' + constant + '}')

    def test_parser_recursion_error_does_not_abort_inventory(self):
        raw = '{"content":{"content_type":"article"}}'
        original = json.loads
        def parse(value, **kwargs):
            if value == raw:
                raise RecursionError("fixture parser limit")
            return original(value, **kwargs)
        with patch("content_quality.video_release_hold.json.loads", side_effect=parse):
            result = self.audit([('a', 'RUNNING', 'article', raw), ('b', 'READY', 'video', '{}')])
        self.assertEqual([(r['task_id'], r['code']) for r in result['held_tasks']], [('a', TYPE_HOLD), ('b', VIDEO_HOLD)])

    def test_declared_video_stays_blocked(self):
        self.assert_held('{"content":{},"content":{}}', 'video', VIDEO_HOLD)

    def test_valid_active_and_inactive_scope(self):
        raw = '{"content":{"content_type":"article"},"score":1.25}'
        result = self.audit([('a', 'READY', 'article', raw), ('b', 'PUBLISHED', 'article', 'bad')])
        self.assertEqual(result['held_tasks'], [])
        self.assertEqual(result['by_status']['READY']['text_type_only'], 1)


if __name__ == '__main__':
    unittest.main()
