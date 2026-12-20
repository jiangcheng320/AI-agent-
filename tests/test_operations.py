import copy
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest

from ttauto.operations import analyze, main
from test_finance import row as bill, snapshot as finance_doc
from test_metrics import row as observation, doc as metrics_doc, START, END


def inputs():
    f = finance_doc(bill("r1", "revenue", 1000, "w1"), bill("c1", "cost", 300, "w1"),
                    bill("r2", "revenue", 500, "w2"), bill("c2", "cost", 100, "w2"),
                    bill("unallocated", "cost", 200))
    f.update(account_id="a", start="2026-12-15", end="2026-12-15", accounting_offset="+08:00")
    for record in f["records"]:
        record.update(account_id="a", date="2026-12-15")
    m = metrics_doc(observation(START, 100, "w1"), observation(END, 140, "w1"),
                    observation(START, 10, "w2"), observation(END, 210, "w2"))
    return f, m


class OperationsTests(unittest.TestCase):
    def test_join_and_order_not_traffic_order(self):
        f, m = inputs()
        result = analyze(f, m)
        self.assertEqual(result["join_counts"], {"matched": 2, "finance_only": 0, "metrics_only": 0})
        self.assertEqual(result["works"]["w1"]["traffic"]["delta"]["reads"], 40)
        self.assertEqual(result["works"]["w2"]["traffic"]["delta"]["reads"], 200)
        self.assertEqual(result["declared_attributed_balance_order"], ["w1", "w2"])
        self.assertEqual(result["finance"]["declared_reconciled_net_fen"], 900)
        self.assertFalse(result["strategy_eligible"])
        self.assertFalse(result["work_identity_verified"])
        self.assertFalse(result["source_authenticity_verified"])

    def test_unmatched_preserved(self):
        f, m = inputs()
        m["snapshots"][2]["work_id"] = m["snapshots"][3]["work_id"] = "w3"
        result = analyze(f, m)
        self.assertEqual(result["works"]["w2"]["join_status"], "finance_only")
        self.assertEqual(result["works"]["w3"]["join_status"], "metrics_only")
        self.assertIsNone(result["works"]["w3"]["finance"])
        self.assertIsNone(result["works"]["w2"]["comparable_attributed_balance_fen"])

    def test_unknown_cost_blocks_order(self):
        f, m = inputs()
        f["records"][1].update(state="unknown", amount_fen=None)
        result = analyze(f, m)
        self.assertIsNone(result["finance"]["declared_reconciled_net_fen"])
        self.assertEqual(result["declared_attributed_balance_order"], [])

    def test_missing_work_cost_not_zero(self):
        f, m = inputs()
        del f["records"][1]
        result = analyze(f, m)
        self.assertIsNone(result["works"]["w1"]["comparable_attributed_balance_fen"])
        self.assertEqual(result["declared_attributed_balance_order"], ["w2"])

    def test_explicit_zero_cost_and_negative_balance(self):
        f, m = inputs()
        f["records"][1]["amount_fen"] = 0
        f["records"][3]["amount_fen"] = 600
        result = analyze(f, m)
        self.assertEqual(result["works"]["w1"]["comparable_attributed_balance_fen"], 1000)
        self.assertEqual(result["works"]["w2"]["comparable_attributed_balance_fen"], -100)

    def test_account_mismatch(self):
        f, m = inputs()
        m["account_id"] = "b"
        for record in m["snapshots"]:
            record["account_id"] = "b"
        with self.assertRaisesRegex(ValueError, "account mismatch"):
            analyze(f, m)

    def test_period_mismatch(self):
        f, m = inputs()
        f["start"] = "2026-12-14"
        with self.assertRaisesRegex(ValueError, "periods do not match"):
            analyze(f, m)

    def test_bad_or_missing_offset(self):
        for offset in (None, "Asia/Shanghai", "-00:00", "+14:01", "+07:00"):
            f, m = inputs()
            f["accounting_offset"] = offset
            with self.assertRaises(ValueError):
                analyze(f, m)

    def test_evidence_unallocated_and_no_mutation(self):
        f, m = inputs()
        before = copy.deepcopy((f, m))
        result = analyze(f, m)
        self.assertEqual((f, m), before)
        self.assertEqual(result["unallocated_finance_evidence"][0]["record_id"], "unallocated")
        self.assertEqual(len(result["works"]["w1"]["finance_evidence"]), 2)
        self.assertEqual(result["finance"]["unallocated"]["cost"]["actual_fen"], 200)

    def test_cli(self):
        f, m = inputs()
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "finance.json", Path(d) / "metrics.json"
            a.write_text(json.dumps(f), encoding="utf-8")
            b.write_text(json.dumps(m), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([str(a), str(b)]), 0)
            self.assertEqual(json.loads(out.getvalue())["join_counts"]["matched"], 2)
            b.write_text('{"schema":"metrics-v1","schema":"bad"}', encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(a), str(b)]), 2)
            self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
