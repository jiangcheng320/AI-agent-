"""SQLite boundary regression for exact attribution flags and the real policy."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from PIL import Image
from content_quality.license_policy import structured_publish_candidate
from ttauto.media.registry import LICENSE_COLUMNS, SCHEMA, MediaRegistry, MediaRegistryError


class IsolatedRegistry(MediaRegistry):
    """Use actual registry read/write methods on a disposable SQLite connection."""

    def __init__(self):
        self.test_conn = sqlite3.connect(":memory:", isolation_level=None)
        self.test_conn.row_factory = sqlite3.Row
        self.test_conn.executescript(SCHEMA)

    @property
    def conn(self):
        return self.test_conn

    def available_license_columns(self):
        return frozenset(row[1] for row in self.conn.execute("PRAGMA table_info(media_assets)")) & frozenset(LICENSE_COLUMNS)

    def _now(self):
        return "2026-12-16T00:00:00+08:00"

    def close(self):
        self.test_conn.close()


class RegistryAttributionTests(unittest.TestCase):
    def setUp(self):
        self.registry = IsolatedRegistry()
        self.addCleanup(self.registry.close)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        image, doc = Path(temp.name) / "image.png", Path(temp.name) / "license.txt"
        Image.new("RGB", (640, 400), (60, 120, 180)).save(image)
        doc.write_bytes(b"Synthetic test license, not actual rights")
        self.fields = dict(source_url="https://example.invalid/image", media_type="image", trend_id="topic",
            local_path=str(image), sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
            download_status="DOWNLOADED", verification_status="VERIFIED", rights_status="licensed",
            license_evidence="synthetic", rights_holder="test", license_type="cc_by", license_source="platform_terms",
            license_document_path=str(doc), license_document_sha256=hashlib.sha256(doc.read_bytes()).hexdigest(),
            license_valid_from="2025-01-01", license_valid_until="perpetual", license_territory="cn",
            allowed_uses=json.dumps(["editorial", "commercial", "adapt"]), attribution_text="test credit",
            portrait_rights_status="none_applicable")

    def register(self, flag):
        return self.registry.register(**self.fields, attribution_required=flag)[0]

    def check(self, record):
        return structured_publish_candidate(record, columns=LICENSE_COLUMNS, today=date(2026, 12, 16), verify_files=True)

    def test_invalid_initial_write_no_row(self):
        for flag in (True, False, 0.5, 1.5, 0.0, 1.0, 2, -1, "00", " 0", "", float("inf"), float("nan")):
            with self.subTest(flag=flag):
                with self.assertRaises(MediaRegistryError):
                    self.register(flag)
                self.assertEqual(self.registry.conn.execute("SELECT count(*) FROM media_assets").fetchone()[0], 0)

    def test_canonical_string_roundtrip(self):
        record = self.register("1")
        self.assertIs(type(record.attribution_required), int)
        self.assertEqual(self.registry.get(record.asset_id).attribution_required, 1)
        self.assertTrue(self.check(self.registry.get(record.asset_id)).ok)

    def test_unknown_initial_remains_unknown(self):
        record = self.register(None)
        self.assertIsNone(self.registry.get(record.asset_id).attribution_required)
        self.assertFalse(self.check(self.registry.get(record.asset_id)).ok)

    def test_invalid_duplicate_write_rejected(self):
        self.register(1)
        with self.assertRaises(MediaRegistryError):
            self.register(False)

    def test_invalid_upgrade_no_history_or_change(self):
        record = self.register(1)
        for flag in (False, 0.5, 2, "00", ""):
            with self.subTest(flag=flag):
                with self.assertRaises(MediaRegistryError):
                    self.registry.upgrade_license(record.asset_id, fields={"attribution_required": flag, "attribution_text": "changed"}, operator="test")
                read = self.registry.get(record.asset_id)
                self.assertEqual(read.attribution_required, 1)
                self.assertEqual(read.attribution_text, "test credit")
                self.assertNotIn("license_history", read.payload)

    def test_explicit_upgrade_history_uses_normalized_int(self):
        record = self.register(1)
        updated = self.registry.upgrade_license(record.asset_id, fields={"attribution_required": "0"}, operator="test")
        self.assertEqual(updated.attribution_required, 0)
        self.assertEqual(updated.payload["license_history"][-1]["after"]["attribution_required"], 0)
        self.assertIs(type(updated.payload["license_history"][-1]["after"]["attribution_required"]), int)

    def test_clear_requires_explicit_permission(self):
        record = self.register(1)
        with self.assertRaises(MediaRegistryError):
            self.registry.upgrade_license(record.asset_id, fields={"attribution_required": None}, operator="test")
        updated = self.registry.upgrade_license(record.asset_id, fields={"attribution_required": None}, operator="test", allow_clear=True)
        self.assertIsNone(updated.attribution_required)
        self.assertFalse(self.check(updated).ok)

    def test_legacy_invalid_sqlite_value_not_coerced(self):
        record = self.register(1)
        for flag in (0.5, 1.5, 2, -1, "bad", float("inf")):
            with self.subTest(flag=flag):
                self.registry.conn.execute("UPDATE media_assets SET attribution_required=? WHERE asset_id=?", (flag, record.asset_id))
                read = self.registry.get(record.asset_id)
                self.assertEqual(read.attribution_required, flag)
                self.assertIn("IMG_LICENSE_ATTRIBUTION_UNKNOWN", self.check(read).codes)

    def test_repair_keeps_legacy_before_value(self):
        record = self.register(1)
        self.registry.conn.execute("UPDATE media_assets SET attribution_required=0.5 WHERE asset_id=?", (record.asset_id,))
        updated = self.registry.upgrade_license(record.asset_id, fields={"attribution_required": 0}, operator="test")
        self.assertEqual(updated.payload["license_history"][-1]["before"]["attribution_required"], 0.5)
        self.assertTrue(self.check(updated).ok)


if __name__ == "__main__":
    unittest.main()
