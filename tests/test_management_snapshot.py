import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from unittest.mock import patch

import test_operations_history
from ttauto.management_snapshot import management_snapshot, main
from ttauto.spend_budget import initialize, reserve_dispatch


class ManagementTests(unittest.TestCase):
    def setUp(self):
        f = test_operations_history.HistoryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        f.save(f.bundle())
        self.queue = f.root / "queue.sqlite"
        self.budget = f.root / "budget.sqlite"
        initialize(self.budget, "a", "e", 100)
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("CREATE TABLE tasks(task_id TEXT PRIMARY KEY,trend_id TEXT,status TEXT,content_type TEXT,payload_json TEXT)")
            for task, kind, status in (("text", "article", "READY"), ("vid", "video", "READY"), ("micro", "micro_post", "QUALITY_PASSED")):
                payload = {"content": {"content_type": kind, "body": "private draft"},
                           "generation": {"ok": True, "generated_at": "2026-12-15T01:00:00+08:00"}}
                db.execute("INSERT INTO tasks VALUES(?,?,?,?,?)", (task, "topic", status, kind, json.dumps(payload)))
        self.args = dict(queue_path=self.queue, archive_path=f.db, archive_objects=f.objects,
                         budget_path=self.budget, budget_objects=f.objects, account_id="a", envelope_id="e",
                         day="2026-12-15", start_date="2026-12-15", end_date="2026-12-15", accounting_offset="+08:00")

    def report(self, **kwargs):
        return management_snapshot(**dict(self.args, **kwargs))

    def test_offset_applies_to_both_video_and_script_counts(self):
        data = self.report(accounting_offset="+00:00")["sections"]["production"]["data"]
        self.assertEqual(sum(data["generated_scripts_by_type"].values()), 0)
        self.assertEqual(data["video_production"]["script_records"], 0)

    def test_actual_sources_read_only_and_separate_scopes(self):
        before = [p.read_bytes() for p in (self.queue, self.f.db, self.budget)]
        r = self.report()
        p, f, b, s = (r["sections"][k]["data"] for k in ("production", "finance", "budget", "strategy"))
        self.assertEqual(p["generated_scripts_by_type"], {"article": 1, "micro_post": 1, "video": 1})
        self.assertEqual(p["local_ready_candidates_by_type"], {"article": 1, "micro_post": 0})
        self.assertEqual(p["video_production"]["unverified_release_state"], 1)
        self.assertEqual(f["declared_reconciled_net_fen"], 900)
        self.assertEqual(b["budget_snapshot"]["remaining_admission_fen"], 100)
        self.assertEqual(s["review_signals_by_type"][0]["signal"], "INSUFFICIENT_COMPARABLE_DATA")
        self.assertIn("ACTIVE_RELEASE_HOLDS", r["alerts"])
        self.assertFalse(r["queue_account_identity_verified"])
        self.assertFalse(r["budget_in_finance_reconciled"])
        self.assertFalse(r["runtime_health_verified"])
        self.assertNotIn("private draft", json.dumps(r))
        self.assertEqual(before, [p.read_bytes() for p in (self.queue, self.f.db, self.budget)])

    def test_missing_queue_does_not_hide_other_sources(self):
        missing = self.queue.with_name("missing.sqlite")
        r = self.report(queue_path=missing)
        self.assertIsNone(r["sections"]["production"]["data"])
        self.assertIn("PRODUCTION_UNAVAILABLE", r["alerts"])
        self.assertEqual(r["sections"]["finance"]["data"]["declared_reconciled_net_fen"], 900)
        self.assertFalse(missing.exists())

    def test_missing_period_unknown_not_zero(self):
        r = self.report(end_date="2026-12-16")
        self.assertIn("FINANCE_INCOMPLETE", r["alerts"])
        self.assertIn("STRATEGY_HISTORY_INCOMPLETE", r["alerts"])
        self.assertIsNone(r["sections"]["finance"]["data"]["declared_reconciled_net_fen"])
        self.assertIsNone(r["sections"]["strategy"]["data"]["review_signals_by_type"])

    def test_budget_pending_unknown_and_wrong_identity(self):
        reserve_dispatch(self.budget, "a", "e", "attempt", "provider", 30, authorized=True)
        r = self.report()
        self.assertIn("BUDGET_ADMISSION_BLOCKED", r["alerts"])
        self.assertIn("BILL_EVIDENCE_INCOMPLETE", r["alerts"])
        self.assertIsNone(r["sections"]["budget"]["data"]["complete_locally_matched_cost_fen"])
        self.assertIsNone(self.report(envelope_id="other")["sections"]["budget"]["data"])

    def test_corrupt_archive_report_is_unavailable(self):
        with closing(sqlite3.connect(self.f.db)) as db, db:
            db.execute("UPDATE bundles SET report_json='{}'")
        r = self.report()
        self.assertIn("FINANCE_UNAVAILABLE", r["alerts"])
        self.assertIn("STRATEGY_UNAVAILABLE", r["alerts"])
        self.assertIsNone(r["sections"]["finance"]["data"])

    def test_invalid_payload_visible(self):
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("UPDATE tasks SET payload_json='bad json' WHERE task_id='text'")
        r = self.report()
        p = r["sections"]["production"]["data"]
        self.assertEqual(p["invalid_payload_count"], 1)
        self.assertEqual(p["generated_scripts_by_type"]["article"], 0)
        self.assertEqual(p["local_ready_candidates_by_type"]["article"], 0)
        self.assertIn("QUEUE_DATA_ISSUES", r["alerts"])

    def test_queue_limits_and_unknown_status(self):
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("UPDATE tasks SET status='private invalid state' WHERE task_id='text'")
        r = self.report()
        self.assertEqual(r["sections"]["production"]["data"]["by_status"]["UNRECOGNIZED"], 1)
        self.assertNotIn("private invalid state", json.dumps(r))
        self.assertIn("QUEUE_DATA_ISSUES", r["alerts"])
        for name in ("MAX_TASKS", "MAX_PAYLOAD_BYTES"):
            with patch("ttauto.management_snapshot." + name, 1):
                r = self.report()
                self.assertIsNone(r["sections"]["production"]["data"])
                self.assertIn("PRODUCTION_UNAVAILABLE", r["alerts"])

    def test_optional_media_health_counts_and_missing(self):
        self.assertNotIn("media_health", self.report())
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute("CREATE TABLE media_assets(asset_id TEXT PRIMARY KEY, payload_json TEXT)")
            db.executemany("INSERT INTO media_assets VALUES (?,?)", [("private-bad", "{"), ("private-null", None), ("ok", "{}")])
        before = self.queue.read_bytes()
        r = self.report(media_path=self.queue)
        self.assertEqual(r["media_health"]["data"]["invalid_count"], 1)
        self.assertEqual(r["media_health"]["data"]["legacy_null_count"], 1)
        self.assertIn("MEDIA_PAYLOAD_INVALID", r["alerts"])
        self.assertIn("MEDIA_PAYLOAD_LEGACY_NULL", r["alerts"])
        self.assertNotIn("private-bad", json.dumps(r))
        self.assertEqual(self.queue.read_bytes(), before)
        missing = self.queue.with_name("missing-media.sqlite")
        r = self.report(media_path=missing)
        self.assertIn("MEDIA_HEALTH_UNAVAILABLE", r["alerts"])
        self.assertIsNone(r["media_health"]["data"])
        self.assertFalse(missing.exists())
        self.assertEqual(r["sections"]["finance"]["data"]["declared_reconciled_net_fen"], 900)

    def test_cli_with_alert_and_invalid_request(self):
        args = [str(v) for v in self.args.values()]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args), 1)
        self.assertEqual(json.loads(out.getvalue())["schema"], "management-snapshot-v1")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(args[:-1] + ["bad"]), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
