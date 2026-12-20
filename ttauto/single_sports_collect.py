"""Collect one candidate for the isolated single-model trial.

No model, asset download, publisher or scheduler is called. User approval is
required even though the source is already approved for factual reference.
"""
import argparse
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import requests

from . import db_guard, timeutil
from .collector.http import HttpClient
from .collector.news import NewsCollectorService, enqueue_news_result
from .config import load_config
from .pipeline import qualification_block, news_body_requirement, topic_from_task
from .queue import TaskQueue, topic_review
from .single_model_trial import validate_config


SOURCE = "cctv_sports"
LIST_URL = "https://sports.cctv.com/scrollnews/index.shtml"
RSS_SOURCE = "chinanews_sports"
RSS_URL = "https://www.chinanews.com.cn/rss/sports.xml"
RSS_DETAIL = re.compile(r"https://www\.chinanews\.com\.cn/ty/\d{4}/\d{2}-\d{2}/\d+\.shtml")


def _category(title):
    if re.search(r"专访|深度|综述|观察|特写|解读|专栏|述评", title):
        return "feature"
    if re.search(r"快讯|速报|战报|集锦|图集|直播|\d+分.*\d+分|\d+\s*[-+:：比]\s*\d+", title):
        return "brief"
    if re.search(r"开赛|启幕|开幕|落幕|闭幕|发布会|举行|举办", title):
        return "event"
    return "other"


class SingleSportsService(NewsCollectorService):
    selection = None
    attempt = None
    remaining = 0

    def _pick_entries(self, entries, limit):
        # Only rank links already accepted by the parser. The URL date is
        # a grouping hint, never a substitute for the page publication time.
        self.selection = None
        if not entries or limit < 1:
            return []
        day = entries[0].link.split("/")[3:6]
        group = [(i, entry, _category(entry.title))
                 for i, entry in enumerate(entries, 1)
                 if entry.link.split("/")[3:6] == day]
        order = ("feature", "event", "other", "brief")
        if self.attempt is not None:
            now = timeutil.now(self.timezone)
            days = {stamp.strftime("%Y/%m/%d") for stamp in (now, now - timedelta(days=1))}
            ranked = [(i, item, _category(item.title)) for i, item in enumerate(entries, 1)
                      if "/".join(item.link.split("/")[3:6]) in days
                      and _category(item.title) != "brief"]
            ranked.sort(key=lambda row: order.index(row[2]))
            self.remaining = len(ranked) - self.attempt - 1
            if self.remaining < 0:
                return []
            index, entry, category = ranked[self.attempt]
            self.selection = dict(position=index, category=category, eligible_titles=len(ranked))
            return [entry]
        index, entry, category = min(group, key=lambda row: order.index(row[2]))
        self.selection = dict(position=index, same_day_count=len(group),
                              category=category, first_category=group[0][2])
        return [entry]


class ChinaSportsService(SingleSportsService):
    shortlist = None

    def _pick_entries(self, entries, limit):
        self.selection = None
        if self.shortlist is None:
            now = timeutil.now(self.timezone)
            ranked = []
            seen = set()
            for pos, item in enumerate(entries, 1):
                if not RSS_DETAIL.fullmatch(item.link) or item.link in seen:
                    continue
                try:
                    age = now - datetime.fromisoformat(item.published_at)
                except (ValueError, TypeError):
                    continue
                if not timedelta(0) <= age <= timedelta(hours=24):
                    continue
                seen.add(item.link)
                ranked.append((pos, item, _category(item.title)))
            order = ("feature", "event", "other", "brief")
            self.shortlist = sorted(ranked, key=lambda r: (order.index(r[2]), -len(r[1].description)))
        self.remaining = len(self.shortlist) - self.attempt - 1
        if self.remaining < 0 or limit < 1:
            return []
        pos, item, category = self.shortlist[self.attempt]
        self.selection = dict(position=pos, category=category, eligible_titles=len(self.shortlist))
        self.sleeper(self.min_interval_seconds)
        return [item]


def select_source(cfg, name=SOURCE):
    validate_config(cfg)
    matches = [s for s in cfg.news.sources if s.name == name]
    if not cfg.news.enabled or not cfg.news.registry_enabled or len(matches) != 1:
        raise ValueError("news collection and source registry must be enabled")
    source = matches[0]
    if name == RSS_SOURCE:
        if (source.approval_status != "SOURCE_APPROVED" or source.adapter != "news_rss"
                or source.url != RSS_URL or tuple(source.domains) != ("chinanews.com.cn",)
                or source.published_at_source != "rss_pubdate"):
            raise ValueError("approved exact China News sports source required")
        return source
    if (source.approval_status != "SOURCE_APPROVED" or source.adapter != "cctv_sports_list"
            or source.url != LIST_URL or tuple(source.domains) != ("sports.cctv.com",)):
        raise ValueError("approved exact CCTV sports source required")
    return source


class _SingleFeed:
    """Reuse the one approved list response across independent article reviews."""
    def __init__(self, transport, feed_url):
        self.transport = transport
        self.feed_url = feed_url
        self.feed = None

    def get(self, url, *, allow_error_status=True, allow_redirects=False):
        if url == self.feed_url and self.feed is not None:
            return self.feed
        if self.feed_url == RSS_URL and url != RSS_URL and not RSS_DETAIL.fullmatch(url):
            raise ValueError("unexpected RSS destination")
        response = self.transport.get(url, allow_error_status=allow_error_status,
                                      allow_redirects=False)
        if self.feed_url == RSS_URL and (response.status != 200 or response.effective_url != url):
            from .collector.http import HttpResult
            return HttpResult(url=url, status=response.status if response.status >= 400 else 502,
                              content_type="", body=b"", final_url=url)
        if 300 <= response.status < 400:
            from .collector.http import HttpResult
            return HttpResult(url=url, status=response.status, content_type="",
                              body=b"", final_url=url)
        if url == self.feed_url:
            self.feed = response
        return response


