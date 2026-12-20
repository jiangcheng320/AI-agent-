import hashlib
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest

from ttauto.evidence_audit import audit, main
from test_operations import inputs


def encode(value):
    return json.dumps(value).encode("utf-8")


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.f, self.m = inputs()
        self.fb, self.mb = encode(self.f), encode(self.m)
        self.manifest = dict(schema="operations-evidence-v1", account_id="a",
                             finance_sha256=self.sha(self.fb), metrics_sha256=self.sha(self.mb),
                             objects={}, receipts={})
        refs = {r["evidence_ref"] for r in self.f["records"] + self.m["snapshots"]}
        refs.update(v["evidence_ref"] for v in self.f["coverage"].values())
        for ref in refs:
            self.put(ref, ref.encode())
        for work in ("w1", "w2"):
            self.receipt(work)

    @staticmethod
    def sha(data):
        return hashlib.sha256(data).hexdigest()

    def put(self, ref, data):
        digest = self.sha(data)
        (self.root / digest).write_bytes(data)
        self.manifest["objects"][ref] = digest
        return digest

    def receipt(self, work, **changes):
        value = dict(schema="work-receipt-v1", account_id="a", remote_id=work,
                     task_id="task-" + work, content_type="micro_post", status="PUBLISHED",
                     dry_run=False, origin="platform_export", published_at="2026-12-14T08:00:00+08:00")
        value.update(changes)
        ref = "receipt:" + work
        self.put(ref, encode(value))
        self.manifest["receipts"][work] = ref

    def run_audit(self):
        return audit(self.fb, self.mb, self.manifest, self.root)

    def checked(self):
        return self.run_audit()["local_evidence_audit"]

    def test_complete_local_match_not_authenticity(self):
        report = self.run_audit()
        checked = report["local_evidence_audit"]
        self.assertTrue(checked["all_required_digests_match"])
        self.assertTrue(checked["all_supplied_work_receipts_match"])
        for key in ("source_authenticity_verified", "work_identity_verified", "strategy_eligible"):
            self.assertFalse(report[key])
        self.assertFalse(checked["manifest_authenticity_verified"])

    def test_snapshot_tamper(self):
        self.fb += b" "
        with self.assertRaisesRegex(ValueError, "snapshot digest mismatch"):
            self.run_audit()

    def test_evidence_tamper(self):
        ref = "local:example"
        (self.root / self.manifest["objects"][ref]).write_bytes(b"tampered")
        self.assertEqual(self.checked()["references"][ref], "digest_mismatch")

    def test_missing_and_unmanifested(self):
        ref = "local:example"
        (self.root / self.manifest["objects"][ref]).unlink()
        self.assertEqual(self.checked()["references"][ref], "missing_or_unreadable")
        del self.manifest["objects"][ref]
        self.assertEqual(self.checked()["references"][ref], "not_manifested")

    def test_receipt_mismatch_or_fixture(self):
        for changes in (dict(remote_id="other"), dict(account_id="other"), dict(dry_run=True),
                        dict(origin="fixture"), dict(content_type="video"), dict(status="UNKNOWN"),
                        dict(published_at="2027-01-01T00:00:00Z")):
            self.receipt("w1", **changes)
            self.assertEqual(self.checked()["work_receipts"]["w1"]["status"], "receipt_not_consistent")

    def test_conflicting_task_mapping(self):
        self.receipt("w2", task_id="task-w1")
        result = self.checked()
        self.assertEqual(result["work_receipts"]["w1"]["status"], "conflicting_task_identity")
        self.assertFalse(result["all_supplied_work_receipts_match"])

    def test_missing_receipt(self):
        del self.manifest["receipts"]["w1"]
        self.assertEqual(self.checked()["work_receipts"]["w1"]["status"], "missing_receipt")

    def test_bad_manifest(self):
        self.manifest["objects"]["local:example"] = "../escape"
        with self.assertRaises(ValueError):
            self.run_audit()

    def test_symlink_not_read(self):
        ref = "local:example"
        path = self.root / self.manifest["objects"][ref]
        path.unlink()
        target = self.root / "target"
        target.write_bytes(ref.encode())
        try:
            path.symlink_to(target)
        except OSError:
            self.skipTest("symlink unavailable")
        self.assertEqual(self.checked()["references"][ref], "missing_or_unreadable")

    def test_cli(self):
        a, b, m = (self.root / name for name in ("f.json", "m.json", "manifest.json"))
        a.write_bytes(self.fb)
        b.write_bytes(self.mb)
        m.write_bytes(encode(self.manifest))
        argv = [str(p) for p in (a, b, m, self.root)]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 0)
        self.assertFalse(json.loads(out.getvalue())["strategy_eligible"])
        del self.manifest["receipts"]["w1"]
        m.write_bytes(encode(self.manifest))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(argv), 1)
        a.write_bytes(self.fb + b" ")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(argv), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
