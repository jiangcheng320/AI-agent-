import copy
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest

from ttauto.operations_segments import segment_report, main
from test_operations import inputs


def categories():
    return {"schema": "work-category-v1", "account_id": "a", "works": [
        {"work_id": "w1", "category": "科技", "evidence_ref": "local:classification/w1"},
        {"work_id": "w2", "category": "生活", "evidence_ref": "local:classification/w2"}]}


class SegmentTests(unittest.TestCase):
    def test_partition_and_unallocated(self):
        f, m = inputs()
        for row in m["snapshots"][:2]:
            row["content_type"] = "article"
        report = segment_report(f, m, categories())
        self.assertEqual(report["supplied_works"], 2)
        for dimension in ("by_content_type", "by_category", "by_type_and_category"):
            groups = report[dimension]
            self.assertEqual(len(groups), 2)
            self.assertEqual(sum(g["complete_attributed_balance_fen"] for g in groups), 1100)
            self.assertTrue(all(g["net_profit_fen"] is None for g in groups))
        self.assertEqual(report["unallocated_finance"]["cost"]["actual_fen"], 200)
        self.assertEqual(report["account_declared_reconciled_net_fen"], 900)
        self.assertTrue(report["segment_ledger_reconciled"])
        self.assertFalse(report["strategy_eligible"])
        self.assertFalse(report["category_identity_verified"])

    def test_missing_cost_not_zero_and_partial_balance(self):
        f, m = inputs()
        del f["records"][1]
        group = segment_report(f, m)["by_content_type"][0]
        self.assertEqual(group["known_attributed_balance_subtotal_fen"], 400)
        self.assertIsNone(group["complete_attributed_balance_fen"])
        self.assertEqual(group["finance"]["cost"]["works_without_actual_record"], 1)
        self.assertEqual(group["unknown_balance_works"], 1)

    def test_explicit_zero_and_negative(self):
        f, m = inputs()
        f["records"][1]["amount_fen"] = 0
        f["records"][3]["amount_fen"] = 600
        group = segment_report(f, m)["by_content_type"][0]
        self.assertEqual(group["complete_attributed_balance_fen"], 900)
        self.assertEqual(group["negative_attributed_balance_work_ids"], ["w2"])

    def test_unknown_and_estimated_block_comparison(self):
        f, m = inputs()
        f["records"][1].update(state="unknown", amount_fen=None)
        f["records"][3].update(state="estimated", amount_fen=80)
        report = segment_report(f, m)
        group = report["by_content_type"][0]
        self.assertIsNone(group["finance"]["cost"]["actual_fen"])
        self.assertEqual(group["finance"]["cost"]["estimated_fen"], 80)
        self.assertEqual(group["finance"]["cost"]["unresolved_count"], 1)
        self.assertIsNone(group["known_attributed_balance_subtotal_fen"])
        self.assertIsNone(report["account_declared_reconciled_net_fen"])

    def test_unmatched_and_unknown_category_preserved(self):
        f, m = inputs()
        for row in m["snapshots"][2:]:
            row["work_id"] = "w3"
        c = categories()
        del c["works"][1:]
        report = segment_report(f, m, c)
        self.assertEqual(report["join_counts"], {"matched": 1, "finance_only": 1, "metrics_only": 1})
        self.assertEqual(report["unclassified_work_ids"], ["w2", "w3"])
        unknown = next(g for g in report["by_content_type"] if g["content_type"] is None)
        self.assertEqual(unknown["work_ids"], ["w2"])
        self.assertIsNone(unknown["complete_attributed_balance_fen"])
        self.assertEqual(unknown["traffic"]["reads"]["unknown_works"], 1)

    def test_metrics_missing_endpoint_no_zero(self):
        f, m = inputs()
        del m["snapshots"][0]
        group = segment_report(f, m)["by_content_type"][0]
        self.assertEqual(group["traffic"]["reads"], {"known_delta_subtotal": 200, "known_works": 1, "unknown_works": 1})
        self.assertIsNone(group["traffic"]["plays"]["known_delta_subtotal"])

    def test_category_account_and_duplicate(self):
        f, m = inputs()
        for change in ("account", "duplicate", "unknown", "blank", "no_evidence"):
            c = categories()
            if change == "account":
                c["account_id"] = "other"
            elif change == "duplicate":
                c["works"].append(c["works"][0])
            elif change == "unknown":
                c["works"][0]["work_id"] = "other"
            elif change == "blank":
                c["works"][0]["category"] = " "
            else:
                del c["works"][0]["evidence_ref"]
            with self.subTest(change=change), self.assertRaises(ValueError):
                segment_report(f, m, c)

    def test_category_optional_and_no_mutation(self):
        f, m = inputs()
        c = categories()
        before = copy.deepcopy((f, m, c))
        segment_report(f, m, c)
        self.assertEqual((f, m, c), before)
        report = segment_report(f, m)
        self.assertEqual(report["by_category"][0]["category"], None)
        self.assertEqual(report["unclassified_work_ids"], ["w1", "w2"])

    def test_empty_works_retains_shared_cost(self):
        f, m = inputs()
        f["records"] = f["records"][-1:]
        m["snapshots"] = []
        report = segment_report(f, m)
        self.assertEqual(report["by_content_type"], [])
        self.assertEqual(report["account_declared_reconciled_net_fen"], -200)

    def test_cli_strict_json(self):
        f, m = inputs()
        with tempfile.TemporaryDirectory() as tmp:
            a, b, c = [Path(tmp) / name for name in ("finance.json", "metrics.json", "categories.json")]
            for path, value in ((a, f), (b, m), (c, categories())):
                path.write_text(json.dumps(value), encoding="utf-8")
            args = [str(a), str(b), "--categories", str(c)]
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(out.getvalue())["schema"], "operations-segments-v1")
            c.write_text('{"schema":"x","schema":"y"}', encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(main(args), 2)
            self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
