"""Real files and diagnostic gate: partial audit writes must not authorize a review."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from content_quality.audit_recorder import AuditRecorder, AuditVersionError
from content_quality.models import ReviewRecord
from content_quality.release_gate import ReleaseGate


class AuditWriteCompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rec = AuditRecorder(Path(tmp.name) / "review")
        self.cid = "work-1"
        self.sha = "a" * 64
        self.folder = self.rec.root / self.cid

    def record(self, decision="PASS"):
        return ReviewRecord(self.cid, "article", 17, self.sha,
                            review_time="2026-12-18T09:00:00+08:00",
                            completed=True, final_decision=decision)

    def matching(self):
        return self.rec.latest_matching(self.cid, self.sha)

    def assert_gate_blocked(self):
        self.assertIsNone(self.matching())
        result = ReleaseGate(self.rec).check(content_id=self.cid, content_sha256=self.sha)
        self.assertFalse(result.ok)
        self.assertIn("review_record_exists", result.failed_check_names())

    def marker(self, entry):
        return Path(entry.path).with_suffix(".json.committed")

    def test_index_open_failure_blocks_latest_and_preserves_requested_version(self):
        first = self.rec.write(self.record())
        before = Path(first.path).read_bytes()
        index = self.rec.index_path
        backup = index.with_suffix(".backup")
        index.rename(backup)
        index.mkdir()
        pending = self.record()
        with self.assertRaises(OSError):
            self.rec.write(pending)
        self.assertEqual(pending.version, 17)
        index.rmdir()
        backup.rename(index)
        self.assert_gate_blocked()
        self.assertEqual(Path(first.path).read_bytes(), before)
        self.assertEqual(len(list(self.folder.glob("v*.json"))), 2)
        # A genuinely new completed review can recover; never mutate the old one.
        recovered = self.rec.write(self.record("REJECT"))
        self.assertEqual(recovered.version, 3)
        self.assertEqual(self.matching()["final_decision"], "REJECT")

    def test_index_sync_failure_never_publishes_completion(self):
        self.rec.write(self.record())
        inode = self.rec.index_path.stat()
        real_fsync = os.fsync

        def fail_index(fd):
            s = os.fstat(fd)
            if (s.st_dev, s.st_ino) == (inode.st_dev, inode.st_ino):
                raise OSError("injected index fsync failure")
            return real_fsync(fd)

        pending = self.record()
        with patch("content_quality.audit_recorder.os.fsync", side_effect=fail_index):
            with self.assertRaises(OSError):
                self.rec.write(pending)
        self.assertEqual(pending.version, 17)
        # The line may physically exist despite fsync failing.
        self.assertEqual(len(self.rec.index_entries()), 2)
        self.assert_gate_blocked()

    def test_commit_marker_missing_or_corrupted(self):
        entry = self.rec.write(self.record())
        marker = self.marker(entry)
        self.assertTrue(marker.is_file())
        raw = marker.read_bytes()
        marker.unlink()
        self.assert_gate_blocked()
        marker.write_bytes(raw[:-1])
        self.assert_gate_blocked()
        marker.write_bytes(raw)
        self.assertIsNotNone(self.matching())

    def test_record_change_cannot_reuse_commit_marker(self):
        entry = self.rec.write(self.record("REJECT"))
        path = Path(entry.path)
        path.write_bytes(path.read_bytes().replace(b'"final_decision": "REJECT"',
                                                   b'"final_decision": "PASS"'))
        self.assert_gate_blocked()

    def test_index_missing_or_conflicting(self):
        self.rec.write(self.record())
        index = self.rec.index_path
        raw = index.read_bytes()
        index.unlink()
        self.assert_gate_blocked()
        index.write_bytes(raw + raw)
        self.assert_gate_blocked()
        index.write_bytes(raw.replace(b'"decision": "PASS"', b'"decision": "REJECT"'))
        self.assert_gate_blocked()
        index.write_bytes(raw)
        self.assertIsNotNone(self.matching())

    def test_legacy_claimed_record_requires_index_but_not_new_marker(self):
        self.folder.mkdir()
        path = self.folder / "v001-old-aaaaaa.json"
        claim = f".v001-{self.sha}.claim"
        (self.folder / claim).touch()
        data = self.record().to_dict()
        data["version"] = 1
        data["_audit"] = {"append_only": True, "version_claim": claim}
        path.write_text(json.dumps(data), encoding="utf-8")
        index = self.rec.index_path
        self.assert_gate_blocked()
        index.write_text(json.dumps({"content_id": self.cid, "version": 1,
                                     "sha256": self.sha, "path": str(path),
                                     "decision": "PASS", "written_at": data["review_time"]}) + "\n",
                         encoding="utf-8")
        self.assertEqual(self.matching()["version"], 1)

    def test_new_claim_policy_cannot_be_downgraded_in_record(self):
        entry = self.rec.write(self.record())
        path = Path(entry.path)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("commit_policy", data["_audit"])
        del data["_audit"]["commit_policy"]
        path.write_text(json.dumps(data), encoding="utf-8")
        self.marker(entry).unlink()
        self.assert_gate_blocked()

    def test_torn_index_tail_blocks_new_commit_without_repair(self):
        self.rec.write(self.record())
        index = self.rec.index_path
        with index.open("ab") as fh:
            fh.write(b'{"broken":')
        before = index.read_bytes()
        pending = self.record()
        with self.assertRaises(AuditVersionError):
            self.rec.write(pending)
        self.assertEqual(pending.version, 17)
        self.assertTrue(index.read_bytes().startswith(before))
        self.assertEqual(len(list(self.folder.glob("*.committed"))), 1)
        self.assert_gate_blocked()

    def test_marker_link_failure_leaves_index_but_no_commit(self):
        self.rec.write(self.record())
        with patch("content_quality.audit_recorder.os.link", side_effect=OSError("link failed")):
            with self.assertRaises(OSError):
                self.rec.write(self.record())
        self.assertEqual(len(self.rec.index_entries()), 2)
        self.assertEqual(len(list(self.folder.glob("*.committed"))), 1)
        self.assert_gate_blocked()
        self.assertEqual(self.rec.write(self.record()).version, 3)
        self.assertIsNotNone(self.matching())

    def test_relocated_review_root_preserves_evidence(self):
        self.rec.write(self.record())
        root = self.rec.root.with_name("relocated")
        self.rec.root.rename(root)
        moved = AuditRecorder(root)
        self.assertEqual(moved.latest_matching(self.cid, self.sha)["version"], 1)

    def test_complete_index_json_without_newline_is_uncommitted(self):
        self.rec.write(self.record())
        index = self.rec.index_path
        index.write_bytes(index.read_bytes().rstrip(b"\n"))
        self.assert_gate_blocked()

    def test_child_exit_after_index_before_commit(self):
        self.rec.write(self.record())
        script = """
