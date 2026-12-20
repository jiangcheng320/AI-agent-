"""统计口径一致性回归（本轮 P0）。

背景（真实现象）：
    上一轮日报写「生成失败 0」，但库里有 2 条任务 `FAILED`。
    根因不是数据错，而是**指标定义被压成一个字段**：
    那 2 条任务的模型调用是成功的（`generation.ok=true`），
    失败发生在**质量校验**环节（`UNVERIFIED_SPECIFIC_CLAIM`）。

本文件锁住三件事：
    1. 模型调用失败 ≠ 文案生成失败 ≠ 内容质量拦截，三者字段独立；
    2. 真实发布数只认 `payload.publish.published_at`，不从本地状态推断；
    3. 全库快照（by_status）必须明确标注"非当日"，不许混进当日指标。
"""
from __future__ import annotations

import json

import pytest

from ttauto.scheduler import DailyQuota, compute_daily_counters
from ttauto.scheduler.runner import DailyRunner
from ttauto.writer import MICRO_POST
from ttauto.writer.model_client import ModelTimeout
from ttauto.writer.service import ContentGenerationService

TZ = "Asia/Shanghai"


def _runner(app_config, queue, media_service, media_registry, client, *,
            worker_id="consistency-worker"):
    """与 test_scheduler_runner 同构的最小 runner 构造。"""
    generator = ContentGenerationService(client, timezone=TZ)
    return DailyRunner(
        app_config, queue, generator,
        media_service=media_service, media_registry=media_registry,
        worker_id=worker_id,
    )


def _counters(queue, app_config, media_registry):
    from ttauto.timeutil import now_iso

    return compute_daily_counters(
        queue, DailyQuota.from_config(app_config),
        day=now_iso(TZ)[:10], media_registry=media_registry,
        publish_daily_cap=app_config.limits.publish_daily_cap,
    )


def _runner_with(app_config, queue, media_service, media_registry, client):
    return _runner(app_config, queue, media_service, media_registry, client)


# ======================================================================
# 1) 质量拦截 ≠ 模型失败
# ======================================================================
def test_quality_blocked_is_not_reported_as_generation_failure(
        app_config, queue, media_service, media_registry, seed, make_mock_client):
    """模型成功、校验拦住 → 必须记为「质量拦截」，不能记成「生成失败」。

    构造方式与真实事故一致：文案里写一个已知事实中不存在的数字。
    """
    seed(queue, title="口径热点甲")
    # 标题里没有这个数字 → 校验器判为疑似编造
    client = make_mock_client(
        micro={
            "opening": "这是开场白。",
            "body": "据榜单显示热度高达 99999999，这个话题值得关注，但其余都是概括表述。",
            "tags": ["口径"],
        }
    )
    runner = _runner_with(app_config, queue, media_service, media_registry, client)
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    assert report.outcomes, "应当有逐条结果"
    rec = report.outcomes[0]
    assert rec["final_status"] == "FAILED"
    assert rec["generation_ok"] is True, "模型本身是成功的"
    assert "UNVERIFIED_SPECIFIC_CLAIM" in (rec.get("error_codes") or [])

    # 本次运行口径
    assert report.generated_failed == 0, "模型没失败，不能记成模型调用失败"
    assert report.quality_blocked == 1, "必须记成内容质量拦截"
    assert report.blocked_by_code.get("UNVERIFIED_SPECIFIC_CLAIM") == 1

    # 落库后的当日口径
    live = _counters(queue, app_config, media_registry)
    assert live.model_call_failed == 0
    assert live.generated_total == 1, "文案确实生成了（模型返回了可用 JSON）"
    assert live.quality_passed == 0
    assert live.quality_blocked == 1
    assert live.publish_candidates == 0

    # JSON 里必须能看到拆分后的字段，不能只有一个含糊的 generation_failed
    payload = live.to_dict()
    for key in ("model_call_failed", "generated_total", "quality_blocked",
                "blocked_by_code", "publish_candidates", "published_today"):
        assert key in payload
    assert payload["definitions"]["quality_blocked"].startswith("当日生成但被质量校验拦")


