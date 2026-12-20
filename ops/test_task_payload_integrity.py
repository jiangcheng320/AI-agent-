"""Real SQLite row decoding; no production database or release authorization."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto.queue.models import Task
from ttauto.queue.store import TaskQueue
from content_quality.release_gate import ReleaseGate


class ReadOnlyTaskStore:
    get_task = TaskQueue.get_task

    def __init__(self, conn):
        self.conn = conn


class StopAtMedia:
    def __init__(self):
        self.calls = []

    def list_by_trend(self, key):
        self.calls.append(key)
        raise RuntimeError('fixture stops at media lookup')


class TaskPayloadIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = sqlite3.connect(Path(tmp.name) / 'queue.db')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('CREATE TABLE tasks(task_id TEXT PRIMARY KEY, task_type TEXT, '
                          'dedup_key TEXT, status TEXT, content_type TEXT, payload_json TEXT)')
        self.store = ReadOnlyTaskStore(self.conn)
        self.media = StopAtMedia()
        self.gate = ReleaseGate(None, task_queue=self.store, media_registry=self.media)

    def read(self, raw):
        self.conn.execute('INSERT OR REPLACE INTO tasks VALUES (?,?,?,?,?,?)',
                          ('work-1', 'news', 'dedup-1', 'READY', 'article', raw))
        self.conn.commit()
        return self.store.get_task('work-1')

    def assert_invalid(self, raw):
        task = self.read(raw)
        self.assertEqual(task.payload, {'_raw': raw})
        self.assertEqual(task.status, 'READY')
        result = self.gate.check_by_task_id('work-1')
        self.assertFalse(result.ok)
        self.assertIn('CONTENT_TYPE_UNVERIFIED', [c.name for c in result.checks if not c.ok])
        self.assertEqual(self.media.calls, [])
        self.assertEqual(self.conn.execute('SELECT payload_json FROM tasks').fetchone()[0], raw)

    def test_valid_payload_round_trip(self):
        payload = {'content': {'content_type': 'article', 'body': '公交信息。',
                               'facts': [{'claim': '座椅', 'evidence': '依据'}]},
                   'metrics': [0, 1.25e2, None, True, 'NaN']}
        task = self.read(json.dumps(payload, ensure_ascii=False))
        self.assertIsInstance(task, Task)
        self.assertEqual(task.payload, payload)
        self.assertEqual(json.loads(task.payload_json), payload)
        result = self.gate.check_by_task_id('work-1')
        self.assertFalse(result.ok)
        self.assertIn('MEDIA_STORE_ERROR', [c.name for c in result.checks if not c.ok])
        self.assertEqual(self.media.calls, ['work-1'])

    def test_duplicate_content_objects_blocked(self):
        self.assert_invalid('{"content":{"content_type":"video"},'
                            '"content":{"content_type":"article","body":"文字"}}')

    def test_duplicate_nested_type_blocked(self):
        self.assert_invalid('{"content":{"content_type":"video","content_type":"article"}}')

    def test_duplicate_escaped_keys_blocked(self):
        self.assert_invalid('{"content":{"content_type":"article","body":"甲","\\u0062ody":"乙"}}')

    def test_duplicate_nested_fact_keys_blocked(self):
        self.assert_invalid('{"content":{"content_type":"article","facts":'
                            '[{"claim":"甲","evidence":"依据甲","evidence":"依据乙"}]}}')

    def test_nonfinite_and_overflow_blocked(self):
        for number in ('NaN', 'Infinity', '-Infinity', '1e9999', '-1e9999'):
            with self.subTest(number=number):
                self.assert_invalid('{"content":{"content_type":"article","extra":[' + number + ']}}')

    def test_legacy_empty_and_nonobject_diagnostics(self):
        for raw in (None, ''):
            self.assertEqual(self.read(raw).payload, {})
        for raw, expected in (('[]', []), ('null', None), ('42', 42), ('"text"', 'text')):
            self.assertEqual(self.read(raw).payload, {'_value': expected})
        self.assert_invalid('{')

    def test_decoder_recursion_error_keeps_diagnostic(self):
        # Recursion limits differ across Python JSON implementations; inject the error.
        with patch('ttauto.queue.models.json.loads', side_effect=RecursionError('fixture')):
            self.assert_invalid('{"content":{"content_type":"article"}}')


if __name__ == '__main__':
    unittest.main()
