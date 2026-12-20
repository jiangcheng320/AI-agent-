import json
import unittest
from pathlib import Path

import test_video_binding
from ttauto.media.video_binding import bind_video_clips
from ttauto.media.video_receipt import save_video_receipt, recover_video_receipt, RECEIPT_NAME


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        fixture = test_video_binding.BindingTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.root = fixture.root
        self.work = self.root / "work"
        self.work.mkdir()
        self.out = self.root / "draft.mp4"
        self.order = {"task_id": "task", "trend_id": "topic", "order_sha256": "a" * 64,
                      "suggested_asset_ids": ["a"]}
        self.result = {"ok": True, "diagnostic_only": False, "publish_authorized": False,
                       "clip_bindings": bind_video_clips(fixture.registry, ["a"], "topic", timezone="Asia/Shanghai", reviewed=True)}
        for key, path in (("video_path", self.out), ("cover_path", self.out.with_suffix(".jpg")),
                          ("subtitle_path", self.work / "subs.srt"), ("audio_path", self.work / "speech.wav")):
            path.write_bytes(key.encode())
            self.result[key] = str(path)

    def save(self):
        return save_video_receipt(self.order, self.result, work_dir=self.work, output_mp4=self.out)

    def recover(self):
        return recover_video_receipt(self.order, work_dir=self.work, output_mp4=self.out, registry=self.fixture.registry)

    def test_read_only_roundtrip(self):
        receipt = self.save()
        self.assertEqual(self.recover(), receipt)
        self.assertFalse(receipt["publish_authorized"])
        self.assertEqual(self.recover(), receipt)

    def test_no_replace(self):
        self.save()
        path = self.work / RECEIPT_NAME
        original = path.read_bytes()
        with self.assertRaises(FileExistsError):
            self.save()
        self.assertEqual(path.read_bytes(), original)

    def test_changed_artifact(self):
        self.save()
        self.out.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            self.recover()

    def test_missing_artifact(self):
        self.save()
        self.out.unlink()
        with self.assertRaises(ValueError):
            self.recover()

    def test_changed_license(self):
        self.save()
        self.fixture.record.license_evidence = "changed"
        with self.assertRaisesRegex(ValueError, "binding changed"):
            self.recover()

    def test_changed_order(self):
        self.save()
        self.order["order_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.recover()

    def test_tampered_receipt(self):
        self.save()
        path = self.work / RECEIPT_NAME
        data = json.loads(path.read_bytes())
        data["publish_authorized"] = True
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            self.recover()

    def test_diagnostic_cannot_save(self):
        self.result["diagnostic_only"] = True
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse((self.work / RECEIPT_NAME).exists())


if __name__ == "__main__":
    unittest.main()
