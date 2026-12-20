"""Catalog snapshot regressions; isolated records and policy adapter."""
import hashlib
import json
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from ttauto.media.catalog import _FIELDS, classify_image, search_images


class CatalogHistoryTests(unittest.TestCase):
    def setUp(self):
        self.record = SimpleNamespace(asset_id="a", trend_id="topic", media_type="image",
            rights_status="licensed", verification_status="VERIFIED", publish_candidate=True,
            sha256="a" * 64, license_document_sha256="b" * 64,
            portrait_rights_status="none_applicable", usage_restrictions="", payload={},
            created_at="2026-12-17T18:00:00+08:00", attribution_text="original")
        self.service = SimpleNamespace(timezone="Asia/Shanghai", registry=SimpleNamespace(
            get=lambda aid: self.record, available_license_columns=lambda: set()))
        policy = ModuleType("content_quality.license_policy")
        policy.structured_publish_candidate = lambda *a, **kw: SimpleNamespace(ok=True)
        clock = ModuleType("ttauto.timeutil")
        clock.today = lambda tz: "2026-12-17"
        guard = patch.dict(sys.modules, {"content_quality.license_policy": policy, "ttauto.timeutil": clock})
        guard.start()
        self.addCleanup(guard.stop)

    def label(self):
        return classify_image(self.service, "a", "旅行", ["步道"], reviewed=True)

    def search(self, label):
        result = search_images(self.service, [label], "旅行", ["步道"], "topic")
        self.assertFalse(result["publish_authorized"])
        return result

    def change(self, value, event):
        old = self.record.attribution_text
        self.record.attribution_text = value
        self.record.payload.setdefault("license_history", []).append({"event_id": event,
            "before": {"attribution_text": old}, "after": {"attribution_text": value}})

    def test_restore_does_not_resurrect_original_snapshot(self):
        label = self.label()
        self.change("changed", "1")
        self.assertEqual(self.search(label)["matched_count"], 0)
        self.change("original", "2")
        self.assertEqual(self.search(label)["rejected"][0]["reason"], "record_missing_or_changed")
        self.assertEqual(self.search(self.label())["matched_count"], 1)

    def test_unrelated_payload_does_not_invalidate(self):
        label = self.label()
        self.record.payload["unrelated"] = {"value": 1}
        self.assertEqual(self.search(label)["matched_count"], 1)

    def test_old_digest_requires_fresh_review(self):
        label = self.label()
        old = json.dumps({name: getattr(self.record, name, None) for name in _FIELDS},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        label["record_sha256"] = hashlib.sha256(old.encode("utf-8")).hexdigest()
        self.assertEqual(self.search(label)["matched_count"], 0)

    def test_history_removal_invalidates_reviewed_snapshot(self):
        self.change("changed", "1")
        label = self.label()
        self.record.payload.pop("license_history")
        self.assertEqual(self.search(label)["matched_count"], 0)

    def test_created_identity_change_invalidates(self):
        label = self.label()
        self.record.created_at = "2026-12-18T18:00:00+08:00"
        self.assertEqual(self.search(label)["matched_count"], 0)

    def test_malformed_history_fails_closed(self):
        label = self.label()
        self.record.payload["license_history"] = "invalid"
        with self.assertRaises(ValueError):
            self.search(label)
        with self.assertRaises(ValueError):
            self.label()

    def test_missing_payload_adapter_compatible(self):
        del self.record.payload
        label = self.label()
        self.assertEqual(self.search(label)["matched_count"], 1)


if __name__ == "__main__":
    unittest.main()
