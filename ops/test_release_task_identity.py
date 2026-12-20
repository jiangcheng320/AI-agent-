"""Check the release entry's stored draft binding using a real temporary SQLite row."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from content_quality.release_gate import ReleaseGate, _DictDraft
from ttauto.queue.store import TaskQueue


class ReadOnlyTaskStore:
    get_task = TaskQueue.get_task

    def __init__(self, conn):
        self.conn = conn


class StopAtMedia:
    """Intentional boundary: never progress beyond the draft identity checks."""
    def __init__(self):
        self.calls = []

    def list_by_trend(self, key):
        self.calls.append(key)
        raise RuntimeError('fixture stops at media lookup')


class ReleaseTaskIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = sqlite3.connect(Path(tmp.name) / 'queue.db')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('CREATE TABLE tasks(task_id TEXT PRIMARY KEY, task_type TEXT, '
                          'dedup_key TEXT, status TEXT, content_type TEXT, payload_json TEXT)')
        self.content = {'content_type': 'article', 'title': '公交信息', 'body': '公交站设有座椅。',
                        'tags': ['交通'], 'facts': [{'claim': '座椅', 'evidence': '夹具'}]}
        self.write(self.content)
        self.media = StopAtMedia()
        self.gate = ReleaseGate(None, task_queue=ReadOnlyTaskStore(self.conn), media_registry=self.media)

    def write(self, content, status='READY', declared='article', raw=None):
        if raw is None:
            raw = json.dumps({'content': content}, ensure_ascii=False)
        self.conn.execute('INSERT OR REPLACE INTO tasks VALUES (?,?,?,?,?,?)',
                          ('work-1', 'news', 'dedup-1', status, declared, raw))
        self.conn.commit()

    def check(self, expected, draft=None, tid='work-1'):
        result = self.gate.check_by_task_id(tid, draft=draft)
        self.assertFalse(result.ok)
        self.assertIn(expected, [c.name for c in result.checks if not c.ok])
        if expected != 'MEDIA_STORE_ERROR':
            self.assertEqual(self.media.calls, [])
        return result

    def test_stored_draft_without_override_reaches_media(self):
        self.check('MEDIA_STORE_ERROR')
        self.assertEqual(self.media.calls, ['work-1'])

    def test_matching_override_reaches_media(self):
        self.check('MEDIA_STORE_ERROR', _DictDraft(self.content))
        self.assertEqual(self.media.calls, ['work-1'])

    def test_old_draft_cannot_override_changed_stored_body(self):
        old = _DictDraft(self.content)
        self.write(dict(self.content, body='改过的队列正文。'))
        self.check('DRAFT_STORE_MISMATCH', old)

    def test_different_fact_evidence_cannot_override_store(self):
        forged = _DictDraft(dict(self.content, facts=[{'claim': '座椅', 'evidence': '其他依据'}]))
        self.check('DRAFT_STORE_MISMATCH', forged)

    def test_invalid_stored_hash_input_is_blocked(self):
        self.write(dict(self.content, tags=123))
        self.check('DRAFT_STORE_INVALID', _DictDraft(self.content))
        self.check('DRAFT_STORE_INVALID')

    def test_stored_draft_aggregates_full_review_text(self):
        data = dict(self.content, opening='导语', summary='摘要', video_caption='配文',
                    subheadings=[{'heading': '小标题', 'points': ['要点']}],
                    shots=[{'shot': '画面', 'narration': '解说'}], subtitles=['字幕'])
        self.write(data)
        stored = _DictDraft(ReadOnlyTaskStore(self.conn).get_task('work-1').payload['content'])
        self.assertEqual(stored.text_for_review().split('\n'),
                         ['公交信息', '导语', '摘要', '公交站设有座椅。', '配文', '交通',
                          '小标题', '要点', '座椅', '夹具', '画面', '解说', '字幕'])

    def test_stored_video_remains_held(self):
        self.write(dict(self.content, content_type='video'), declared='video')
        self.check('VIDEO_FINAL_REVIEW_UNAVAILABLE', _DictDraft(self.content))

    def test_invalid_payload_remains_held(self):
        self.write(None, raw='{')
        self.check('CONTENT_TYPE_UNVERIFIED', _DictDraft(self.content))

    def test_missing_task_and_invalid_status_remain_blocked(self):
        self.check('TASK_NOT_FOUND', tid='missing')
        self.write(self.content, status='invalid-state')
        self.check('TASK_STORE_ERROR')


if __name__ == '__main__':
    unittest.main()
