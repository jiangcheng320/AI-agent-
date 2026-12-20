import copy
from datetime import date, timedelta
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest

from ttauto.operations_trends import compare_periods, main
from test_finance import row as bill, snapshot as finance_doc
from test_metrics import row as observation, doc as metrics_doc


def period(day, balance, *, works=("w1", "w2", "w3"), days=1):
    start = date(2026, 12, day)
    end = start + timedelta(days=days)
    a, b = start.isoformat() + "T00:00:00+08:00", end.isoformat() + "T00:00:00+08:00"
    records, observations, categories = [], [], []
    for w in works:
        for suffix, kind, amount in (("r", "revenue", max(balance, 0)), ("c", "cost", max(-balance, 0))):
            records.append(bill(f"{day}-{w}-{suffix}", kind, amount, w, account_id="a", date=start.isoformat()))
        observations.extend([observation(a, day * 100, w), observation(b, (day + days) * 100, w)])
        categories.append({"work_id": w, "category": "科技", "evidence_ref": "local:category/" + w})
    records.append(bill(f"{day}-shared", "cost", 20, account_id="a", date=start.isoformat()))
    f = finance_doc(*records)
    f.update(account_id="a", start=start.isoformat(), end=(end - timedelta(days=1)).isoformat(), accounting_offset="+08:00")
    m = metrics_doc(*observations)
    m.update(start=a, end=b)
    return {"finance": f, "metrics": m, "categories": {"schema": "work-category-v1", "account_id": "a", "works": categories}}


def doc(*periods):
    return {"schema": "operations-trends-input-v1", "periods": list(periods)}


class TrendsTests(unittest.TestCase):
    def test_negative_sorted_and_account_shared_cost(self):
        d = doc(period(17, -30), period(15, -10), period(16, -20))
        old = copy.deepcopy(d)
        result = compare_periods(d)
        self.assertEqual(d, old)
        self.assertEqual(result["declared_account_net_for_supplied_contiguous_periods_fen"], -240)
        for dim in ("by_content_type", "by_category", "by_type_and_category"):
            group = result[dim][0]
            self.assertEqual(group["signal"], "REVIEW_PERSISTENT_NEGATIVE_BALANCE")
            self.assertEqual(group["first_to_last_balance_change_fen"], -60)
            self.assertIsNone(group["net_profit_fen"])
            self.assertFalse(group["action_authorized"])
        self.assertFalse(result["strategy_eligible"])
        self.assertEqual(len(result["periods"][0]["input_sha256"]), 64)

    def test_positive_improvement_and_decline(self):
        for amounts, expected in (((1, 2, 3), "REVIEW_POSITIVE_IMPROVING_BALANCE"), ((3, 2, 1), "REVIEW_DECLINING_BALANCE"), ((1, 3, 2), "OBSERVE_NO_CLEAR_TREND")):
            result = compare_periods(doc(*(period(day, n) for day, n in zip((15, 16, 17), amounts))))
            self.assertEqual(result["by_content_type"][0]["signal"], expected)

    def test_gap_and_unequal_duration(self):
        for periods in ((period(15, 1), period(17, 2), period(18, 3)), (period(15, 1), period(16, 2, days=2), period(18, 3))):
            result = compare_periods(doc(*periods))
            group = result["by_content_type"][0]
            self.assertIn("period_gap_or_unequal_duration", group["limitations"])
            self.assertIsNone(group["first_to_last_balance_change_fen"])
            if result["missing_intervals"]:
                self.assertIsNone(result["declared_account_net_for_supplied_contiguous_periods_fen"])

    def test_overlap_and_duplicate_bill(self):
        with self.assertRaisesRegex(ValueError, "overlapping"):
            compare_periods(doc(period(15, 1, days=2), period(16, 2)))
        a, b = period(15, 1), period(16, 2)
        b["finance"]["records"][0]["record_id"] = a["finance"]["records"][0]["record_id"]
        with self.assertRaisesRegex(ValueError, "duplicate bill"):
            compare_periods(doc(a, b))

    def test_insufficient_sample_and_changed_cohort(self):
        result = compare_periods(doc(period(15, 1, works=("w1",)), period(16, 2, works=("w2",)), period(17, 3, works=("w3",))))
        reasons = result["by_content_type"][0]["limitations"]
        self.assertIn("too_few_distinct_works", reasons)
        self.assertIn("work_set_changed", reasons)
        self.assertIn("too_few_periods", compare_periods(doc(period(15, 1)))["by_content_type"][0]["limitations"])

    def test_missing_cost_blocks_signal(self):
        a, b, c = period(15, 1), period(16, 2), period(17, 3)
        del b["finance"]["records"][1]
        group = compare_periods(doc(a, b, c))["by_content_type"][0]
        self.assertIn("missing_or_incomplete_balance", group["limitations"])
        self.assertIsNone(group["periods"][1]["complete_attributed_balance_fen"])

    def test_category_or_type_change_refused(self):
        a, b = period(15, 1), period(16, 2)
        b["categories"]["works"][0]["category"] = "生活"
        with self.assertRaisesRegex(ValueError, "category changed"):
            compare_periods(doc(a, b))
        b = period(16, 2)
        for row in b["metrics"]["snapshots"][:2]:
            row["content_type"] = "article"
        with self.assertRaisesRegex(ValueError, "content type changed"):
            compare_periods(doc(a, b))

    def test_unknown_category_no_signal(self):
        entries = [period(day, day) for day in (15, 16, 17)]
        for e in entries:
            del e["categories"]
        result = compare_periods(doc(*entries))
        self.assertIn("unclassified_segment", result["by_category"][0]["limitations"])

    def test_source_change_blocks_signal(self):
        a, b, c = period(15, 1), period(16, 2), period(17, 3)
        b["metrics"]["source"] = "other"
        for row in b["metrics"]["snapshots"]:
            row["source"] = "other"
        self.assertIn("metrics_source_changed", compare_periods(doc(a, b, c))["by_content_type"][0]["limitations"])

    def test_account_mismatch(self):
        a, b = period(15, 1), period(16, 2)
        for key, rows in (("finance", "records"), ("metrics", "snapshots"), ("categories", "works")):
            b[key]["account_id"] = "b"
            if key != "categories":
                for row in b[key][rows]:
                    row["account_id"] = "b"
        with self.assertRaisesRegex(ValueError, "account or accounting offset mismatch"):
            compare_periods(doc(a, b))

    def test_cli_and_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "periods.json"
            path.write_text(json.dumps(doc(period(15, 1))), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([str(path)]), 0)
            self.assertEqual(json.loads(out.getvalue())["schema"], "operations-trends-v1")
            path.write_text('{"schema":"x","schema":"y"}', encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(path)]), 2)
            self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
