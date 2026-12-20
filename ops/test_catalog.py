import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from ttauto.media.catalog import classify_image, search_images


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.records = {}
        self.refused = set()
        self.checked = []
        policy = ModuleType("content_quality.license_policy")
        def check(record, **kwargs):
            self.checked.append((record.asset_id, kwargs))
            return SimpleNamespace(ok=record.asset_id not in self.refused)
        policy.structured_publish_candidate = check
        clock = ModuleType("ttauto.timeutil")
        clock.today = lambda tz: "test-day"
        p = patch.dict(sys.modules, {"content_quality.license_policy": policy, "ttauto.timeutil": clock})
        p.start()
        self.addCleanup(p.stop)
        self.service = SimpleNamespace(timezone="Asia/Shanghai", registry=SimpleNamespace(
            get=self.records.get, available_license_columns=lambda: {"license_type"}))

    def add(self, aid, tags=None, category="旅行", trend="target", **changes):
        values = dict(asset_id=aid, trend_id=trend, media_type="image", rights_status="licensed",
                      sha256="a" * 64, license_document_sha256="b" * 64, verification_status="VERIFIED",
                      publish_candidate=True, portrait_rights_status="none_applicable", usage_restrictions="")
        values.update(changes)
        self.records[aid] = SimpleNamespace(**values)
        return classify_image(self.service, aid, category, tags or ["海边"], reviewed=True)

    def search(self, entries, tags=None, **kwargs):
        return search_images(self.service, entries, "旅行", tags or ["海边"], "target", **kwargs)

    def test_classification_requires_review(self):
        self.add("a")
        with self.assertRaisesRegex(ValueError, "explicit label review"):
            classify_image(self.service, "a", "旅行", ["海边"])

    def test_exact_tag_and_category(self):
        a = self.add("a")
        b = self.add("b", ["海边酒店"])
        c = self.add("c", category="餐饮")
        self.assertEqual([x["asset_id"] for x in self.search([a,b,c])["candidates"]], ["a"])

    def test_normalized_labels(self):
        a = self.add("a", [" ＢＥＡＣＨ ", "beach"])
        self.assertEqual(a["keywords"], ["beach"])
        self.assertEqual(self.search([a], ["BEACH"])["matched_count"], 1)

    def test_rank_and_cross_topic_review(self):
        a = self.add("a", ["海边"], trend="other")
        b = self.add("b", ["海边", "步道"])
        c = self.add("c")
        result = self.search([a,c,b], ["海边", "步道"])
        self.assertEqual([x["asset_id"] for x in result["candidates"]], ["b","c","a"])
        self.assertTrue(result["candidates"][-1]["cross_topic_review_required"])
        self.assertFalse(result["publish_authorized"])
        self.assertFalse(result["zero_acquisition_price_verified"])

    def test_record_changed(self):
        a = self.add("a")
        self.records["a"].usage_restrictions = "new restriction"
        r = self.search([a])
        self.assertEqual(r["candidates"], [])
        self.assertEqual(r["rejected"][0]["reason"], "record_missing_or_changed")

    def test_missing_record(self):
        a = self.add("a")
        del self.records["a"]
        self.assertEqual(self.search([a])["rejected"][0]["reason"], "record_missing_or_changed")

    def test_policy_rechecked(self):
        a = self.add("a")
        self.refused.add("a")
        self.assertEqual(self.search([a])["rejected"][0]["reason"], "local_eligibility_failed")
        self.assertEqual(len(self.checked), 2)
        self.assertTrue(self.checked[-1][1]["verify_files"])

    def test_not_eligible(self):
        for fields in ({"rights_status":"unknown"}, {"verification_status":"DEFERRED"},
                       {"media_type":"video"}, {"portrait_rights_status":"unknown"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.add("a", **fields)

    def test_duplicate_catalog_entry(self):
        a = self.add("a")
        with self.assertRaises(ValueError):
            self.search([a,a])

    def test_result_bound_and_invalid_limit(self):
        entries = [self.add(str(i)) for i in range(3)]
        self.assertEqual(len(self.search(entries, limit=1)["candidates"]), 1)
        self.assertEqual(self.search(entries, limit=1)["matched_count"], 3)
        with self.assertRaises(ValueError):
            self.search(entries, limit=True)

    def test_invalid_labels(self):
        for tags in ([], [" "], ["x" * 81], "海边"):
            with self.assertRaises(ValueError):
                self.search([], tags) if tags else search_images(self.service, [], "旅行", tags, "target")

    def test_verifier_exception_aborts(self):
        a = self.add("a")
        def fail(*args, **kwargs):
            raise OSError("unavailable")
        sys.modules["content_quality.license_policy"].structured_publish_candidate = fail
        with self.assertRaises(OSError):
            self.search([a])


if __name__ == "__main__":
    unittest.main()
