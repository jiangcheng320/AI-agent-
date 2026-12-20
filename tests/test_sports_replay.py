"""Historical single-draft replay, with no live HTTP or model calls.

Only transport, model response and time are substituted. The real queue,
generation service, reviewer, scheduler, media registry and export gate run.
"""
import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from content_quality import hot_selector, seal_key, topic_gate
from content_quality.release_gate import ReleaseGate
from ttauto import cli, db_guard, timeutil
from ttauto.collector.http import HttpResult
from ttauto.collector.news import NewsCollectorService, enqueue_news_result
from ttauto.config import load_config
from ttauto.drafts import export_ready_drafts
from ttauto.queue import TaskQueue, topic_review
from ttauto.scheduler.runner import DailyRunner
from ttauto.writer.model_client import MockModelClient
from ttauto.writer.service import ContentGenerationService


# Hand-written mock response for a historical source, not a model output or
# currently eligible news item. No fabricated publisher result or fee.
SAMPLE = {
    "opening": "皮划艇马拉松收官赛，看点不只在速度。",
    "body": (
        "据央视网体育报道，中国皮划艇马拉松公开赛总决赛在四川遂宁举行。"
        "这项赛事把水上运动与当地的观音湖水域联系起来，运动员在开放水域比拼，"
        "群众性赛事也让更多人有机会认识皮划艇运动。\n\n"
        "观看这类比赛时，可以关注选手划桨节奏和长距离项目的耐力特点，"
        "理解运动员如何维持稳定的表现。皮划艇不仅适合关注竞赛本身，"
        "还能帮助观众了解水上运动与举办地自然环境之间的联系。"
        "相比单纯追踪比赛结果，这些角度也值得留意。"
    ),
    "tags": ["皮划艇", "体育"],
}


class SportsReplayTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.clock = datetime.fromisoformat("2026-11-22T05:00:00+08:00")
        # Do not modify archival timestamps or fake check results: run the
        # original checks against the recorded historical clock.
        def now(tz_name=None):
            return self.clock.astimezone(timeutil.get_tz(tz_name))

        stack.enter_context(patch.object(timeutil, "now", side_effect=now))
        stack.enter_context(patch("ttauto.scheduler.runner.now", side_effect=now))
        for module, name in [(topic_gate, "evaluate_freshness"),
                             (hot_selector, "screen_topic")]:
            original = getattr(module, name)
            def call(*args, original=original, **kwargs):
                return original(*args, **{**kwargs, "now": kwargs.get("now") or self.clock})
            stack.enter_context(patch.object(module, name, side_effect=call))
        review_clock = topic_review._review_clock
        stack.enter_context(patch.object(
            topic_review, "_review_clock", side_effect=lambda now=None: review_clock(now or self.clock)))
        stack.enter_context(patch.dict("os.environ", {"TTAUTO_SEAL_KEY_DIR": str(self.root / "seal")}))
        seal_key.reset_cache()
        stack.callback(seal_key.reset_cache)
        # Refuse external transport even if an unintended path is reached.
        stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("unexpected network")))
        stack.enter_context(patch("ttauto.media.ark_image_generator.build_illustrator", return_value=None))
        stack.enter_context(patch("ttauto.media.ark_vision.build_vision_backend", return_value=None))
        stack.enter_context(patch("ttauto.reports.generator.REPORTS_DIR", self.root / "reports"))
        self.cfg = load_config(Path(__file__).resolve().parents[1] / "config.yaml", use_env=False)
        self.cfg.database.path = str(self.root / "tasks.db")
        self.cfg.quality.audit_dir = str(self.root / "audit")
        self.cfg.media.dir = str(self.root / "media")
        db_guard.mark_as_test(self.cfg.database.path)
        self.q = stack.enter_context(TaskQueue(self.cfg.database.path).init_db())
        self.registry, self.media = cli._build_media_service(self.cfg)
        stack.callback(self.registry.close)

        root = Path(__file__).parent / "fixtures/cctv_snapshots"
        routes = {}
        for item in json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))["files"]:
            if item["source"] == "cctv_sports":
                data = (root / item["fixture"]).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["fixture_sha256"])
                routes[item["url"]] = data

        class Offline:
            def get(self, url, *, allow_redirects=True):
                if allow_redirects:
                    raise AssertionError("unexpected redirect policy")
                return HttpResult(url=url, status=200, content_type="text/html",
                                  body=routes[url], elapsed_seconds=0.01, final_url="")

        src = next(s for s in self.cfg.news.sources if s.name == "cctv_sports")
        result = NewsCollectorService(http=Offline(), min_content_length=120,
                                      sleeper=lambda _: None).collect([src], limit=1)
        self.assertEqual(enqueue_news_result(self.q, result)["enqueued"], 1)
        self.task = self.q.list_tasks()[0]
        self.assertIn("皮划艇", self.task.title)

    def run_sample(self, response):
        client = MockModelClient([response])
        runner = DailyRunner(self.cfg, self.q, ContentGenerationService(client),
                             media_registry=self.registry, media_service=self.media)
        runner.pipeline.now = self.clock.isoformat()
        report = runner.run_once(collect=False, content_types=["micro_post"], max_calls=1,
                                 max_tasks=1, eligible_only=True)
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual(len(client.calls), 1)
        self.assertFalse(report.real_publish_executed)
        self.assertEqual(report.published_today, 0)
        if self.q.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='publish_ledger'").fetchone():
            self.assertEqual(self.q.conn.execute("SELECT COUNT(*) FROM publish_ledger").fetchone()[0], 0)
        self.assertEqual(report.topic_review_pass, 1)
        self.assertEqual(len(report.outcomes), 1)
        self.assertEqual(report.outcomes[0]["task_id"], self.task.task_id)
        self.assertEqual(report.generated_ok, 1)
        saved_report = self.root / "reports" / f"scheduler-{report.run_id}.json"
        self.assertEqual(json.loads(saved_report.read_text(encoding="utf-8")), report.to_dict())
        for md in [saved_report.with_suffix(".md"), self.root / "reports" / "daily-2026-11-22.md"]:
            text = md.read_text(encoding="utf-8")
            self.assertIn("当日新入库新闻", text)
            self.assertIn("本次内容审核：通过 " + str(report.review_pass), text)
        self.gate = ReleaseGate(runner.review_orchestrator.recorder, task_queue=self.q,
                                media_registry=self.registry,
                                require_media_types=self.cfg.media.require_media_for,
                                publish_daily_cap=self.cfg.limits.publish_daily_cap)
        seal_key.load(force=True)
        return report, self.q.get_task(self.task.task_id)

    def test_historical_micro_post_reaches_export_and_expires(self):
        report, task = self.run_sample(SAMPLE)
        self.assertEqual(task.status, "READY", report.outcomes)
        result = self.gate.check_by_task_id(task.task_id)
        self.assertTrue(result.trusted)
        self.assertTrue(result.ok, result.failed_check_names())
        exported = export_ready_drafts(self.q, self.root / "export", gate=self.gate)
        self.assertEqual(exported["count"], 1)
        self.assertEqual(exported["items"][0]["task_id"], task.task_id)
        self.assertIn(task.payload["content"]["body"].split("\n\n")[0],
                      Path(exported["items"][0]["path"]).read_text(encoding="utf-8"))
        self.assertFalse(exported["real_publish_executed"])
        # Same real historical task and draft, with only fabricated operator
        # observation/finance numbers. No publication, billing or platform access.
        from ttauto.operations_csv import convert
        manifest_path = Path(exported["manifest"])
        item, = json.loads(manifest_path.read_text(encoding="utf-8"))["items"]
        revision = self.q.get_content_revision(task.task_id)
        self.assertEqual(item["revision_id"], revision.revision_id)
        self.assertEqual(item["snapshot_sha256"], revision.snapshot_sha256)
        self.assertEqual(item["draft_sha256"], hashlib.sha256(
            Path(exported["items"][0]["path"]).read_bytes()).hexdigest())
        links = ("账号ID,任务ID,稿件版本ID,草稿SHA256,作品ID,体裁,发布状态,发布时间,回执证据\n"
                 f"demo,{task.task_id},{revision.revision_id},{item['draft_sha256']},001,微头条,"
                 "已发布,2026-11-22T06:00:00+08:00,模拟观察\n")
        traffic = ("账号ID,作品ID,体裁,采样时间,阅读量\n"
                   "demo,001,微头条,2026-11-22T00:00:00+08:00,0\n"
                   "demo,001,微头条,2026-11-23T00:00:00+08:00,100\n")
        ledger = ("账号ID,作品ID,日期,来源,流水号,类别,状态,金额元,任务ID\n"
                  "demo,001,2026-11-22,模拟结算,R1,收入,实账,1.29,\n"
                  f"demo,,2026-11-22,模拟模型,C1,成本,实账,0.20,{task.task_id}\n"
                  "demo,,2026-11-22,模拟固定费用,C2,成本,实账,0.09,\n")
        review = convert(traffic.encode(), ledger.encode(), account="demo",
                         start="2026-11-22", end="2026-11-22",
                         revenue_evidence="模拟收入覆盖", cost_evidence="模拟成本覆盖",
                         draft_manifest=manifest_path, work_links=links.encode())["review"]
        row, = review["works"]
        self.assertEqual(row["manual_work_link"]["task_id"], task.task_id)
        self.assertEqual(row["declared_attributed_balance_fen"], 109)
        self.assertEqual(review["account_declared_reconciled_net_fen"], 100)
        self.assertEqual(review["local_task_attribution"]["linked_cost_rows"], 1)
        self.assertFalse(review["source_authenticity_verified"])
        self.assertFalse(review["work_identity_verified"])
        self.assertFalse(review["action_authorized"])
        self.assertEqual(self.q.get_task(task.task_id).status, "READY")
        self.assertEqual(report.counters_after["collected_news"], 1)
        self.assertEqual(report.counters_after["collected_hotspots"], 0)
        self.assertEqual(report.outcomes[0]["review"], task.payload["review"])
        self.assertEqual(report.review_pass, 1)
        self.assertEqual(report.review_not_run, 0)
        self.assertEqual(report.outcomes[0]["content_fingerprint"], task.payload["content_fingerprint"])
        self.clock = datetime.fromisoformat("2026-12-18T08:00:00+08:00")
        expired = export_ready_drafts(self.q, self.root / "export", gate=self.gate)
        self.assertEqual(expired["count"], 0)
        self.assertIn("topic_review_valid", expired["skipped"][0]["reason"])
        self.assertEqual(self.q.get_task(task.task_id).status, "READY")

    def test_unsupported_claim_is_not_counted_as_unreviewed_or_exportable(self):
        response = {**SAMPLE, "body": SAMPLE["body"] + "比赛共有99999名选手参赛。"}
        report, task = self.run_sample(response)
        self.assertNotEqual(task.status, "READY")
        self.assertEqual(report.outcomes[0]["review"], task.payload["review"])
        self.assertEqual(report.review_pass, 0)
        self.assertEqual(report.review_not_run, 0)
        self.assertEqual(report.review_reject + report.review_blocked, 1)
        self.assertEqual(export_ready_drafts(self.q, self.root / "export", gate=self.gate)["count"], 0)
