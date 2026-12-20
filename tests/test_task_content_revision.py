"""Persistent task identity using the real queue and isolated SQLite databases."""
import sqlite3
import tempfile
import threading
from contextlib import closing
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto import db_guard
from ttauto.queue import TaskQueue


class TaskContentRevisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.db"
        db_guard.mark_as_test(self.path)
        self.q = TaskQueue(self.path).init_db()
        self.addCleanup(self.q.close)
        self.task, _ = self.q.create_task(task_id="task-1", task_type="news", dedup_key="one",
                                          content_type="article", payload={"content": {"title": "A", "body": "one"}})

    def revision(self):
        return self.q.get_content_revision(self.task.task_id)

    def change(self, body):
        return self.q.update_status(self.task.task_id, "COLLECTED",
                                    payload={"content": {"body": body}})

    def test_restart_and_dedup_preserve_revision(self):
        first = self.revision()
        self.q.close()
        self.q = TaskQueue(self.path).init_db()
        self.addCleanup(self.q.close)
        duplicate, created = self.q.create_task(task_type="news", dedup_key="one")
        self.assertFalse(created)
        self.assertEqual(duplicate.task_id, self.task.task_id)
        self.assertEqual(self.revision(), first)
        self.assertEqual(first.ordinal, 1)
        self.assertEqual(self.revision().attempt_id("generate"), first.attempt_id("generate"))

    def test_metadata_status_and_retries_do_not_rotate(self):
        first = self.revision()
        self.q.update_status(self.task.task_id, "COLLECTED", payload={"generation": {"status": "retry"}})
        self.q.set_error(self.task.task_id, "transient")
        self.q.increment_attempts(self.task.task_id)
        self.q.update_status(self.task.task_id, "FAILED")
        self.assertEqual(self.revision(), first)
        self.assertNotEqual(first.attempt_id("generate"), first.attempt_id("review"))

    def test_real_content_change_and_aba_never_reuse_revision(self):
        a = self.revision()
        self.change("two")
        b = self.revision()
        self.change("one")
        c = self.revision()
        self.assertEqual([a.ordinal, b.ordinal, c.ordinal], [1, 2, 3])
        self.assertEqual(a.snapshot_sha256, c.snapshot_sha256)
        self.assertNotEqual(a.revision_id, c.revision_id)
        self.assertNotEqual(a.attempt_id("review"), c.attempt_id("review"))
        self.change("one")
        self.assertEqual(c, self.revision())

    def test_direct_sql_mutation_is_versioned_and_rollback_preserved(self):
        first = self.revision()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE tasks SET title='new title' WHERE task_id=?", (self.task.task_id,))
        second = self.revision()
        self.assertEqual(second.ordinal, 2)
        try:
            with self.q._tx():
                self.q.conn.execute("UPDATE tasks SET title='aborted' WHERE task_id=?", (self.task.task_id,))
                raise RuntimeError("abort")
        except RuntimeError:
            pass
        self.assertEqual(second, self.revision())
        self.assertNotEqual(first.snapshot_sha256, second.snapshot_sha256)

    def test_source_and_declared_type_are_material(self):
        a = self.revision()
        self.q.update_status(self.task.task_id, "COLLECTED", content_type="micro_post")
        b = self.revision()
        self.assertEqual(b.ordinal, a.ordinal + 1)
        self.assertEqual(b.content_type, "micro_post")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE tasks SET source_url='https://example.invalid/source' WHERE task_id=?", (self.task.task_id,))
        self.assertEqual(self.revision().ordinal, b.ordinal + 1)

    def test_corrupt_payload_cannot_issue_budget_identity(self):
        first = self.revision()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE tasks SET payload_json=? WHERE task_id=?",
                         ('{"content":{"body":"a","body":"b"}}', self.task.task_id))
        with self.assertRaises(ValueError):
            self.revision()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE tasks SET payload_json=? WHERE task_id=?",
                         ('{"content":{"title":"A","body":"one"}}', self.task.task_id))
        self.assertGreater(self.revision().ordinal, first.ordinal)

    def test_unknown_task_and_missing_content_type(self):
        self.assertIsNone(self.q.get_content_revision("missing"))
        task, _ = self.q.create_task(task_type="news", dedup_key="unknown")
        version = self.q.get_content_revision(task.task_id)
        with self.assertRaises(ValueError):
            version.attempt_id("generate")

    def test_concurrent_distinct_changes_have_monotonic_history(self):
        barrier = threading.Barrier(8)
        failures = []
        def worker(i):
            try:
                with TaskQueue(self.path) as q:
                    barrier.wait(timeout=10)
                    q.update_status(self.task.task_id, "COLLECTED", payload={"content": {"body": f"worker-{i}"}})
            except Exception as exc:
                failures.append(exc)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(failures, [])
        self.assertEqual(self.revision().ordinal, 9)
        rows = self.q.conn.execute("SELECT ordinal,revision_id FROM task_content_revisions WHERE task_id=? ORDER BY ordinal",
                                   (self.task.task_id,)).fetchall()
        self.assertEqual([r["ordinal"] for r in rows], list(range(1, 10)))
        self.assertEqual(len({r["revision_id"] for r in rows}), 9)

    def test_old_database_baseline_preserves_tasks_and_idempotent_migration(self):
        # Simulate an old queue before installing the new schema.
        old = self.path.with_name("old.db")
        db_guard.mark_as_test(old)
        from ttauto.queue.store import SCHEMA
        with closing(sqlite3.connect(old)) as conn, conn:
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO tasks(task_id,task_type,dedup_key,status,payload_json,created_at,updated_at,content_type) "
                         "VALUES ('legacy','news','legacy','READY','{}','old','old','article')")
        with TaskQueue(old) as q:
            q.init_db()
            first = q.get_content_revision("legacy")
            self.assertEqual(first.origin, "baseline")
            self.assertEqual(q.get_task("legacy").status, "READY")
            q.init_db()
            self.assertEqual(q.get_content_revision("legacy"), first)

    def test_sql_replacement_same_material_does_not_mint_a_new_identity(self):
        first = self.revision()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO tasks SELECT * FROM tasks WHERE task_id=?", (self.task.task_id,))
        self.assertEqual(self.revision(), first)
        with self.assertRaises(sqlite3.IntegrityError):
            self.q.conn.execute("UPDATE tasks SET task_id='changed' WHERE task_id=?", (self.task.task_id,))
        self.assertEqual(self.revision(), first)

    def test_revision_history_prohibits_update_delete_and_replace(self):
        first = self.revision()
        for sql in ("UPDATE task_content_revisions SET origin='change'",
                    "DELETE FROM task_content_revisions",
                    "INSERT OR REPLACE INTO task_content_revisions SELECT * FROM task_content_revisions"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                self.q.conn.execute(sql)
        self.assertEqual(self.revision(), first)

    def test_direct_append_cannot_mint_identity_without_material_change(self):
        first = self.revision()
        with self.assertRaises(sqlite3.IntegrityError):
            self.q.conn.execute("INSERT INTO task_content_revisions "
                                "SELECT task_id,ordinal+1,'r-' || lower(hex(randomblob(16))),snapshot_json,'change' "
                                "FROM task_content_revisions WHERE task_id=?", (self.task.task_id,))
        self.assertEqual(self.revision(), first)

    def test_corruption_wrapper_after_status_write_still_cannot_issue_identity(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE tasks SET payload_json='{' WHERE task_id=?", (self.task.task_id,))
        with self.assertRaises(ValueError):
            self.revision()
        self.q.update_status(self.task.task_id, "COLLECTED", payload={"note": "metadata"})
        self.assertIn("_raw", self.q.get_task(self.task.task_id).payload)
        with self.assertRaises(ValueError):
            self.revision()

    def test_read_only_legacy_schema_never_installs_versions(self):
        old = self.path.with_name("read-old.db")
        from ttauto.queue.store import SCHEMA
        with closing(sqlite3.connect(old)) as conn, conn:
            conn.executescript(SCHEMA)
        before = old.read_bytes()
        with TaskQueue(old, read_only=True) as q:
            q.init_db()
            self.assertEqual(q.stats()["total"], 0)
            with self.assertRaises(ValueError):
                q.get_content_revision("missing")
        self.assertEqual(old.read_bytes(), before)

    def test_schema_migration_failure_is_atomic(self):
        from ttauto.queue import content_revision as cr
        from ttauto.queue.store import SCHEMA
        old = self.path.with_name("migration-failure.db")
        db_guard.mark_as_test(old)
        with closing(sqlite3.connect(old)) as conn, conn:
            conn.executescript(SCHEMA)
        bad = dict(cr._SCHEMA)
        bad["broken_install"] = ("trigger", "CREATE TRIGGER invalid SQL")
        with TaskQueue(old) as q:
            with patch.object(cr, "_SCHEMA", bad):
                with self.assertRaises(sqlite3.OperationalError):
                    q.init_db()
            self.assertFalse(cr.schema_ready(q.conn))
            q.init_db()
            self.assertTrue(cr.schema_ready(q.conn))

    def test_real_budget_ledger_refuses_replay_and_unresolved_new_revision(self):
        from ttauto.budgeted_attempt import run_offline_attempt
        from ttauto.spend_budget import initialize, settle, snapshot
        path = self.path.with_name("cost.sqlite")
        initialize(path, "account", "envelope", 100)
        args = (path, "account", "envelope")
        calls = []
        def attempt(revision, authorized=True):
            return run_offline_attempt(*args, revision.attempt_id("generate"), "offline", 30,
                                       lambda: calls.append("offline") or "fixture",
                                       authorized=authorized)
        first = self.revision()
        attempt(first)
        self.q.close()
        self.q = TaskQueue(self.path).init_db()
        self.addCleanup(self.q.close)
        with self.assertRaisesRegex(ValueError, "already recorded"):
            attempt(self.revision())
        self.change("new draft")
        later = self.revision()
        with self.assertRaisesRegex(ValueError, "budget admission blocked"):
            attempt(later)
        self.assertEqual(calls, ["offline"])
        self.assertEqual(snapshot(*args)["unknown_count"], 1)
        settle(*args, first.attempt_id("generate"), actual_fen=10,
               bill_id="synthetic", evidence_ref="local:fixture")
        with self.assertRaisesRegex(ValueError, "authorization"):
            attempt(later, authorized=False)
        with self.assertRaisesRegex(ValueError, "already recorded"):
            attempt(first)
        attempt(later)
        self.assertEqual(calls, ["offline", "offline"])

    def test_identity_function_preserves_existing_domain_and_digest(self):
        import hashlib
        import json
        rev = self.revision()
        raw = json.dumps(["offline-task-attempt-v1", rev.task_id, rev.content_type,
                          rev.revision_id, "review"], separators=(",", ":")).encode("ascii")
        self.assertEqual(rev.attempt_id("review"), "task-v1-" + hashlib.sha256(raw).hexdigest())

    def test_partial_schema_refuses_to_invent_revision(self):
        self.revision()
        self.q.conn.execute("DROP TRIGGER task_content_revision_after_update")
        with self.assertRaises(ValueError):
            self.revision()
        with self.assertRaises(ValueError):
            self.q.init_db()


if __name__ == "__main__":
    unittest.main()