def test_model_call_failure_counted_separately(
        app_config, queue, media_service, media_registry, seed, make_mock_client):
    """模型调用本身失败 → 记 model_call_failed，generated_total 不增加。"""
    seed(queue, title="口径热点乙")
    client = make_mock_client(error=ModelTimeout("模拟超时"))
    runner = _runner_with(app_config, queue, media_service, media_registry, client)
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    rec = report.outcomes[0]
    assert rec["generation_ok"] is False
    assert report.generated_failed == 1
    assert report.quality_blocked == 0, "模型都没给出内容，不属于质量拦截"

    live = _counters(queue, app_config, media_registry)
    assert live.generated_total == 0, "没有可用文案就不能算生成成功"
    assert live.quality_blocked == 0


def test_two_failures_with_different_causes_do_not_collapse(
        app_config, queue, media_service, media_registry, seed, make_mock_client):
    """同一个日报里，质量拦截 1 条 + 模型失败 1 条，两个数字都要能对上。"""
    from ttauto.timeutil import now_iso

    day = now_iso(TZ)[:10]
    # 第一条：模型成功但事实校验不过
    seed(queue, title="口径热点丙甲")
    ok_client = make_mock_client(
        micro={"opening": "开场。", "body": "热度 77777777 很高，其余为概括。", "tags": ["x"]}
    )
    _runner_with(app_config, queue, media_service, media_registry,
                 ok_client).run_once(mode="dry_run", content_types=[MICRO_POST])

    # 第二条：模型直接超时
    seed(queue, title="口径热点丙乙")
    bad_client = make_mock_client(error=ModelTimeout("模拟超时"))
    _runner_with(app_config, queue, media_service, media_registry,
                 bad_client).run_once(mode="dry_run", content_types=[MICRO_POST])

    live = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                  day=day, media_registry=media_registry)
    assert live.quality_blocked == 1
    assert live.model_call_failed == 1
    assert live.generated_total == 1
    # 两者相加才是"没成功的条数"，但报表必须分开呈现
    assert live.quality_blocked + live.model_call_failed == 2


# ======================================================================
# 2) 真实发布数只认 published_at
# ======================================================================
def _to_ready(queue, task_id):
    """按既有状态机白名单把任务推到 READY（不能跳步）。"""
    for step in ("SELECTED", "CONTENT_GENERATED", "QUALITY_PASSED", "READY"):
        queue.update_status(task_id, step)


def _task_with_publish(queue, seed, *, title, published_at):
    """造一条带「平台回执」的已发布任务（用 update_status 的 payload 合并写入）。"""
    task = seed(queue, title=title)
    _to_ready(queue, task.task_id)
    queue.update_status(task.task_id, "RUNNING")
    queue.update_status(
        task.task_id, "PUBLISHING",
        payload={"publish": {"status": "DONE", "published_at": published_at,
                             "remote_id": "r-1", "verified": True}},
    )
    queue.update_status(task.task_id, "PUBLISHED")
    return task


def test_published_today_requires_published_at(app_config, queue, media_registry, seed):
    """status=PUBLISHED 但没有 published_at → **不算**当日真实发布。"""
    from ttauto.timeutil import now_iso

    day = now_iso(TZ)[:10]
    task = seed(queue, title="发布口径甲")
    _to_ready(queue, task.task_id)
    queue.update_status(task.task_id, "RUNNING")
    queue.update_status(task.task_id, "PUBLISHING")
    queue.update_status(task.task_id, "PUBLISHED")   # 只有状态，没有平台回执

    live = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                  day=day, media_registry=media_registry)
    assert live.published_today == 0, "本地状态不能当作真实发布证据"


def test_published_today_counts_platform_receipt(app_config, queue, media_registry, seed):
    """有当日 published_at + 平台回执 → 计入当日真实发布。"""
    from ttauto.timeutil import now_iso

    day = now_iso(TZ)[:10]
    _task_with_publish(queue, seed, title="发布口径乙", published_at=f"{day}T10:00:00+08:00")

    live = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                  day=day, media_registry=media_registry)
    assert live.published_today == 1
    assert live.publish_cap_remaining == app_config.limits.publish_daily_cap - 1


