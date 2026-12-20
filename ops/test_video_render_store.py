import json
import sqlite3
import shutil
import subprocess
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import test_video_receipt
from ttauto.media.video_order import make_video_order, render_video_order
from ttauto.queue.video_render import record_video_render
from ttauto.media.video_receipt import save_video_receipt, recover_video_receipt


class QueueFixture:
    timezone = "Asia/Shanghai"

    def __init__(self, path):
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.executescript('''CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, task_type TEXT NOT NULL, source TEXT, source_url TEXT,
            trend_id TEXT, title TEXT, content_type TEXT, dedup_key TEXT NOT NULL, status TEXT NOT NULL,
            payload_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, claimed_at TEXT, claimed_by TEXT
        );''')
        self.writes = 0

    @contextmanager
    def _tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()
            self.writes += 1

    def _now(self):
        return "2026-12-16T00:01:00+08:00"


class StoreTests(unittest.TestCase):
    def setUp(self):
        f = test_video_receipt.ReceiptTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.queue = QueueFixture(f.root / "queue.sqlite")
        self.addCleanup(self.queue.conn.close)
        self.draft = {"content_type": "video", "shots": [{"shot": "scene", "narration": "测试"}]}
        self.review = {"status": "DONE", "completed": True, "decision": "PASS", "sha256": "a" * 64}
        self.order = make_video_order("task", "topic", self.draft, self.review, [f.fixture.record], review_hash="a" * 64)
        self.payload = {"content": self.draft, "review": self.review, "quality_check": {"ok": True},
                        "video_work_order": self.order, "video_render": {"status": "NOT_RENDERED", "publish_authorized": False},
                        "news": {"body": "preserve original"}, "rights_check": {"ok": False}}
        self.queue.conn.execute("INSERT INTO tasks(task_id,task_type,trend_id,content_type,dedup_key,status,payload_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                                ("task", "topic", "topic", "video", "dedup", "QUALITY_PASSED", json.dumps(self.payload), "old", "old"))
        save_video_receipt(self.order, f.result, work_dir=f.work, output_mp4=f.out)

    def record(self):
        return record_video_render(self.queue, "task", work_dir=self.f.work, output_mp4=self.f.out, registry=self.f.fixture.registry)

    def row(self):
        return self.queue.conn.execute("SELECT status,payload_json,updated_at FROM tasks WHERE task_id='task'").fetchone()

    def test_record_and_repeat_no_promotion(self):
        result = self.record()
        status, payload, stamp = self.row()
        self.assertEqual(status, "QUALITY_PASSED")
        updated = json.loads(payload)
        self.assertEqual(updated["video_render"], result)
        self.assertFalse(result["publish_authorized"])
        self.assertTrue(result["final_review_required"])
        self.assertEqual(updated["news"], self.payload["news"])
        self.assertEqual(updated["rights_check"], {"ok": False})
        self.assertEqual(self.record(), result)
        self.assertEqual(self.row(), (status, payload, stamp))

    def test_persist_after_reopen(self):
        result = self.record()
        other = sqlite3.connect(self.f.root / "queue.sqlite")
        try:
            self.assertEqual(json.loads(other.execute("SELECT payload_json FROM tasks").fetchone()[0])["video_render"], result)
        finally:
            other.close()

    def test_status_or_claim_refused(self):
        for sql in ("UPDATE tasks SET status='READY'", "UPDATE tasks SET status='QUALITY_PASSED',claimed_by='worker'", "UPDATE tasks SET claimed_by=NULL,claimed_at='now'"):
            self.queue.conn.execute(sql)
            before = self.row()
            with self.assertRaises(ValueError):
                self.record()
            self.assertEqual(self.row(), before)

    def test_stale_draft_refused(self):
        self.draft["shots"][0]["narration"] = "changed"
        self.queue.conn.execute("UPDATE tasks SET payload_json=?", (json.dumps(self.payload),))
        before = self.row()
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.record()
        self.assertEqual(self.row(), before)

    def test_receipt_missing_or_changed(self):
        self.f.out.write_bytes(b"changed")
        before = self.row()
        with self.assertRaises(ValueError):
            self.record()
        self.assertEqual(self.row(), before)

    def test_conflicting_record_refused(self):
        self.payload["video_render"] = {"status": "BLOCKED", "publish_authorized": False}
        self.queue.conn.execute("UPDATE tasks SET payload_json=?", (json.dumps(self.payload),))
        before = self.row()
        with self.assertRaisesRegex(ValueError, "already exists or is blocked"):
            self.record()
        self.assertEqual(self.row(), before)

    def test_race_detected_without_overwrite(self):
        def changed(*args, **kwargs):
            receipt = recover_video_receipt(*args, **kwargs)
            self.payload["news"]["body"] = "newer"
            self.queue.conn.execute("UPDATE tasks SET payload_json=?", (json.dumps(self.payload),))
            return receipt
        with patch("ttauto.queue.video_render.recover_video_receipt", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "task changed"):
                self.record()
        self.assertEqual(json.loads(self.row()[1])["news"]["body"], "newer")
        self.assertEqual(json.loads(self.row()[1])["video_render"]["status"], "NOT_RENDERED")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local tools required")
    def test_actual_render_then_record(self):
        from ttauto.media.producer import LocalAudioSpeechSource
        from test_video_binding import digest
        fixture = self.f.fixture
        fixture.clip.unlink()
        voice = self.f.root / "voice.wav"
        def ff(*args):
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=30)
        ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15", "-t", "3", "-c:v", "libx264", str(fixture.clip))
        ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "2", str(voice))
        fixture.record.sha256 = digest(fixture.clip)
        out, work = self.f.root / "actual.mp4", self.f.root / "actual_work"
        rendered = render_video_order(self.order, task_id="task", trend_id="topic", draft=self.draft,
                                      review=self.review, candidates=[fixture.record], review_hash="a" * 64,
                                      registry=fixture.registry, asset_ids=["a"], speech_source=LocalAudioSpeechSource(voice),
                                      clip_reviewed=True, audio_reviewed=True, output_mp4=out, work_dir=work,
                                      width=320, height=240, fps=15)
        record = record_video_render(self.queue, "task", work_dir=work, output_mp4=out, registry=fixture.registry)
        self.assertEqual(record["receipt"], rendered["receipt"])
        self.assertEqual(self.row()[0], "QUALITY_PASSED")
        self.assertFalse(record["publish_authorized"])
        self.assertTrue(out.is_file())

    def test_review_revoked(self):
        self.review["decision"] = "REJECT"
        self.queue.conn.execute("UPDATE tasks SET payload_json=?", (json.dumps(self.payload),))
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.record()


if __name__ == "__main__":
    unittest.main()
