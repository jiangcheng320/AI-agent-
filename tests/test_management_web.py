import http.client
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from threading import Thread
import unittest

from ttauto.management_web import Viewer
from test_management_html import fixture


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "snapshot.json"
        self.path.write_text(json.dumps(fixture()), encoding="utf-8")
        self.db = self.path.with_suffix(".sqlite")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE scheduler_state(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at TEXT NOT NULL)")
            db.execute("INSERT INTO scheduler_state VALUES('status','STOPPED','2026-12-16')")
        self.server = Viewer(self.path, self.db, port=0, password="a" * 43)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def request(self, path="/", method="GET", authorized=True, **headers):
        if authorized:
            headers.setdefault("Authorization", self.server.credential)
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request(method, path, headers=headers)
            r = conn.getresponse()
            return r.status, dict(r.getheaders()), r.read().decode("utf-8")

    def test_authenticated_real_http_and_read_only(self):
        before = self.path.read_bytes(), self.db.read_bytes()
        status, headers, body = self.request()
        self.assertEqual(status, 200)
        self.assertIn("¥9.00", body)
        self.assertIn("记录为已停止", body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(before, (self.path.read_bytes(), self.db.read_bytes()))
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_authentication_required(self):
        for options in ({"authorized": False}, {"Authorization": "Basic wrong"}):
            status, headers, body = self.request(**options)
            self.assertEqual(status, 401)
            self.assertIn("Basic", headers["WWW-Authenticate"])
            self.assertNotIn("¥9.00", body)
            self.assertNotIn(self.server.credential, body)

    def test_cross_origin_and_host_rejected(self):
        for headers in ({"Host": "example.invalid"}, {"Origin": "https://example.invalid"}, {"Sec-Fetch-Site": "cross-site"}, {"Content-Length": "1"}):
            self.assertEqual(self.request(**headers)[0], 403)

    def test_no_mutation_routes_or_file_access(self):
        before = self.path.read_bytes(), self.db.read_bytes()
        for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            self.assertEqual(self.request(method=method)[0], 405)
        for path in ("/snapshot.json", "/../snapshot.json", "/?password=bad", "/api/run"):
            self.assertEqual(self.request(path=path)[0], 404)
        self.assertEqual(before, (self.path.read_bytes(), self.db.read_bytes()))

    def test_refresh_reads_latest_saved_snapshot(self):
        self.assertIn("¥9.00", self.request()[2])
        doc = fixture()
        doc["sections"]["finance"]["data"]["declared_reconciled_net_fen"] = -101
        self.path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertIn("−¥1.01", self.request()[2])
        self.path.unlink()
        status, _, body = self.request()
        self.assertEqual(status, 503)
        self.assertNotIn(str(self.path), body)

    def test_bad_snapshot_no_raw_error_or_permissions(self):
        for raw in ('{"schema":"a","schema":"b"}', 'bad json', json.dumps(dict(fixture(), action_authorized=True))):
            self.path.write_text(raw, encoding="utf-8")
            status, _, body = self.request()
            self.assertEqual(status, 503)
            self.assertEqual(body, "Snapshot unavailable or invalid")

    def test_weak_password_and_invalid_port(self):
        for options in ({"password": "weak"}, {"port": True}, {"stale_seconds": 0}):
            args = dict(port=0, password="b" * 43, **{k:v for k,v in options.items() if k not in ("port", "password")})
            args.update(options)
            with self.assertRaises(ValueError):
                Viewer(self.path, **args)


if __name__ == "__main__":
    unittest.main()
