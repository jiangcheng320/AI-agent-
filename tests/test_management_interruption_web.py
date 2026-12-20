"""Real loopback HTTP: audit files, saved snapshot, authentication and rendering."""
import http.client
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path, WindowsPath
from threading import Thread

from ttauto.management_interruption import interruption_section
from ttauto.management_web import Viewer
from ttauto.reports.atomic_files import atomic_write_text
from ttauto.reports.interruption import save_interruption_audit


class InterruptionWebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'snapshot.json'
        self.db = self.root / ('state%3F#.db' if isinstance(self.root, WindowsPath) else 'state?#.db')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE scheduler_state(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at TEXT NOT NULL)')
            db.execute("INSERT INTO scheduler_state VALUES('status','STOPPED','2026-12-18')")
        self.event = save_interruption_audit({'run_id': 'private-run'}, event='OWNERSHIP_LOST', report_dir=self.root)
        self.save_snapshot()
        self.server = Viewer(self.path, self.db, port=0, password='x' * 43)
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(5)
        self.server.server_close()
        self.assertFalse(self.thread.is_alive())

    def save_snapshot(self, **changes):
        doc = dict(schema='management-snapshot-v1', generation_day='2026-12-18',
                   start_date='2026-12-18', end_date='2026-12-18', read_only=True,
                   publish_authorized=False, payment_authorized=False, action_authorized=False,
                   sections={}, alerts=[], interruption_audit=interruption_section(self.root))
        doc.update(changes)
        atomic_write_text(self.path, json.dumps(doc))

    def request(self, method='GET', path='/', auth=True, headers=()):
        with closing(http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)) as conn:
            conn.putrequest(method, path, skip_host=True)
            if not any(k.lower() == 'host' for k, _ in headers):
                conn.putheader('Host', self.server.authority)
            if auth:
                conn.putheader('Authorization', self.server.credential)
            for k, v in headers:
                conn.putheader(k, v)
            conn.endheaders()
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode('utf-8')

    def test_authenticated_audit_and_runtime_are_read_only(self):
        paths = (self.path, self.db, self.event)
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
        status, headers, page = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(self.server.server_address[0], '127.0.0.1')
        self.assertIn('<dt>实例权限失效</dt><dd>1</dd>', page)
        self.assertIn('记录为已停止', page)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertNotIn('private-run', page)
        self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths])

    def test_auth_and_cross_origin_rejected(self):
        self.assertEqual(self.request(auth=False)[0], 401)
        self.assertEqual(self.request(auth=False, headers=[('Authorization', 'Basic wrong')])[0], 401)
        for headers in ([('Host', 'example.invalid')], [('Origin', 'https://example.invalid')],
                        [('Sec-Fetch-Site', 'cross-site')], [('Authorization', self.server.credential)]):
            with self.subTest(headers=headers):
                self.assertIn(self.request(headers=headers)[0], (401, 403))

    def test_ambiguous_or_non_origin_fetch_metadata_is_refused(self):
        for values in (['same-origin', 'cross-site'], ['same-origin', 'same-origin'],
                       ['same-site'], ['unrecognized']):
            with self.subTest(values=values):
                self.assertEqual(self.request(headers=[('Sec-Fetch-Site', v) for v in values])[0], 403)
        for value in ('same-origin', 'none'):
            self.assertEqual(self.request(headers=[('Sec-Fetch-Site', value)])[0], 200)

    def test_refresh_after_audit_change_requires_new_saved_snapshot(self):
        self.event.write_text('{', encoding='utf-8')
        (self.event.parent.parent / 'event-pending').mkdir()
        self.assertIn('<dt>结构有效事件</dt><dd>1</dd>', self.request()[2])
        self.save_snapshot()
        status, _, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('<dt>无效事件记录</dt><dd>1</dd>', page)
        self.assertIn('<dt>未完成事件记录</dt><dd>1</dd>', page)
        self.assertIn('中断审计存在无效记录', page)
        self.assertIn('中断审计存在未完成记录', page)
        self.assertEqual(self.event.read_text(encoding='utf-8'), '{')

    def test_untrusted_saved_section_is_not_rendered_as_valid(self):
        section = interruption_section(self.root)
        section['data']['publish_authorized'] = True
        self.save_snapshot(interruption_audit=section)
        status, _, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('中断审计数据不可用', page)
        self.assertNotIn('<dt>扫描条目总数</dt>', page)
        self.save_snapshot(action_authorized=True)
        self.assertEqual(self.request()[0], 503)

    def test_no_mutation_or_private_file_route(self):
        before = self.path.read_bytes(), self.db.read_bytes(), self.event.read_bytes()
        for method in ('POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'):
            self.assertEqual(self.request(method=method)[0], 405)
        for path in ('/snapshot.json', '/interruption-audit/event.json', '/?refresh=1'):
            self.assertEqual(self.request(path=path)[0], 404)
        self.assertEqual(before, (self.path.read_bytes(), self.db.read_bytes(), self.event.read_bytes()))

    def test_invalid_snapshot_does_not_leak_contents(self):
        for raw in ('{"schema":"private","schema":"duplicate"}', 'not JSON'):
            self.path.write_text(raw, encoding='utf-8')
            status, _, page = self.request()
            self.assertEqual(status, 503)
            self.assertEqual(page, 'Snapshot unavailable or invalid')
        self.path.unlink()
        self.assertEqual(self.request()[0], 503)


if __name__ == '__main__':
    unittest.main()
