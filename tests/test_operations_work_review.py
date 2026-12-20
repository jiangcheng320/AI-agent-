import copy
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest

from ttauto.operations_work_review import review_works, main

DAY = "2026-12-15"
START = DAY + "T00:00:00+08:00"
END = "2026-12-16T00:00:00+08:00"


def inputs():
    f = {"schema": "finance-v1", "account_id": "a", "currency": "CNY",
         "start": DAY, "end": DAY, "accounting_offset": "+08:00",
         "coverage": {k: {"complete": True, "evidence_ref": "coverage:" + k}
                      for k in ("revenue", "cost")}, "records": []}
    m = {"schema": "metrics-v1", "account_id": "a", "source": "fixture",
         "start": START, "end": END, "snapshots": []}
    for work, kind, revenue, cost, reads, plays in (
            ("a1", "article", 100, 300, 40, 900),
            ("m1", "micro_post", 500, 100, 200, 900),
            ("v1", "video", 0, 400, 900, 80)):
        for label, amount in (("revenue", revenue), ("cost", cost)):
            f["records"].append(dict(account_id="a", date=DAY, source="fixture",
                                     record_id=work + label, evidence_ref=work + label,
                                     work_id=work, kind=label, state="actual", amount_fen=amount))
        for stamp, counts in ((START, {"reads": 10, "plays": 10}),
                              (END, {"reads": reads + 10, "plays": plays + 10})):
            m["snapshots"].append(dict(account_id="a", source="fixture", work_id=work,
                                       content_type=kind, observed_at=stamp, evidence_ref=work + stamp,
                                       cumulative=counts))
    return f, m


class WorkReviewTests(unittest.TestCase):
    def report(self, f, m):
        before = copy.deepcopy((f, m))
        result = review_works(f, m)
        self.assertEqual((f, m), before)
        self.assertFalse(result["strategy_eligible"])
        self.assertFalse(result["action_authorized"])
        return result, {r["work_id"]: r for r in result["works"]}

    def test_negative_review_sorted_by_balance_not_traffic(self):
        r, works = self.report(*inputs())
        self.assertEqual(r["negative_balance_review_order"], ["v1", "a1"])
        self.assertEqual(works["m1"]["signal"], "OBSERVE_POSITIVE_ATTRIBUTED_BALANCE")
        self.assertEqual(r["account_declared_reconciled_net_fen"], -200)
        self.assertFalse(r["causal_effect_verified"])

    def test_metric_specific_rates(self):
        _, works = self.report(*inputs())
        self.assertEqual((works["a1"]["traffic_metric"], works["a1"]["interval_traffic"]), ("reads", 40))
        self.assertEqual((works["v1"]["traffic_metric"], works["v1"]["interval_traffic"]), ("plays", 80))
        self.assertEqual(works["a1"]["fen_per_1000_interval_events"], {"revenue": 2500, "cost": 7500, "balance": -5000})
        self.assertEqual(works["v1"]["fen_per_1000_interval_events"], {"revenue": 0, "cost": 5000, "balance": -5000})
        self.assertEqual(len(works["v1"]["finance_evidence"]), 2)

    def test_zero_traffic_no_ratio(self):
        f, m = inputs()
        m["snapshots"][1]["cumulative"]["reads"] = 10
        _, works = self.report(f, m)
        self.assertEqual(works["a1"]["interval_traffic"], 0)
        self.assertIsNone(works["a1"]["fen_per_1000_interval_events"])
        self.assertIn("zero_interval_traffic", works["a1"]["limitations"])

    def test_counter_decrease_and_unknown(self):
        f, m = inputs()
        m["snapshots"][1]["cumulative"]["reads"] = 1
        del m["snapshots"][5]["cumulative"]["plays"]
        _, works = self.report(f, m)
        self.assertIn("counter_decreased", works["a1"]["limitations"])
        self.assertIn("unknown_endpoint", works["v1"]["limitations"])
        self.assertIsNone(works["a1"]["fen_per_1000_interval_events"])
        self.assertIsNone(works["v1"]["fen_per_1000_interval_events"])

    def test_unknown_finance_blocks_ratios_and_review_order(self):
        f, m = inputs()
        f["records"][1].update(state="unknown", amount_fen=None)
        r, works = self.report(f, m)
        self.assertEqual(r["negative_balance_review_order"], [])
        self.assertTrue(all(w["signal"] == "INSUFFICIENT_ACCOUNTING" for w in works.values()))
        self.assertTrue(all(w["fen_per_1000_interval_events"] is None for w in works.values()))

    def test_missing_cost_and_unmatched_work(self):
        f, m = inputs()
        del f["records"][1]
        for row in m["snapshots"][2:4]:
            row["work_id"] = "m2"
        _, works = self.report(f, m)
        self.assertIsNone(works["a1"]["declared_attributed_cost_fen"])
        self.assertEqual(works["m1"]["join_status"], "finance_only")
        self.assertEqual(works["m2"]["join_status"], "metrics_only")
        self.assertIsNone(works["m2"]["fen_per_1000_interval_events"])

    def test_explicit_zero_cost_and_unallocated_separate(self):
        f, m = inputs()
        f["records"][1]["amount_fen"] = 0
        f["records"].append(dict(f["records"][1], record_id="shared", work_id=None, amount_fen=50))
        r, works = self.report(f, m)
        self.assertEqual(works["a1"]["declared_attributed_cost_fen"], 0)
        self.assertEqual(r["unallocated_finance"]["cost"]["actual_fen"], 50)
        self.assertEqual(r["account_declared_reconciled_net_fen"], 50)

    def test_mismatched_period_refused(self):
        f, m = inputs()
        f["start"] = "2026-12-14"
        with self.assertRaisesRegex(ValueError, "periods do not match"):
            self.report(f, m)

    def test_cli_and_duplicate_key(self):
        f, m = inputs()
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "finance.json", Path(d) / "metrics.json"
            a.write_text(json.dumps(f), encoding="utf-8")
            b.write_text(json.dumps(m), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([str(a), str(b)]), 0)
            self.assertEqual(json.loads(out.getvalue())["negative_balance_review_order"], ["v1", "a1"])
            b.write_text('{"schema":"metrics-v1","schema":"bad"}', encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(a), str(b)]), 2)
            self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
