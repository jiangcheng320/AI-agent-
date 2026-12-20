import json
import sqlite3
import unittest

import test_video_render_store
from ttauto.scheduler.production_stats import (
    local_ready_candidate, resolve_production_type, video_cohort, video_progress_lines,
)

DAY = "2026-12-16"


class StatsTests(unittest.TestCase):
    def setUp(self):
        fixture = test_video_render_store.StoreTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.conn = fixture.queue.conn
        self.conn.row_factory = sqlite3.Row
        fixture.payload["generation"] = {"ok": True, "generated_at": DAY + "T08:00:00+08:00"}
        self.write()

    def write(self):
        self.conn.execute("UPDATE tasks SET payload_json=? WHERE task_id='task'", (json.dumps(self.f.payload),))

    def rows(self):
        return self.conn.execute("SELECT * FROM tasks").fetchall()

    def progress(self):
        return video_cohort(self.rows(), DAY)

    def test_awaiting_script_not_render(self):
        p = self.progress()
        self.assertEqual((p["script_records"], p["awaiting_render"], p["receipt_registered"]), (1, 1, 0))
        self.assertIsNone(p["final_review_verified"])

    def test_recorded_receipt_and_read_only(self):
        self.f.record()
        before = [tuple(row) for row in self.rows()]
        p = self.progress()
        self.assertEqual((p["script_records"], p["awaiting_render"], p["receipt_registered"]), (1, 0, 1))
        self.assertFalse(p["files_reverified"])
        self.assertEqual([tuple(row) for row in self.rows()], before)

    def test_legacy_ready_not_candidate(self):
        self.conn.execute("UPDATE tasks SET status='READY'")
        self.assertEqual(self.progress()["unverified_release_state"], 1)
        self.assertFalse(local_ready_candidate(self.rows()[0], self.f.payload))

    def test_stale_or_bad_receipt(self):
        self.f.record()
        self.f.payload = json.loads(self.rows()[0]["payload_json"])
        self.f.payload["video_render"]["receipt"]["artifacts"]["video_path"]["sha256"] = "0" * 64
        self.write()
        self.assertEqual(self.progress()["other_or_unverified"], 1)
        self.assertEqual(self.progress()["receipt_registered"], 0)

    def test_revoked_review(self):
        self.f.record()
        self.f.payload = json.loads(self.rows()[0]["payload_json"])
        self.f.payload["review"]["decision"] = "REJECT"
        self.write()
        self.assertEqual(self.progress()["other_or_unverified"], 1)

    def test_generation_day_and_exact_success(self):
        for changes in ({"ok": "true"}, {"ok": 1}, {"generated_at": "2026-12-15"}):
            self.f.payload["generation"] = dict(ok=True, generated_at=DAY, **{})
            self.f.payload["generation"].update(changes)
            self.write()
            self.assertEqual(self.progress()["script_records"], 0)

    def test_conflicting_types(self):
        self.conn.execute("UPDATE tasks SET content_type='article',status='READY'")
        row = self.rows()[0]
        self.assertEqual(resolve_production_type(row, self.f.payload), "")
        self.assertFalse(local_ready_candidate(row, self.f.payload))
        self.assertEqual(self.progress()["unverified_release_state"], 1)

    def test_article_and_micro_post_ready_column_fallback(self):
        for kind in ("article", "micro_post"):
            self.conn.execute("UPDATE tasks SET content_type=?,status='READY'", (kind,))
            row = self.rows()[0]
            self.assertEqual(resolve_production_type(row, {}), kind)
            self.assertTrue(local_ready_candidate(row, {}))
        self.assertFalse(local_ready_candidate({"status": "READY"}, {}))

    def test_report_does_not_invent_counts(self):
        self.assertIn("未知", "\n".join(video_progress_lines({})))
        text = "\n".join(video_progress_lines({"video_production": self.progress()}))
        self.assertIn("等待制作：1", text)
        self.assertIn("不代表可发布", text)
        self.assertIn("非当日成片产量", text)


if __name__ == "__main__":
    unittest.main()
