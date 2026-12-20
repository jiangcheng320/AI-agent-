import json
import sqlite3
import unittest

from content_quality.video_release_hold import (
    VIDEO_HOLD, TYPE_HOLD, release_hold, audit_release_states,
)


def payload(kind):
    return {"content": {"content_type": kind}}


class ReleaseHoldTests(unittest.TestCase):
    def test_video_in_any_identity(self):
        for args in (("video", payload("article")), ("article", payload("video")),
                     ("article", payload("article"), "video"), (None, payload("video"))):
            with self.subTest(args=args):
                self.assertEqual(release_hold(*args), VIDEO_HOLD)

    def test_self_report_cannot_override(self):
        p = payload("video")
        p.update(video_render={"status": "FINAL_REVIEW_PASS", "publish_authorized": True},
                 rights_check={"ok": True})
        self.assertEqual(release_hold("video", p), VIDEO_HOLD)

    def test_text_identity_preserved(self):
        for kind in ("article", "micro_post"):
            self.assertEqual(release_hold(kind, payload(kind), kind), "")
            self.assertEqual(release_hold(None, payload(kind)), "")
            self.assertEqual(release_hold(kind, {"content": {}}), "")

    def test_unknown_or_conflict(self):
        for args in ((None, payload(None), "article"), ("article", payload("micro_post")),
                     ("article", payload("article"), "micro_post"), ("unknown", payload("article")),
                     ("article", payload(True)), ("article", None), ("article", {"content": []})):
            with self.subTest(args=args):
                self.assertEqual(release_hold(*args), TYPE_HOLD)

    def test_all_history_active_states(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE tasks(task_id TEXT PRIMARY KEY,status TEXT,content_type TEXT,payload_json TEXT)")
        for state in ("READY", "RUNNING", "PUBLISHING", "UNKNOWN", "PUBLISHED", "QUALITY_PASSED"):
            for kind in ("video", "article"):
                db.execute("INSERT INTO tasks VALUES(?,?,?,?)", (state + kind, state, kind, json.dumps(payload(kind))))
        db.execute("INSERT INTO tasks VALUES('broken','READY',NULL,'bad JSON')")
        db.execute("INSERT INTO tasks VALUES('conflict','READY','article',?)", (json.dumps(payload("video")),))
        before = db.execute("SELECT * FROM tasks ORDER BY task_id").fetchall()
        db.execute("PRAGMA query_only=ON")
        report = audit_release_states(db)
        self.assertEqual(report["by_status"]["READY"], {"video_hold": 2, "type_hold": 1, "text_type_only": 1})
        self.assertEqual(len(report["held_tasks"]), 6)
        self.assertFalse(report["publish_authorized"])
        self.assertEqual(db.execute("SELECT * FROM tasks ORDER BY task_id").fetchall(), before)

    def test_empty_inventory(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE tasks(task_id TEXT,status TEXT,content_type TEXT,payload_json TEXT)")
        self.assertEqual(audit_release_states(db)["held_tasks"], [])


if __name__ == "__main__":
    unittest.main()
