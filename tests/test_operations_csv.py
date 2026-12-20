import io
import json
from pathlib import Path
import unittest
from contextlib import redirect_stdout, redirect_stderr

from ttauto.operations_csv import convert, main

ROOT = Path(__file__).resolve().parents[1] / "docs/examples"
T = (ROOT / "traffic_demo.csv").read_text(encoding="utf-8")
L = (ROOT / "ledger_demo.csv").read_text(encoding="utf-8")
DATE = "2026-12-15"


def review(t=T, l=L, complete=True):
    coverage = dict(revenue_evidence="demo-r", cost_evidence="demo-c") if complete else {}
    return convert(t.encode("utf-8-sig"), l.encode(), account="demo", start=DATE, end=DATE, **coverage)["review"]


class CsvTests(unittest.TestCase):
    def test_work_and_account_boundaries(self):
        result = review()
        self.assertEqual(result["account_declared_reconciled_net_fen"], 100)
        row, = result["works"]
        self.assertEqual(row["work_id"], "001")
        self.assertEqual(row["interval_traffic"], 100)
        self.assertEqual(row["declared_attributed_balance_fen"], 109)
        self.assertFalse(result["action_authorized"])
        self.assertFalse(result["source_authenticity_verified"])
        self.assertTrue(row["traffic_evidence"]["start"].startswith("sha256:"))

    def test_unknown_is_not_zero(self):
        for change in ("估算,0.20", "未知,"):
            report = review(l=L.replace("实账,0.20", change))
            self.assertIsNone(report["account_declared_reconciled_net_fen"])
            self.assertIsNone(report["works"][0]["declared_attributed_balance_fen"])
        self.assertIsNone(review(complete=False)["account_declared_reconciled_net_fen"])

    def test_invalid_money(self):
        for amount in ("1e2", "-10", "1.234", "", "=1+1", "NaN", " 1"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                review(l=L.replace("1.29", amount))

    def test_ambiguous_or_inconsistent_data(self):
        for traffic in (T.replace("展现量", "阅读量"), T.replace("001", "1E20"),
                        T.replace("demo", "other"), T.replace("+08:00", ""),
                        T.replace(",112,", ",1万,"), T.replace(",112,", ",112,,"),
                        T + T.splitlines()[1].replace(",12,", ",15,")):
            with self.assertRaises(ValueError):
                review(t=traffic)
        for ledger in (L + L.splitlines()[1], L.replace("demo", "other"),
                       L.replace("2026-12-15", "2026-12-01"), L.replace("收入", "成本")):
            with self.assertRaises(ValueError):
                review(l=ledger)

    def test_missing_or_reversed_counter(self):
        self.assertEqual(review(T.replace(",112,", ",9,"))["works"][0]["traffic_status"], "counter_decreased")
        self.assertIsNone(review(T.rsplit("\n", 2)[0])["works"][0]["interval_traffic"])

    def test_cli_codes(self):
        args = [str(ROOT / "traffic_demo.csv"), str(ROOT / "ledger_demo.csv"),
                "--account", "demo", "--start", DATE, "--end", DATE]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 1)
            self.assertIsNone(json.loads(out.getvalue())["account_declared_reconciled_net_fen"])
            self.assertEqual(main(args + ["--revenue-evidence", "r", "--cost-evidence", "c", "--include-inputs"]), 0)
            self.assertEqual(main(args + ["--account", "wrong"]), 2)