import os, sys
from content_quality.audit_recorder import AuditRecorder
from content_quality.models import ReviewRecord
r = AuditRecorder(sys.argv[1])
r._publish_commit = lambda *args: os._exit(71)
r.write(ReviewRecord('work-1', 'article', 17, 'a'*64, review_time='2026-12-18T09:00:00+08:00', completed=True, final_decision='PASS'))
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.rec.root)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        self.assertEqual(result.returncode, 71, result.stderr.decode(errors="replace"))
        self.assertEqual(len(self.rec.index_entries()), 2)
        self.assert_gate_blocked()
        self.assertEqual(self.rec.write(self.record()).version, 3)
        self.assertEqual(self.matching()["version"], 3)

    def test_independent_processes_keep_distinct_commits_and_index(self):
        self.rec.write(self.record())
        script = """
import sys
from content_quality.audit_recorder import AuditRecorder
from content_quality.models import ReviewRecord
r = AuditRecorder(sys.argv[1])
print(r.write(ReviewRecord('work-1', 'article', 17, 'a'*64, review_time='2026-12-18T09:00:00+08:00', completed=True, final_decision='PASS')).version)
"""
        children = []
        try:
            for _ in range(8):
                children.append(subprocess.Popen([sys.executable, "-B", "-c", script, str(self.rec.root)],
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            versions = []
            for child in children:
                out, err = child.communicate(timeout=15)
                self.assertEqual(child.returncode, 0, err.decode(errors="replace"))
                versions.append(int(out))
            self.assertEqual(sorted(versions), list(range(2, 10)))
            self.assertEqual(len(self.rec.index_entries()), 9)
            self.assertEqual(len(list(self.folder.glob("*.committed"))), 9)
            self.assertEqual(self.matching()["version"], 9)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate()

    def test_threaded_writes_keep_distinct_commits_and_index(self):
        errors, entries = [], []
        barrier = threading.Barrier(24)
        def worker():
            try:
                barrier.wait(timeout=10)
                entries.append(self.rec.write(self.record()))
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=worker) for _ in range(24)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(e.version for e in entries), list(range(1, 25)))
        self.assertTrue(all(self.marker(e).is_file() for e in entries))
        self.assertEqual(len(self.rec.index_entries()), 24)
        self.assertEqual(self.matching()["version"], 24)


if __name__ == "__main__":
    unittest.main()
