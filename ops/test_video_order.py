import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ttauto.media.video_order import make_video_order, render_video_order


class VideoOrderTests(unittest.TestCase):
    def setUp(self):
        self.hash = "a" * 64
        self.draft = {"content_type": "video", "body": "not the narration", "shots": [
            {"shot": "wide shot", "narration": "第一段"}, {"shot": "close shot", "narration": "第二段"}]}
        self.review = dict(status="DONE", completed=True, decision="PASS", sha256=self.hash)
        self.candidates = [SimpleNamespace(asset_id="a", trend_id="topic", media_type="video",
                                           verification_status="VERIFIED", publish_candidate=True)]

    def order(self):
        return make_video_order("task", "topic", self.draft, self.review, self.candidates, review_hash=self.hash)

    def options(self):
        return dict(task_id="task", trend_id="topic", draft=self.draft, review=self.review,
                    candidates=self.candidates, review_hash=self.hash, registry=object(), asset_ids=["a"],
                    speech_source=object(), clip_reviewed=True, audio_reviewed=True,
                    output_mp4="unused.mp4", work_dir="unused")

    def test_reviewed_shot_order_and_non_authority(self):
        order = self.order()
        self.assertEqual(order["script"], "第一段 第二段")
        self.assertEqual(order["suggested_asset_ids"], ["a"])
        self.assertFalse(order["publish_authorized"])
        self.assertEqual(order, self.order())

    def test_review_must_match_and_complete(self):
        for key, value in (("sha256", "b" * 64), ("completed", 1), ("decision", "REVISE")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                make_video_order("task", "topic", self.draft, dict(self.review, **{key: value}), self.candidates, review_hash=self.hash)

    def test_invalid_shot_no_body_fallback(self):
        self.draft["shots"][0]["narration"] = ""
        with self.assertRaises(ValueError):
            self.order()

    def test_suggestions_only_same_topic_verified_video(self):
        for key, val in (("trend_id", "other"), ("media_type", "image"), ("verification_status", "DEFERRED"), ("publish_candidate", False)):
            fields = vars(self.candidates[0]).copy()
            fields.update(asset_id=key)
            fields[key] = val
            self.candidates.append(SimpleNamespace(**fields))
        self.assertEqual(self.order()["suggested_asset_ids"], ["a"])

    def test_stale_order_rejected(self):
        order = self.order()
        self.draft["shots"][0]["narration"] = "修改后的文案"
        with patch("ttauto.media.producer.produce_video") as render:
            with self.assertRaisesRegex(ValueError, "stale"):
                render_video_order(order, **self.options())
            render.assert_not_called()

    def test_review_and_selection_required(self):
        order = self.order()
        for changes in ({"audio_reviewed": False}, {"clip_reviewed": False}, {"asset_ids": ["b"]}, {"asset_ids": ["a", "a"]}):
            with self.subTest(changes=changes), patch("ttauto.media.producer.produce_video") as render:
                with self.assertRaises(ValueError):
                    render_video_order(order, **dict(self.options(), **changes))
                render.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local tools required")
    def test_real_order_to_render(self):
        from test_video_binding import BindingTests, digest
        from ttauto.media.producer import LocalAudioSpeechSource
        fixture = BindingTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.clip.unlink()
        voice = fixture.root / "voice.wav"
        def ff(*args):
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=30)
        ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15", "-t", "3", "-c:v", "libx264", str(fixture.clip))
        ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "2", str(voice))
        fixture.record.sha256 = digest(fixture.clip)
        self.candidates = [fixture.record]
        out = fixture.root / "out.mp4"
        options = dict(self.options(), registry=fixture.registry, speech_source=LocalAudioSpeechSource(voice),
                       output_mp4=out, work_dir=fixture.root / "work", width=320, height=240, fps=15)
        result = render_video_order(self.order(), **options)
        self.assertEqual(result["status"], "RENDERED_PENDING_FINAL_REVIEW")
        self.assertFalse(result["publish_authorized"])
        self.assertTrue(out.is_file())
        self.assertEqual(result["result"]["clip_bindings"][0]["asset_id"], "a")
        from ttauto.media.video_receipt import recover_video_receipt
        recovered = recover_video_receipt(self.order(), work_dir=options["work_dir"],
                                          output_mp4=out, registry=fixture.registry)
        self.assertEqual(recovered, result["receipt"])


if __name__ == "__main__":
    unittest.main()
