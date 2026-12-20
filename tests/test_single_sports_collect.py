"""Test a fresh isolated queue with the recorded source and historical clock."""
import json
import unittest
from datetime import datetime
from pathlib import Path

import test_sports_replay
from ttauto.collector.http import HttpResult
from ttauto.queue import TaskQueue
from ttauto.single_model_trial import prepare
from ttauto.single_sports_collect import collect_one


class SingleSportsCollectTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_sports_replay.SportsReplayTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.cfg = self.fixture.cfg
        self.root = self.fixture.root / "collection"
        self.root.mkdir()
        fixtures = Path(__file__).parent / "fixtures/cctv_snapshots"
        self.routes = {
            item["url"]: (fixtures / item["fixture"]).read_bytes()
            for item in json.loads((fixtures / "MANIFEST.json").read_text(encoding="utf-8"))["files"]
            if item["source"] == "cctv_sports"
        }
        self.calls = []

    def http(self, detail_status=200, list_status=200):
        owner = self
        class Offline:
            def get(self, url, *, allow_error_status=True, allow_redirects=True):
                if allow_redirects:
                    raise AssertionError("unexpected redirect")
                owner.calls.append(url)
                status = list_status if url.endswith("index.shtml") else detail_status
                return HttpResult(url=url, status=status, content_type="text/html",
                                  body=owner.routes[url] if status == 200 else b"", final_url=url)
        return Offline()

    def test_exact_single_source_and_handoff(self):
        report = collect_one(self.cfg, self.root, approved=True, http=self.http())
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(url.startswith("https://sports.cctv.com/") for url in self.calls))
        self.assertEqual(report["candidate_count"], 1, report)
        self.assertEqual(report["model_requests"], 0)
        self.assertFalse(report["real_publish_executed"])
        self.assertEqual(report["queue"]["created"], 1)
        self.assertEqual(report, json.loads((self.root / "collection-report.json").read_text(encoding="utf-8")))
        with TaskQueue(self.root / "tasks.db").init_db() as q:
            self.assertEqual(q.get_task(report["task_id"]).status, "COLLECTED")
            revision = prepare(self.cfg, q, report["task_id"])
            self.assertEqual(revision.content_type, "micro_post")
            self.assertEqual(q.get_task(report["task_id"]).status, "SELECTED")
        with self.assertRaises(ValueError):
            collect_one(self.cfg, self.root, approved=True, http=self.http())
        self.assertEqual(len(self.calls), 2)

    def test_skips_score_brief_without_requesting_it_or_older_feature(self):
        from ttauto.single_sports_collect import LIST_URL
        detail = self.fixture.task.source_url
        prefix = detail.rsplit("/", 1)[0]
        self.routes[LIST_URL] = (
            f'<html><body><a href="{prefix}/ARTIabc.shtml">球队3-0胜出</a>'
            f'<a href="{prefix.replace("/21", "/20")}/ARTIold.shtml">昨日专访</a>'
            f'<a href="{detail}">皮划艇总决赛在遂宁开赛</a>'
            f'<a href="{prefix}/ARTIdef.shtml">另一项赛事开幕</a></body></html>'
        ).encode()
        report = collect_one(self.cfg, self.root, approved=True, http=self.http())
        self.assertEqual(self.calls, [LIST_URL, detail])
        self.assertEqual(report["selection"], dict(position=3, same_day_count=3,
                         category="event", first_category="brief"))
        self.assertEqual(report["candidate_count"], 1, report)

    def _extended(self, success):
        from ttauto.single_sports_collect import LIST_URL
        detail = self.fixture.task.source_url
        prefix = detail.rsplit("/", 1)[0]
        urls = [f"{prefix}/ARTItest{i}.shtml" for i in range(4)]
        if success:
            urls[1] = detail
        links = []
        for i, url in enumerate(urls):
            if url != detail:
                self.routes[url] = '<div id="content_area"><p>短讯</p></div>'.encode()
            links.append(f'<a href="{url}">赛事报道第{i}篇</a>')
        self.routes[LIST_URL] = ("<html><body>" + "".join(links) + "</body></html>").encode()
        report = collect_one(self.cfg, self.root, approved=True, http=self.http(),
                             approve_up_to_three=True)
        self.assertEqual(self.calls, [LIST_URL] + urls[:2 if success else 3])
        self.assertEqual(len(report["attempts"]), len(self.calls) - 1)
        self.assertEqual(report["candidate_count"], int(success), report)
        self.assertEqual(report["totals"]["blocked"], 1 if success else 3)
        self.assertEqual(report["totals"]["enqueued"], int(success))
        self.assertEqual(report["attempts"][0]["status"], "BLOCKED")

    def test_extended_stops_at_first_pass(self):
        self._extended(True)

    def test_chinanews_explicit_feed_and_only_fresh_sports_links(self):
        from ttauto.single_sports_collect import RSS_URL
        url = "https://www.chinanews.com.cn/ty/2026/11-21/10735707.shtml"
        title = "冬奥场馆开启新赛季 四项国际雪联顶级赛事落地云顶滑雪公园"
        def item(link, day):
            return (f"<item><title>{title}</title><link>{link}</link>"
                    f"<pubDate>2026-11-{day}T16:00:00+08:00</pubDate></item>")
        self.routes[RSS_URL] = (
            '<rss version="2.0"><channel>' + item(url.replace("/ty/", "/other/"), 21)
            + item(url.replace("10735707", "1111"), 19)
            + item(url.replace("www.", "bad."), 21) + item(url, 21)
            + item(url.replace("10735707", "2222"), 21) + "</channel></rss>"
        ).encode()
        content = (Path(__file__).parent / "fixtures/chinanews_d047b/0fa2b126_new.txt").read_text(encoding="utf-8")
        self.routes[url] = (f'<html><head><title>{title}</title></head><body>'
                            f'<div class="left_zw"><p>{content}</p></div></body></html>').encode()
        result = collect_one(self.cfg, self.root, approved=True, http=self.http(),
                             approve_chinanews=True)
        self.assertEqual(self.calls, [RSS_URL, url], result)
        self.assertTrue(result["within_24h"])
        self.assertEqual(result["candidate_count"], 1, result)
        self.assertFalse(next(s for s in self.cfg.news.sources if s.name == "chinanews_sports").enabled)

    def test_extended_stops_after_three_rejections(self):
        self._extended(False)

    def test_extended_does_not_request_old_or_score_only_details(self):
        from ttauto.single_sports_collect import LIST_URL
        self.routes[LIST_URL] = (
            '<a href="https://sports.cctv.com/2026/11/21/ARTIabc.shtml">甲31分乙30分</a>'
            '<a href="https://sports.cctv.com/2026/11/19/ARTIold.shtml">专访</a>'
        ).encode()
        result = collect_one(self.cfg, self.root, approved=True, http=self.http(),
                             approve_up_to_three=True)
        self.assertEqual(self.calls, [LIST_URL])
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["reason"], "NO_ARTICLE")

    def test_stale_historical_news_does_not_become_candidate(self):
        self.fixture.clock = datetime.fromisoformat("2026-12-18T08:00:00+08:00")
        result = collect_one(self.cfg, self.root, approved=True, http=self.http())
        self.assertEqual(result["candidate_count"], 0, result)
        self.assertNotEqual(result["reason"], "TOPIC_PASS")
        self.assertEqual(result["model_requests"], 0)

    def test_local_ai_draft_preserves_original_and_exports_once(self):
        from ttauto.local_sports_draft import review_copy
        report = collect_one(self.cfg, self.root, approved=True, http=self.http())
        source = self.root / "tasks.db"
        original = source.read_bytes()
        work = self.root / "local-review"
        args = (self.cfg, self.root, report["task_id"], test_sports_replay.SAMPLE, work)
        with self.assertRaises(ValueError):
            review_copy(self.cfg, self.root, "other", test_sports_replay.SAMPLE, work)
        with self.assertRaises(ValueError):
            review_copy(self.cfg, self.root, report["task_id"],
                        dict(test_sports_replay.SAMPLE, approved=True), work)
        result = review_copy(*args)
        self.assertEqual(result["outcome"]["final_status"], "READY", result)
        self.assertEqual(result["export"]["count"], 1)
        self.assertFalse(result["real_publish_executed"])
        self.assertEqual(result["model_requests"], 0)
        self.assertEqual(source.read_bytes(), original)
        with self.assertRaises(FileExistsError):
            review_copy(*args)

    def test_failed_draft_can_be_revised_once_without_overwriting(self):
        from ttauto.local_sports_draft import review_copy, review_directory
        report = collect_one(self.cfg, self.root, approved=True, http=self.http())
        task = report["task_id"]
        for invalid in (0, 2):
            with self.assertRaises(ValueError):
                review_directory(self.root, task, invalid)
        first = review_directory(self.root, task, 1)
        bad = dict(test_sports_replay.SAMPLE, body="过短")
        rejected = review_copy(self.cfg, self.root, task, bad, first)
        self.assertFalse(rejected["outcome"]["ok"], rejected)
        evidence = (first / "result.json").read_bytes()
        with self.assertRaises(ValueError):
            review_directory(self.root, "other", 2)
        second = review_directory(self.root, task, 2)
        result = review_copy(self.cfg, self.root, task, test_sports_replay.SAMPLE, second)
        self.assertEqual(result["export"]["count"], 1)
        self.assertEqual((first / "result.json").read_bytes(), evidence)
        with self.assertRaises(ValueError):
            review_directory(self.root, task, 3)
        with self.assertRaises(FileExistsError):
            review_copy(self.cfg, self.root, task, bad, second)

    def test_review_recomputes_age_after_collection(self):
        from ttauto.local_sports_draft import review_copy
        from datetime import timedelta
        report = collect_one(self.cfg, self.root, approved=True, http=self.http())
        self.fixture.clock += timedelta(hours=25)
        work = self.root / "local-review"
        with self.assertRaisesRegex(ValueError, "24-hour"):
            review_copy(self.cfg, self.root, report["task_id"], test_sports_replay.SAMPLE, work)
        self.assertFalse((work / "export").exists())

    def test_unavailable_article_kept_as_blocked(self):
        report = collect_one(self.cfg, self.root, approved=True, http=self.http(404))
        self.assertEqual(report["queue"]["blocked"], 1, report)
        self.assertEqual(report["candidate_count"], 0)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["body_evidence"]["http_status"], 404)
        self.assertEqual(report["body_evidence"]["content_status"], "UNAVAILABLE")

    def test_short_body_report_distinguishes_http_success_from_usable_text(self):
        detail = self.fixture.task.source_url
        self.routes[detail] = (
            '<html><head><title>历史测试体育稿</title>'
            '<meta name="pubdate" content="2026-11-22 04:00:00"></head>'
            '<body><div id="content_area"><p>' + "体育赛事短讯仅用于离线验证。" * 5 +
            '</p></div></body></html>'
        ).encode("utf-8")
        report = collect_one(self.cfg, self.root, approved=True, http=self.http())
        evidence = report["body_evidence"]
        self.assertEqual(report["candidate_count"], 0)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(evidence["http_status"], 200)
        self.assertEqual(evidence["content_status"], "TOO_SHORT")
        self.assertEqual(evidence["fetch_error_type"], "ContentTooShort")
        self.assertGreater(evidence["content_length"], 0)
        self.assertLess(evidence["content_length"], evidence["min_content_length"])
        self.assertEqual(report["model_requests"], 0)
        self.assertFalse(report["real_publish_executed"])

    def test_authorization_revoked_or_nonempty_workspace_no_request(self):
        with self.assertRaises(ValueError):
            collect_one(self.cfg, self.root, http=self.http())
        source = next(s for s in self.cfg.news.sources if s.name == "cctv_sports")
        source.approval_status = "SOURCE_KNOWN"
        with self.assertRaises(ValueError):
            collect_one(self.cfg, self.root, approved=True, http=self.http())
        self.assertEqual(list(self.root.iterdir()), [])
        source.approval_status = "SOURCE_APPROVED"
        (self.root / "anything").touch()
        with self.assertRaises(ValueError):
            collect_one(self.cfg, self.root, approved=True, http=self.http())
        self.assertEqual(self.calls, [])

    def test_feed_failure_is_not_empty_success(self):
        result = collect_one(self.cfg, self.root, approved=True, http=self.http(list_status=503))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["candidate_count"], 0)
        self.assertIsNone(result["task_id"])
        self.assertEqual(result["reason"], "SOURCE_FAILED")
        self.assertEqual(result["collection"]["sources"][0]["http_status"], 503)