def collect_one(cfg, workspace, *, approved=False, http=None, approve_up_to_three=False,
                approve_chinanews=False):
    if approved is not True:
        raise ValueError("explicit one-item collection approval required")
    rss = approve_chinanews is True
    if rss and approve_up_to_three:
        raise ValueError("only one source may be approved per run")
    source = select_source(cfg, RSS_SOURCE if rss else SOURCE)
    root = Path(workspace).absolute()
    if not root.is_dir() or root.resolve() != root or any(root.iterdir()):
        raise ValueError("existing empty isolated workspace required")
    qpath = root / "tasks.db"
    if db_guard.role_of(qpath) == db_guard.ROLE_PRODUCTION:
        raise ValueError("production database forbidden")
    # Exclusive creation: never mark or overwrite an existing database.
    fd = os.open(qpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    db_guard.mark_as_test(qpath)
    with TaskQueue(qpath, timezone=cfg.app.timezone).init_db() as queue, requests.Session() as session:
        session.trust_env = False
        transport = http if http is not None else HttpClient(
            session=session, timeout_seconds=cfg.collector.timeout_seconds, max_retries=0)
        extended = rss or approve_up_to_three is True
        service_type = ChinaSportsService if rss else SingleSportsService
        service = service_type(http=_SingleFeed(transport, source.url) if extended else transport,
                                       timezone=cfg.app.timezone,
                                       min_content_length=cfg.news.min_content_length,
                                       min_interval_seconds=max(1.5, cfg.news.min_interval_seconds))
        attempts = []
        for index in range(3 if extended else 1):
            if extended:
                service.attempt = index
            observation = _review_one(cfg, queue, source, service, extended)
            attempts.append(observation)
            if (observation["candidate_count"] or service.remaining <= 0
                    or not observation["task_id"]
                    or observation["body_evidence"]["http_status"] != 200):
                break
        if extended:
            observation = {**observation, "attempts": attempts,
                           "totals": {key: sum(a["queue"][key] for a in attempts)
                                      for key in ("created", "blocked", "enqueued")}}
        with (root / "collection-report.json").open("x", encoding="utf-8") as handle:
            json.dump(observation, handle, ensure_ascii=False, indent=2)
        return observation


def _review_one(cfg, queue, source, service, extended):
    result = service.collect([source], limit=1)
    counts = enqueue_news_result(queue, result)
    tasks = [t for t in queue.list_tasks(limit=4)
             if result.items and t.source_url == result.items[0].original_url]
    if len(tasks) > 1 or len(result.items) > 1:
        raise RuntimeError("unexpected multiple tasks")
    observation = {"selection": service.selection,
                   "collection": result.stats(), "queue": counts, "task_id": None,
                   "candidate_count": 0,
                   "reason": "NO_ARTICLE" if result.any_success else "SOURCE_FAILED",
                   "model_requests": 0, "real_publish_executed": False}
    if tasks:
        task = tasks[0]
        observation["task_id"] = task.task_id
        observation["source_url"] = task.source_url
        observation["status"] = task.status
        # Report the existing extraction evidence, not the raw article or
        # HTML. A successful response is not necessarily a usable body.
        news = task.payload["news"]
        observation["body_evidence"] = {
            key: news.get(key) for key in (
                "content_status", "content_length", "extractor",
                "fetch_error_type", "http_status", "published_at_status",
            )
        }
        observation["body_evidence"]["min_content_length"] = cfg.news.min_content_length
        observation["reason"] = (qualification_block(task)
                                 or news_body_requirement(topic_from_task(task), "micro_post")
                                 or ("NOT_COLLECTED" if task.status != "COLLECTED" else ""))
        if extended:
            observation["within_24h"] = False
            try:
                age = timeutil.now(cfg.app.timezone) - datetime.fromisoformat(news["published_at"])
                observation["within_24h"] = timedelta(0) <= age <= timedelta(hours=24)
                if not observation["within_24h"] and not observation["reason"]:
                    observation["reason"] = "OUTSIDE_24H"
            except (TypeError, ValueError, KeyError):
                observation["reason"] = observation["reason"] or "INVALID_TIMESTAMP"
        if not observation["reason"]:
            try:
                topic_review.ensure_pass(queue, task, config=cfg)
            except topic_review.TopicReviewBlocked as exc:
                observation["reason"] = exc.reason
            else:
                observation["candidate_count"] = 1
                observation["reason"] = "TOPIC_PASS"
    # No selection, generation, READY or publication implied by this report.
    return observation


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    approval = parser.add_mutually_exclusive_group(required=True)
    approval.add_argument("--approve-one-collection", action="store_true")
    approval.add_argument("--approve-up-to-three", action="store_true")
    approval.add_argument("--approve-chinanews-sports", action="store_true")
    args = parser.parse_args(argv)
    cfg = load_config(args.config, use_env=False)
    report = collect_one(cfg, args.workspace, approved=True,
                         approve_up_to_three=args.approve_up_to_three,
                         approve_chinanews=args.approve_chinanews_sports)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["candidate_count"] == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
