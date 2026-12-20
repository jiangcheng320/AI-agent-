"""Real local policy and producer with synthetic registered-video fixtures."""
import array
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from content_quality.license_policy import LICENSE_FIELDS
from ttauto.media.output_audio_guard import pcm_report
from ttauto.media.producer import LocalAudioSpeechSource, ProducerError, QualityFailedError, produce_video
from ttauto.media.video_binding import bind_video_clips


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class QuietTests(unittest.TestCase):
    def pcm(self, pattern):
        return b"".join(array.array("h", [1000, -1000] * 4000 if loud else [0] * 8000).tobytes() for loud in pattern)

    def test_short_pause_allowed(self):
        result = pcm_report(self.pcm([1, 0, 1]), 3, 0.25)
        self.assertAlmostEqual(result["longest_quiet_seconds"], 1)
        self.assertAlmostEqual(result["quiet_ratio"], 1 / 3, places=3)

    def test_long_pause_rejected(self):
        with self.assertRaisesRegex(ValueError, "excessive local quiet"):
            pcm_report(self.pcm([1, 0, 0, 1]), 4, 0.25)

    def test_many_short_pauses_rejected(self):
        with self.assertRaisesRegex(ValueError, "excessive local quiet"):
            pcm_report((self.pcm([0]) + self.pcm([1])[:8000]) * 6, 9, 0.25)


class BindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.clip = self.root / "clip.mp4"
        self.clip.write_bytes(b"synthetic video bytes for license tests")
        self.doc = self.root / "license.txt"
        self.doc.write_bytes(b"Synthetic test permission only")
        self.record = SimpleNamespace(asset_id="a", trend_id="topic", source_url="https://example.invalid/clip",
            media_type="video", local_path=str(self.clip), sha256=digest(self.clip), download_status="DOWNLOADED",
            verification_status="VERIFIED", publish_candidate=True, rights_status="licensed", license_evidence="synthetic",
            usage_restrictions="", rights_holder="test", license_type="non_exclusive", license_source="platform_terms",
            license_document_path=str(self.doc), license_document_sha256=digest(self.doc), license_valid_from="2025-01-01",
            license_valid_until="perpetual", license_territory="cn", allowed_uses=json.dumps(["editorial", "commercial", "adapt"]),
            attribution_required=0, attribution_text="", portrait_rights_status="none_applicable")
        self.registry = SimpleNamespace(get=lambda aid: self.record if aid == "a" else None,
                                        available_license_columns=lambda: LICENSE_FIELDS)

    def bind(self, ids=("a",), topic="topic", reviewed=True):
        return bind_video_clips(self.registry, ids, topic, timezone="Asia/Shanghai", reviewed=reviewed)

    def test_real_policy_valid_binding(self):
        binding = self.bind()[0]
        self.assertEqual(binding["path"], str(self.clip))
        self.assertEqual(binding["sha256"], digest(self.clip))
        self.assertEqual(len(binding["license_snapshot_sha256"]), 64)

    def test_topic_and_explicit_review(self):
        for kwargs in ({"topic": "other"}, {"reviewed": False}, {"ids": ["a", "a"]}, {"ids": ["missing"]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.bind(**kwargs)

    def test_restrictions_credit_portrait_and_deferred(self):
        for key, value in (("attribution_required", 1), ("usage_restrictions", "only personal"),
                           ("portrait_rights_status", "unknown"), ("verification_status", "DEFERRED")):
            original = getattr(self.record, key)
            setattr(self.record, key, value)
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.bind()
            setattr(self.record, key, original)

    def test_tampered_clip_and_evidence(self):
        self.clip.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            self.bind()
        self.record.sha256 = digest(self.clip)
        self.doc.write_bytes(b"changed evidence")
        with self.assertRaisesRegex(ValueError, "EVIDENCE_TAMPERED"):
            self.bind()

    def test_snapshot_changes_with_license_record(self):
        before = self.bind()
        self.record.license_evidence = "new declaration"
        self.assertNotEqual(before, self.bind())

    def test_raw_path_rejected_before_speech(self):
        with patch.object(LocalAudioSpeechSource, "render") as render:
            with self.assertRaisesRegex(ProducerError, "raw clip paths forbidden"):
                produce_video("测试", self.root / "out.mp4", work_dir=self.root / "work",
                              speech_source=LocalAudioSpeechSource(self.clip), clips=[self.clip])
            render.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local tools required")
    def test_real_partial_silence_rejected(self):
        voice = self.root / "voice.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=16000:duration=5", "-af",
                        "volume=0:enable='between(t,1,4)'", str(voice)],
                       check=True, capture_output=True, timeout=30)
        with self.assertRaisesRegex(QualityFailedError, "excessive local quiet"):
            produce_video("测试素材", self.root / "out.mp4", work_dir=self.root / "work",
                          speech_source=LocalAudioSpeechSource(voice), diagnostic_only=True,
                          width=320, height=240, fps=15)
        self.assertFalse((self.root / "out.mp4").exists())
        self.assertFalse((self.root / "out.jpg").exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local tools required")
    def test_real_bound_draft_and_recheck(self):
        self.clip.unlink()
        voice = self.root / "voice.wav"
        def ff(*args):
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=30)
        ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15", "-t", "3", "-c:v", "libx264", str(self.clip))
        ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "2", str(voice))
        self.record.sha256 = digest(self.clip)
        options = dict(speech_source=LocalAudioSpeechSource(voice), clip_registry=self.registry,
                       clip_asset_ids=["a"], trend_id="topic", clip_reviewed=True, width=320, height=240, fps=15)
        result = produce_video("测试素材", self.root / "out.mp4", work_dir=self.root / "work", **options)
        self.assertTrue(result.ok)
        self.assertEqual(result.clip_bindings, self.bind())
        self.assertFalse(result.to_dict()["publish_authorized"])
        from ttauto.media.video_binding import bind_video_clips as actual_bind
        count = 0
        def change(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                self.record.license_evidence = "changed before export"
            return actual_bind(*args, **kwargs)
        with patch("ttauto.media.producer.bind_video_clips", side_effect=change):
            with self.assertRaisesRegex(QualityFailedError, "binding changed"):
                produce_video("测试素材", self.root / "out2.mp4", work_dir=self.root / "work2", **options)
        self.assertFalse((self.root / "out2.mp4").exists())
        self.assertFalse((self.root / "out2.jpg").exists())


if __name__ == "__main__":
    unittest.main()
