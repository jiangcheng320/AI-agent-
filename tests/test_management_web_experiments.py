"""Real loopback HTTP checks for saved strategy observation snapshots."""
import http.client
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Thread

from ttauto.management_web import Viewer


def fixture():
    return {"schema": "management-snapshot-v1", "generation_day": "2026-12-15",
            "start_date": "2026-12-18", "end_date": "2026-12-20",
            "read_only": True, "publish_authorized": False, "payment_authorized": False,
            "action_authorized": False, "sections": {
                "production": {"status": "READ_OK", "data": {"task_count": 3, "held_release_count": 1}},
                "finance": {"status": "READ_OK", "data": {"declared_reconciled_net_fen": -90,
                    "work_review": {"status": "READ_OK", "action_authorized": False, "period_count": 3,
                                    "archived_period_coverage_complete": True, "work_period_counts": {
                                        "REVIEW_NEGATIVE_ATTRIBUTED_BALANCE": 6}}}},
                "budget": {"status": "READ_OK", "data": {"budget_snapshot": {"cap_fen": 100}}},
                "strategy": {"status": "READ_OK", "data": {"review_signals_by_type": []}}},
            "alerts": ["EXPERIMENT_STOP_REVIEW"],
            "experiment_review": {"status": "READ_OK", "data": {
                "proposal_count": 1, "action_authorized": False, "implementation_verified": False,
                "signal_counts": {"REVIEW_STOP": 1, "REVIEW_NONDECLINING_BALANCE": 0,
                                  "INSUFFICIENT_OBSERVATION": 0},
                "declared_cost_change_counts": {"DECREASED": 0, "UNCHANGED": 1, "INCREASED": 0, "UNKNOWN": 0},
                "private_extra": "private-proposal-id-should-not-render"}}}


class ExperimentWebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "snapshot.json"
        self.doc = fixture()
        self.save()
        self.db = self.path.with_suffix(".sqlite")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE scheduler_state(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT)")
            db.execute("INSERT INTO scheduler_state VALUES('status','STOPPED','2026-12-16')")
        self.server = Viewer(self.path, self.db, port=0, password="a" * 43)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def save(self):
        self.path.write_text(json.dumps(self.doc), encoding="utf-8")

    def request(self, *, authorized=True, method="GET", path="/", **headers):
        if authorized:
            headers.setdefault("Authorization", self.server.credential)
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request(method, path, headers=headers)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode("utf-8")

    def test_real_http_all_panels_and_database_read_only(self):
        before = self.path.read_bytes(), self.db.read_bytes()
        status, headers, body = self.request()
        self.assertEqual(status, 200)
        for value in ("内容生产", "经营财务", "预算控制", "策略复核", "作品经营复核", "经营策略观察",
                      "记录为已停止", "存在需要停止复核的策略", "−¥0.90",
                      "<dt>建议停止复核</dt><dd>1</dd>", "<dt>声明成本不变方案</dt><dd>1</dd>"):
            self.assertIn(value, body)
        self.assertNotIn("private-proposal-id-should-not-render", body)
        self.assertNotIn("<script", body)
        self.assertNotIn("<form", body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(before, (self.path.read_bytes(), self.db.read_bytes()))

    def test_auth_and_origin_protect_new_panel(self):
        for kwargs, expected in (({"authorized": False}, 401), ({"Authorization": "Basic bad"}, 401),
                                 ({"Origin": "https://example.invalid"}, 403),
                                 ({"Host": "example.invalid"}, 403), ({"Sec-Fetch-Site": "cross-site"}, 403)):
            with self.subTest(kwargs=kwargs):
                status, _, body = self.request(**kwargs)
                self.assertEqual(status, expected)
                self.assertNotIn("经营策略观察", body)
                self.assertNotIn(self.server.credential, body)

    def test_refresh_incomplete_and_legacy_snapshot(self):
        self.assertIn("<dt>建议停止复核</dt><dd>1</dd>", self.request()[2])
        self.doc["experiment_review"] = {"status": "UNAVAILABLE_OR_INVALID", "data": None}
        self.doc["alerts"] = ["EXPERIMENT_REVIEW_UNAVAILABLE"]
        self.save()
        status, _, body = self.request()
        self.assertEqual(status, 200)
        self.assertIn("策略观察数据不可用", body)
        self.assertNotIn("<dt>建议停止复核</dt><dd>1</dd>", body)
        self.doc.pop("experiment_review")
        self.doc["alerts"] = []
        self.save()
        self.assertNotIn("经营策略观察", self.request()[2])

    def test_invalid_permissions_and_duplicate_keys(self):
        for raw in ('{"schema":"a","schema":"b"}', json.dumps(dict(self.doc, action_authorized=True)),
                    '{"experiment_review":{"data":NaN}}'):
            self.path.write_text(raw, encoding="utf-8")
            status, _, body = self.request()
            self.assertEqual(status, 503)
            self.assertEqual(body, "Snapshot unavailable or invalid")

    def test_no_mutation_or_file_routes(self):
        before = self.path.read_bytes(), self.db.read_bytes()
        for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            self.assertEqual(self.request(method=method)[0], 405)
        for path in ("/snapshot.json", "/api/run", "/?proposal=1"):
            self.assertEqual(self.request(path=path)[0], 404)
        self.assertEqual(before, (self.path.read_bytes(), self.db.read_bytes()))

    def test_nested_unexpected_authority_hides_counts(self):
        self.doc["experiment_review"]["data"].update(action_authorized=True, proposal_count=98765)
        self.save()
        status, _, body = self.request()
        self.assertEqual(status, 200)
        self.assertIn("经营策略观察", body)
        self.assertIn("数据不可用或无效", body)
        self.assertNotIn("98,765", body)


if __name__ == "__main__":
    unittest.main()