class TaskAttributionTests(unittest.TestCase):
    """Anonymized inputs test cost mapping, not a real platform receipt."""
    def setUp(self):
        import hashlib
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest_path = self.root / "draft-manifest.json"
        name = "micro_post-" + hashlib.sha256(b"task001").hexdigest()[:24] + ".md"
        self.draft = self.root / name
        self.draft.write_bytes("历史合格样稿".encode())
        self.sha = hashlib.sha256(self.draft.read_bytes()).hexdigest()
        self.item = dict(task_id="task001", revision_id="rev001", draft_sha256=self.sha,
                         snapshot_sha256="a" * 64, content_type="micro_post", file_name=name,
                         exported_at="2026-12-14T08:00:00+08:00")
        self.manifest_path.write_text(json.dumps(dict(schema="draft-export-v1", count=1,
            items=[self.item], real_publish_executed=False)), encoding="utf-8")
        self.header = "账号ID,任务ID,稿件版本ID,草稿SHA256,作品ID,体裁,发布状态,发布时间,回执证据\n"
        self.link = ("demo,task001,rev001," + self.sha
                     + ",001,微头条,已发布,2026-12-14T09:00:00+08:00,模拟观察\n")
        self.ledger = ("账号ID,作品ID,日期,来源,流水号,类别,状态,金额元,任务ID\n"
                       "demo,001,2026-12-15,模拟结算,R1,收入,实账,1.29,\n"
                       "demo,,2026-12-15,模拟模型,C1,成本,实账,0.20,task001\n"
                       "demo,,2026-12-15,模拟固定费用,C2,成本,实账,0.09,\n")

    def convert(self, *, links=None, ledger=None, traffic=T, use_links=True, complete=True):
        args = {"draft_manifest": self.manifest_path,
                "work_links": (self.header + (links if links is not None else self.link)).encode()} if use_links else {}
        coverage = dict(revenue_evidence="demo-r", cost_evidence="demo-c") if complete else {}
        return convert(traffic.encode(), (ledger if ledger is not None else self.ledger).encode(),
                       account="demo", start=DATE, end=DATE, **coverage, **args)

    def test_real_task_cost_join_and_account_balance(self):
        result = self.convert()
        row, = result["review"]["works"]
        self.assertEqual(row["manual_work_link"]["task_id"], "task001")
        self.assertEqual(row["manual_work_link"]["work_id"], "001")
        self.assertEqual(row["declared_attributed_balance_fen"], 109)
        self.assertEqual(result["review"]["account_declared_reconciled_net_fen"], 100)
        self.assertEqual(result["finance"]["records"][1]["work_id"], "001")
        self.assertFalse(result["review"]["local_task_attribution"]["platform_identity_verified"])
        self.assertFalse(result["review"]["action_authorized"])

    def test_unconfirmed_and_failed_task_costs_stay_unallocated(self):
        for status in ("审核中", "未知", "未发布"):
            with self.subTest(status=status):
                pending = self.link.replace("已发布,2026-12-14T09:00:00+08:00", status + ",")
                result = self.convert(links=pending)
                row, = result["review"]["works"]
                self.assertIsNone(row["manual_work_link"])
                self.assertIsNone(row["declared_attributed_balance_fen"])
                self.assertEqual(result["review"]["account_declared_reconciled_net_fen"], 100)
                self.assertEqual(result["review"]["local_task_attribution"]["unallocated_task_cost_rows"], 1)
        result = self.convert(ledger=self.ledger.replace("0.20,task001", "0.20,failed-task"))
        self.assertIsNone(result["finance"]["records"][1]["work_id"])
        self.assertEqual(result["review"]["account_declared_reconciled_net_fen"], 100)
        self.assertEqual(self.convert(use_links=False)["review"]["local_task_attribution"]["unallocated_task_cost_rows"], 1)

    def test_unknown_total_and_estimates_not_zero(self):
        for state in ("未知,", "估算,0.20"):
            result = self.convert(ledger=self.ledger.replace("实账,0.20", state))
            self.assertIsNone(result["review"]["account_declared_reconciled_net_fen"])
            self.assertIsNone(result["review"]["works"][0]["declared_attributed_balance_fen"])
        self.assertIsNone(self.convert(complete=False)["review"]["account_declared_reconciled_net_fen"])

    def test_reject_conflicting_or_duplicate_observations(self):
        for bad in (self.link * 2, self.link.replace("demo,", "other,"),
                    self.link.replace("rev001", "rev002"), self.link.replace("task001", "wrong"),
                    self.link.replace(self.sha, "b" * 64),
                    self.link.replace("09:00:00", "07:00:00"),
                    self.link.replace("2026-12-14T09", "2026-12-16T00"),
                    self.link.replace("001,微头条", ",微头条"),
                    self.link.replace("已发布", "未知")):
            with self.subTest(link=bad), self.assertRaises(ValueError):
                self.convert(links=bad)
        for ledger in (self.ledger.replace("demo,,2026-12-15,模拟模型", "demo,002,2026-12-15,模拟模型"),
                       self.ledger.replace("收入,实账,1.29,", "收入,实账,1.29,task001"),
                       self.ledger + self.ledger.splitlines()[2] + "\n"):
            with self.assertRaises(ValueError):
                self.convert(ledger=ledger)
        with self.assertRaises(ValueError):
            self.convert(traffic=T.replace("微头条", "文章"))

    def test_duplicate_remote_id_across_distinct_tasks_refused(self):
        import hashlib
        name = "micro_post-" + hashlib.sha256(b"task002").hexdigest()[:24] + ".md"
        (self.root / name).write_bytes(self.draft.read_bytes())
        second = dict(self.item, task_id="task002", revision_id="rev002", file_name=name)
        self.manifest_path.write_text(json.dumps(dict(schema="draft-export-v1", count=2,
            items=[self.item, second], real_publish_executed=False)), encoding="utf-8")
        duplicate = self.link + self.link.replace("task001", "task002").replace("rev001", "rev002")
        with self.assertRaisesRegex(ValueError, "作品ID重复"):
            self.convert(links=duplicate)

    def test_publication_chronology_preserves_zero_baseline_and_prior_cost(self):
        link = self.link.replace("2026-12-14T09", "2026-12-15T09")
        with self.assertRaisesRegex(ValueError, "非零流量"):
            self.convert(links=link)
        traffic = T.replace("100,12,,1,0,0,0", "0,0,,0,0,0,0")
        self.assertEqual(self.convert(links=link, traffic=traffic)["review"]
                         ["account_declared_reconciled_net_fen"], 100)
        with self.assertRaisesRegex(ValueError, "收入日期早于"):
            self.convert(ledger=self.ledger.replace("001,2026-12-15", "001,2026-12-13"))

    def test_original_draft_and_manifest_must_match(self):
        self.draft.write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "草稿文件"):
            self.convert()

    def test_cli_and_legacy_pairing(self):
        t, l, links = (self.root / n for n in ("t.csv", "l.csv", "links.csv"))
        t.write_text(T, encoding="utf-8")
        l.write_text(self.ledger, encoding="utf-8")
        links.write_text(self.header + self.link, encoding="utf-8")
        args = [str(t), str(l), "--account", "demo", "--start", DATE, "--end", DATE,
                "--revenue-evidence", "r", "--cost-evidence", "c", "--draft-manifest",
                str(self.manifest_path)]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(args + ["--work-links", str(links)]), 0)
            self.assertEqual(json.loads(out.getvalue())["account_declared_reconciled_net_fen"], 100)
            self.assertEqual(main(args), 2)
