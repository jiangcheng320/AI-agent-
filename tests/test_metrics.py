import copy
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest

from ttauto.metrics import main, summarize

START = "2026-12-15T00:00:00+08:00"
MID = "2026-12-15T12:00:00+08:00"
END = "2026-12-16T00:00:00+08:00"


def row(when, reads, work="w1", **changes):
    result = dict(account_id="a", source="export", work_id=work, content_type="micro_post",
                  observed_at=when, evidence_ref="local:example", cumulative={"reads": reads})
    result.update(changes)
    return result


def doc(*rows):
    return dict(schema="metrics-v1", account_id="a", source="export", start=START, end=END,
                snapshots=list(rows))


class MetricsTests(unittest.TestCase):
    def test_cumulative_not_summed(self):
        report = summarize(doc(row(END, 140), row(START, 100), row(MID, 125)))
        self.assertEqual(report["works"]["w1"]["delta"]["reads"], 40)
        self.assertEqual(report["observed_work_totals"]["reads"]["known_delta_subtotal"], 40)
        self.assertFalse(report["account_coverage_verified"])
        self.assertFalse(report["source_authenticity_verified"])

    def test_equivalent_timezone_duplicate(self):
        report = summarize(doc(row(START, 100), row("2026-12-14T16:00:00Z", 100), row(END, 140)))
        self.assertEqual(report["duplicate_snapshots"], 1)
        self.assertEqual(report["unique_snapshots"], 2)

    def test_conflicting_duplicate(self):
        with self.assertRaises(ValueError):
            summarize(doc(row(START, 100), row(START, 101)))

    def test_missing_start_not_zero(self):
        work = summarize(doc(row(END, 100)))["works"]["w1"]
        self.assertIsNone(work["delta"]["reads"])
        self.assertEqual(work["delta_status"]["reads"], "missing_endpoint")

    def test_missing_end_not_latest(self):
        self.assertIsNone(summarize(doc(row(START, 10), row(MID, 20)))["works"]["w1"]["delta"]["reads"])

    def test_unknown_and_explicit_zero(self):
        report = summarize(doc(row(START, 0), row(END, 0)))
        work = report["works"]["w1"]
        self.assertEqual(work["delta"]["reads"], 0)
        self.assertIsNone(work["delta"]["plays"])
        self.assertEqual(work["delta_status"]["plays"], "unknown_endpoint")

    def test_counter_decrease_even_if_recovered(self):
        work = summarize(doc(row(START, 10), row(MID, 5), row(END, 20)))["works"]["w1"]
        self.assertIsNone(work["delta"]["reads"])
        self.assertEqual(work["delta_status"]["reads"], "counter_decreased")

    def test_partial_subtotal(self):
        totals = summarize(doc(row(START, 10), row(END, 25), row(END, 100, "w2")))["observed_work_totals"]["reads"]
        self.assertEqual(totals, dict(known_delta_subtotal=15, known_works=1, unknown_works=1, complete_for_supplied_works=False))

    def test_empty_not_zero(self):
        self.assertIsNone(summarize(doc())["observed_work_totals"]["reads"]["known_delta_subtotal"])

    def test_bad_identity_or_time(self):
        for record in (row(START, 1, source="other"), row(START, 1, account_id="b"),
                       row("2026-12-15T00:00:00", 1), row("2026-12-17T00:00:00Z", 1)):
            with self.assertRaises(ValueError):
                summarize(doc(record))
        with self.assertRaises(ValueError):
            summarize(doc(row(START, 1), row(END, 2, content_type="video")))

    def test_bad_counter(self):
        for value in (True, -1, 1.0, "10"):
            with self.assertRaises(ValueError):
                summarize(doc(row(START, value)))
        with self.assertRaises(ValueError):
            summarize(doc(row(START, 1, cumulative={"readz": 1})))

    def test_no_mutation_and_evidence(self):
        original = doc(row(START, 1), row(END, 2))
        before = copy.deepcopy(original)
        work = summarize(original)["works"]["w1"]
        self.assertEqual(original, before)
        self.assertEqual(work["end_evidence_ref"], "local:example")

    def test_cli(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "snapshot.json"
            path.write_text(json.dumps(doc(row(START, 1), row(END, 2))), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([str(path)]), 0)
            self.assertEqual(json.loads(output.getvalue())["works"]["w1"]["delta"]["reads"], 1)
            path.write_text('{"schema":"metrics-v1","schema":"bad"}', encoding="utf-8")
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(path)]), 2)
                self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