def test_published_other_day_not_counted(app_config, queue, media_registry, seed):
    """昨天的发布不能算到今天。"""
    from ttauto.timeutil import now_iso

    day = now_iso(TZ)[:10]
    _task_with_publish(queue, seed, title="发布口径丙", published_at="2020-01-01T10:00:00+08:00")
    live = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                  day=day, media_registry=media_registry)
    assert live.published_today == 0


# ======================================================================
# 3) 全库快照必须标注非当日
# ======================================================================
def test_queue_snapshot_is_labelled_non_daily(app_config, queue, media_registry, seed):
    """by_status 是全库快照，必须带作用域标注，避免被当成"当日"读。"""
    from ttauto.timeutil import now_iso

    seed(queue, title="快照甲")
    seed(queue, title="快照乙")
    live = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                  day=now_iso(TZ)[:10], media_registry=media_registry)
    payload = live.to_dict()
    assert payload["by_status"], "全库快照不该为空"
    assert payload["by_status_scope"] == "全库快照（非当日）"
    # 本夹具里的任务是"今天创建"的，所以当日采集与全库快照都应为 2；
    # 关键是快照必须带作用域标注，读表的人才知道它是全库口径
    assert payload["collected_hotspots"] == 2
    assert payload["by_status"].get("COLLECTED", 0) >= 2


# ======================================================================
# 4) 队列新增计数：素材两侧口径
# ======================================================================
def test_media_daily_vs_pool_are_separate(app_config, queue, media_service,
                                          media_registry, seed):
    """「当日登记被拦」与「全库授权阻塞存量」是两个口径，不能混。"""
    from ttauto.timeutil import now_iso

    day = now_iso(TZ)[:10]
    media_registry.register(
        trend_id="t-x", source_url="https://p3-sign.toutiaoimg.com/x.jpeg",
        media_type="image", source_platform="toutiao",
    )
    live = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                  day=day, media_registry=media_registry)
    assert live.media_registered == 1
    assert live.media_blocked == 1
    assert live.media_rights_pool == 1

    # 昨天的素材：进存量，不进当日
    live_past = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                       day="2020-01-01", media_registry=media_registry)
    assert live_past.media_registered == 0
    assert live_past.media_rights_pool == 1


# ======================================================================
# 5) 单次报告与日报必须同口径（最容易漂移的地方）
# ======================================================================
def test_run_report_and_daily_report_agree_on_block_codes(
        app_config, queue, media_service, media_registry, seed, make_mock_client):
    """同一次运行里，「内容质量拦截」与其错误码在两级报告里必须一致。

    这里特意用 article 体裁：它的素材校验会额外报 `MEDIA_NOT_READY`，
    但那是**可延后**项，不该混进「内容质量拦截」的码表。
    """
    from ttauto.writer import ARTICLE

    seed(queue, title="两级口径热点",
         extra={"image": "https://p3-sign.toutiaoimg.com/demo-consistency.jpeg"})
    client = make_mock_client(
        article={
            "title": "口径对照标题",
            "summary": "摘要内容用于测试口径对照，不需要真实信息。",
            "body": "正文里写了一个来源中不存在的数字 88888888，用来触发事实校验拦截。" * 3,
            "subheadings": [],
            "facts": [],
            "tags": ["口径"],
            "cover_requirement": "",
        }
    )
    runner = _runner_with(app_config, queue, media_service, media_registry, client)
    report = runner.run_once(mode="dry_run", content_types=[ARTICLE])

    live = _counters(queue, app_config, media_registry)

    # 两级报告的「拦截条数」必须相同
    assert report.quality_blocked == live.quality_blocked
    # 码表必须相同（同为致命码，不含可延后的 MEDIA_NOT_READY）
    assert report.blocked_by_code == live.blocked_by_code
    assert "MEDIA_NOT_READY" not in report.blocked_by_code
    assert "UNVERIFIED_SPECIFIC_CLAIM" in report.blocked_by_code
