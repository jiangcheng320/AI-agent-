import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

import test_video_render_store
from ttauto.media.producer import LocalAudioSpeechSource
from ttauto.media.video_order import render_video_order
from ttauto.queue.video_render import record_video_render
from ttauto.queue.video_technical_review import record_technical_review, inspect_artifacts


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local tools required")
class TechnicalReviewTests(unittest.TestCase):
    def setUp(self):
        f = test_video_render_store.StoreTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.fixture = f.f.fixture
        self.fixture.clip.unlink()
        voice = f.f.root / "real_voice.wav"
        def ff(*args):
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=30)
        ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15", "-t", "3", "-c:v", "libx264", str(self.fixture.clip))
        ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "2", str(voice))
        from test_video_binding import digest
        self.fixture.record.sha256 = digest(self.fixture.clip)
        self.out, self.work = f.f.root / "actual.mp4", f.f.root / "actual_work"
        result = render_video_order(f.order, task_id="task", trend_id="topic", draft=f.draft,
                                    review=f.review, candidates=[self.fixture.record], review_hash="a" * 64,
                                    registry=self.fixture.registry, asset_ids=["a"], speech_source=LocalAudioSpeechSource(voice),
                                    clip_reviewed=True, audio_reviewed=True, output_mp4=self.out, work_dir=self.work,
                                    width=320, height=240, fps=15)
        self.receipt = result["receipt"]
        self.opts = dict(work_dir=self.work, output_mp4=self.out, registry=self.fixture.registry)

    def register(self):
        return record_video_render(self.f.queue, "task", **self.opts)

    def review(self):
        return record_technical_review(self.f.queue, "task", **self.opts)

    def test_actual_recheck_and_idempotent_record(self):
        self.register()
        evidence = self.review()
        self.assertEqual(evidence["status"], "TECHNICAL_CHECKS_PASSED")
        self.assertFalse(evidence["semantic_review_verified"])
        self.assertFalse(evidence["publish_authorized"])
        self.assertEqual(evidence["receipt_sha256"], self.receipt["receipt_sha256"])
        row = self.f.row()
        self.assertEqual(row[0], "QUALITY_PASSED")
        self.assertEqual(json.loads(row[1])["video_technical_review"], evidence)
        self.assertEqual(self.review(), evidence)
        self.assertEqual(self.f.row(), row)

    def test_missing_registration(self):
        with self.assertRaisesRegex(ValueError, "registered render"):
            self.review()

    def test_changed_output(self):
        self.register()
        self.out.write_bytes(b"changed")
        before = self.f.row()
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            self.review()
        self.assertEqual(self.f.row(), before)

    def test_subtitle_not_matching_script(self):
        self.register()
        order = dict(self.f.order, script="不同口播")
        with self.assertRaisesRegex(ValueError, "subtitle differs"):
            inspect_artifacts(order, self.receipt, timezone=self.f.queue.timezone)

    def test_changed_task_during_review(self):
        self.register()
        def changed(*args, **kwargs):
            result = inspect_artifacts(*args, **kwargs)
            data = json.loads(self.f.row()[1])
            data["news"]["body"] = "newer"
            self.f.queue.conn.execute("UPDATE tasks SET payload_json=?", (json.dumps(data),))
            return result
        with patch("ttauto.queue.video_technical_review.inspect_artifacts", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "task changed"):
                self.review()
        data = json.loads(self.f.row()[1])
        self.assertNotIn("video_technical_review", data)
        self.assertEqual(data["news"]["body"], "newer")


if __name__ == "__main__":
    unittest.main()
