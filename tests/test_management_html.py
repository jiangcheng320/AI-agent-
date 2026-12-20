import copy
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ttauto.management_html import render, main


def fixture():
    sections = {"production": {"task_count": 3, "generated_scripts_by_type": {"article": 1, "micro_post": 1, "video": 1},
                              "local_ready_candidates_by_type": {"article": 1, "micro_post": 0},
                              "video_production": {"receipt_registered": 0}, "held_release_count": 1},
                "finance": {"declared_finance_subtotals": {"revenue": {"actual_fen": 1300}, "cost": {"actual_fen": 400}},
                            "declared_reconciled_net_fen": 900, "archived_period_coverage_complete": True},
                "budget": {"budget_snapshot": {"cap_fen": 100, "reserved_fen": 30, "declared_settled_fen": 0,
                                                "remaining_admission_fen": 0, "unknown_count": 1, "overrun_count": 0},
                           "complete_locally_matched_cost_fen": None},
                "strategy": {"review_signals_by_type": [{"content_type": "article", "signal": "INSUFFICIENT_COMPARABLE_DATA"}]}}
    return {"schema": "management-snapshot-v1", "generation_day": "2026-12-15", "start_date": "2026-12-15",
            "end_date": "2026-12-15", "read_only": True, "publish_authorized": False, "payment_authorized": False,
            "action_authorized": False, "sections": {k: {"status": "READ_OK", "data": v} for k, v in sections.items()},
            "alerts": ["ACTIVE_RELEASE_HOLDS", "BUDGET_ADMISSION_BLOCKED"]}


class HtmlTests(unittest.TestCase):
    def test_values_and_read_only(self):
        doc = fixture()
        old = copy.deepcopy(doc)
        page = render(doc)
        for value in ("¥13.00", "¥4.00", "¥9.00", "¥0.30", "可比数据不足", "非实时监控", "发布风险记录"):
            self.assertIn(value, page)
        self.assertEqual(doc, old)
        self.assertNotIn("<script", page)
        self.assertNotIn("<form", page)
        self.assertNotIn("https://", page)

    def test_unknown_not_zero(self):
        doc = fixture()
        doc["sections"]["finance"]["data"]["declared_reconciled_net_fen"] = None
        self.assertIn("<dt>声明净额</dt><dd>未知</dd>", render(doc))
        doc["sections"]["budget"] = {"status": "UNAVAILABLE_OR_INVALID", "data": None}
        page = render(doc)
        self.assertIn("预算区块不可用", page)
        self.assertIn("数据不可用或无效", page)

    def test_injection_and_no_private_payload(self):
        doc = fixture()
        bad = '<img src=x onerror=alert(1)>'
        doc["alerts"].append(bad)
        doc["account_id"] = bad
        doc["sections"]["strategy"]["data"]["review_signals_by_type"].append({"content_type": bad, "signal": bad})
        doc["sections"]["production"]["data"]["raw_payload"] = "private draft"
        page = render(doc)
        self.assertNotIn(bad, page)
        self.assertNotIn("private draft", page)
        self.assertIn("未识别告警", page)
        self.assertIn("未知信号", page)

    def test_invalid_values_and_negative_balance(self):
        doc = fixture()
        data = doc["sections"]["finance"]["data"]
        data["declared_reconciled_net_fen"] = -101
        self.assertIn("−¥1.01", render(doc))
        data["declared_reconciled_net_fen"] = True
        self.assertIn("<dt>声明净额</dt><dd>未知</dd>", render(doc))

    def test_invalid_flags_and_dates(self):
        for key, value in (("action_authorized", True), ("read_only", 1), ("generation_day", "bad"), ("schema", "other")):
            doc = fixture()
            doc[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                render(doc)

    def test_optional_media_health_and_revalidated_alerts(self):
        doc = fixture()
        self.assertNotIn("素材库结构健康", render(doc))
        doc["media_health"] = {"status": "READ_OK", "data": {
            "schema": "media-payload-audit-v1", "read_only": True, "publish_authorized": False,
            "repair_authorized": False, "license_validity_verified": False, "row_count": 3,
            "structurally_valid_count": 1, "invalid_count": 1, "legacy_null_count": 1,
            "invalid_asset_ids": ["private-id"]}}
        page = render(doc)
        self.assertIn("<dt>损坏记录</dt><dd>1</dd>", page)
        self.assertIn("素材台账存在损坏记录", page)
        self.assertIn("素材台账存在历史缺失记录", page)
        self.assertNotIn("private-id", page)
        doc["media_health"]["data"]["publish_authorized"] = True
        page = render(doc)
        self.assertIn("素材健康数据不可用", page)
        self.assertNotIn("<dt>损坏记录</dt><dd>1</dd>", page)

    def test_cli_strict_and_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot.json"
            path.write_text(json.dumps(fixture()), encoding="utf-8")
            before = path.read_bytes()
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([str(path)]), 0)
            self.assertTrue(out.getvalue().startswith("<!doctype html>"))
            self.assertEqual(path.read_bytes(), before)
            with patch("ttauto.management_html.MAX_BYTES", 1), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(path)]), 2)
                self.assertEqual(out.getvalue(), "")
            path.write_text('{"schema":"a","schema":"b"}', encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(path)]), 2)
                self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
