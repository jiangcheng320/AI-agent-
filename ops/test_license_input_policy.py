"""Exercise the actual structured policy and local file hashing, not a policy mock."""
from datetime import date
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from PIL import Image
from content_quality.license_policy import LICENSE_FIELDS, structured_publish_candidate
from ttauto.media.catalog import classify_image, search_images


class LicensePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.image, self.doc = root / "image.png", root / "license.txt"
        Image.new("RGB", (640, 400), (60, 120, 180)).save(self.image)
        self.doc.write_bytes(b"Synthetic fixture, not an actual license")
        self.asset = dict(asset_id="a", trend_id="topic", media_type="image",
            local_path=str(self.image), sha256=hashlib.sha256(self.image.read_bytes()).hexdigest(),
            download_status="DOWNLOADED", verification_status="VERIFIED", rights_status="licensed",
            license_evidence="synthetic fixture", usage_restrictions="", rights_holder="test",
            license_type="cc_by", license_source="platform_terms",
            license_document_path=str(self.doc), license_document_sha256=hashlib.sha256(self.doc.read_bytes()).hexdigest(),
            license_valid_from="2025-01-01", license_valid_until="perpetual", license_territory="cn",
            allowed_uses=json.dumps(["editorial", "commercial", "adapt"]), attribution_required=1,
            attribution_text="test credit", portrait_rights_status="none_applicable")

    def check(self, **changes):
        return structured_publish_candidate(dict(self.asset, **changes), columns=LICENSE_FIELDS,
                                            today=date(2026, 12, 16), verify_files=True)

    def refused(self, code, **changes):
        v = self.check(**changes)
        self.assertFalse(v.ok)
        self.assertIn(code, v.codes)

    def test_valid_license(self):
        self.assertTrue(self.check().ok)

    def test_exact_attribution_values(self):
        for flag in (0, "0", 1, "1"):
            with self.subTest(flag=flag):
                self.assertTrue(self.check(attribution_required=flag).ok)

    def test_invalid_attribution_values(self):
        for flag in (2, -1, 0.5, 1.5, 0.0, 1.0, True, False, "2", " 0", "00", None, [], float("inf")):
            with self.subTest(flag=flag):
                self.refused("IMG_LICENSE_ATTRIBUTION_UNKNOWN", attribution_required=flag)

    def test_required_attribution_must_be_text(self):
        for value in ("", "  ", None, 123, ["credit"]):
            with self.subTest(value=value):
                self.refused("IMG_LICENSE_ATTRIBUTION_MISSING", attribution_text=value)

    def test_explicit_no_attribution(self):
        self.assertTrue(self.check(attribution_required=0, attribution_text="").ok)

    def test_invalid_allowed_use_elements(self):
        for item in (None, 1, False, {}, [], "", "  "):
            with self.subTest(item=item):
                self.refused("IMG_LICENSE_ALLOWED_USES_MISSING", allowed_uses=json.dumps(["editorial", "commercial", "adapt", item]))

    def test_allowed_uses_normalization(self):
        self.assertTrue(self.check(allowed_uses='[" Editorial ", "COMMERCIAL", "Adapt"]').ok)

    def test_no_commercial_or_adaptation_rights(self):
        self.refused("IMG_LICENSE_COMMERCIAL_NOT_ALLOWED", allowed_uses='["editorial", "adapt"]')
        self.refused("IMG_LICENSE_ADAPTATION_NOT_ALLOWED", allowed_uses='["editorial", "commercial"]')

    def test_expiry(self):
        self.refused("IMG_LICENSE_EXPIRED", license_valid_until="2026-12-15")
        self.refused("IMG_LICENSE_NOT_YET_VALID", license_valid_from="2026-12-17")

    def test_license_tamper(self):
        self.doc.write_bytes(b"different document")
        self.refused("IMG_LICENSE_EVIDENCE_TAMPERED")

    def test_image_tamper(self):
        Image.new("RGB", (640, 400), (180, 120, 60)).save(self.image)
        self.refused("IMG_LICENSE_HASH_MISMATCH")

    def test_catalog_with_real_policy_and_sqlite_fixture(self):
        # This small adapter is only a test fixture, not the application's MediaRegistry.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE assets (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("INSERT INTO assets VALUES (?, ?)", ("a", json.dumps(self.asset)))
        def get(aid):
            row = db.execute("SELECT data FROM assets WHERE id=?", (aid,)).fetchone()
            return SimpleNamespace(**json.loads(row[0]), publish_candidate=True) if row else None
        service = SimpleNamespace(timezone="Asia/Shanghai", registry=SimpleNamespace(
            get=get, available_license_columns=lambda: LICENSE_FIELDS))
        label = classify_image(service, "a", "旅行", ["步道"], reviewed=True)
        self.assertEqual(search_images(service, [label], "旅行", ["步道"], "topic")["matched_count"], 1)
        self.doc.write_bytes(b"tampered license")
        result = search_images(service, [label], "旅行", ["步道"], "topic")
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["rejected"][0]["reason"], "local_eligibility_failed")
        self.assertFalse(result["publish_authorized"])


if __name__ == "__main__":
    unittest.main()
