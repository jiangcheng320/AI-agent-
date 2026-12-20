"""阶段 3.5：DailyRunner 受控 dry_run 闭环测试（离线）。

覆盖：缺口驱动、复用不重复生成、预算硬闸门、任务上限、
并发领取互斥、模型异常、素材授权阻塞、发布 BLOCKED 不调用真实发布器、
单数据源失败不炸整批、运行报告落盘、重启后按持久化记录恢复。
"""
from __future__ import annotations

import itertools
import json

import pytest

from ttauto.publisher import BasePublisher, ToutiaoPublisher
from ttauto.queue import COLLECTED, FAILED, QUALITY_PASSED, READY, SELECTED
from ttauto.scheduler import DailyRunner, task_has_valid_content
from ttauto.writer import ARTICLE, CONTENT_TYPES, MICRO_POST, VIDEO
from ttauto.writer.model_client import MockModelClient, ModelTimeout
from ttauto.writer.service import ContentGenerationService

TZ = "Asia/Shanghai"


def make_distinct_client():
    """每次调用返回**不同**正文的离线模型客户端。

    校验器有 DUPLICATE_CONTENT 去重：若多条任务拿到完全相同的文案，第二条会被
    判为重复而 FAILED。需要多次成功生成时用这个客户端。
    """
    counter = itertools.count(1)

    def route(system: str, user: str):
        n = next(counter)
        if "体裁：micro_post" in user:
            return {
                "opening": f"这是第 {n} 条热点的开场白。",
                "body": f"这是第 {n} 条热点事件的详细正文内容，仅用于离线测试且彼此不同。",
                "tags": ["热点", "测试"],
            }
        if "体裁：article" in user:
            return {
                "title": f"第 {n} 条热点深度解读文章",
                "summary": f"这是第 {n} 条文章的摘要，用于离线测试。",
                "body": f"这是第 {n} 条文章的正文，内容足够长以便通过基础校验。\n\n第二段继续说明。",
                "subheadings": [{"heading": "要点", "points": ["要点一"]}],
                "facts": [{"claim": "该话题来自热榜", "evidence": "来源为热榜接口"}],
                "tags": ["热点"],
            }
        return {
            "title": f"第 {n} 条视频脚本",
            "caption": f"第 {n} 条配文",
            "script": f"第 {n} 条脚本内容，镜头一说明。",
            "shots": [{"index": 1, "shot": "画面", "narration": "解说"}],
            "subtitles": ["字幕"],
            "material_requirements": ["现场图"],
        }

    return MockModelClient([route] * 60)


# ------------------------------------------------------------ 测试隔离
@pytest.fixture(autouse=True)
def _isolate_reports(tmp_path, monkeypatch):
    """把运行报告写到临时目录，避免污染项目 reports/。"""
    import ttauto.reports.generator as gen

    monkeypatch.setattr(gen, "REPORTS_DIR", tmp_path / "reports")


class SpyPublisher(BasePublisher):
    """真实发布器替身：一旦被调用即失败（证明调度绝不触发真实发布）。"""

    name = "spy"
    supported_types = (ARTICLE, MICRO_POST, VIDEO)

    def __init__(self):
        self.calls = 0

    def publish(self, content_type, payload):  # noqa: D401
        self.calls += 1
        raise AssertionError("阶段 3.5 绝不允许调用真实发布器")


class FakeResult:
    def __init__(self, *, stats, items=None, any_success=True, raw=0, merged=0):
        self._stats = stats
        self.items = items or []
        self.any_success = any_success
        self.raw_item_count = raw
        self.merged_duplicates = merged

    def stats(self):
        return dict(self._stats)


class FakeCollector:
    def __init__(self, *, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.enqueued = None

    def collect(self):
        if self.exc:
            raise self.exc
        return self.result

    def enqueue(self, queue, result):
        self.enqueued = result
        return {"enqueued": len(result.items), "skipped_existing": 0}


def _runner(app_config, queue, media_service, media_registry, client, *,
            collector=None, publisher=None, worker_id="test-worker"):
    generator = ContentGenerationService(client, timezone=TZ)
    return DailyRunner(
        app_config, queue, generator,
        media_service=media_service, media_registry=media_registry,
        collector_service=collector, publisher=publisher, worker_id=worker_id,
    )


# ------------------------------------------------------------------ 基本闭环
def test_dry_run_micro_posts_with_unverified_counts_not_ready_d046(
        app_config, queue, media_service, media_registry, seed):
    """D-046（反转，原名 ``test_dry_run_generates_micro_posts``）。

    ``make_distinct_client`` 的离线文案写的是「这是第 {n} 条热点……」——「{n} 条」是
    一位数+量词，证据里没有。旧断言 ``READY >= 2`` 只因缺口 8（「条」不核验）才通过；
    D-046 起两层都核验，这两条必须**不能**进入 READY（被 C3 判 FAILED）。
    干跑闭环本身（无编造数字时能出 READY）由
    ``test_dry_run_generates_micro_posts_without_unverified_numbers_d046`` 覆盖。
    """
    seed(queue, title="热点甲")
    seed(queue, title="热点乙")
    runner = _runner(app_config, queue, media_service, media_registry, make_distinct_client())

    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    assert report.real_publish_executed is False
    assert report.publish_channel == "DRY_RUN"
    assert report.model_calls == 2
    assert report.generated_ok == 2
    assert report.quota_completion[MICRO_POST]["done"] == 2
    assert report.quota_completion[MICRO_POST]["deficit"] == 0
    # D-046：旧断言为 ``READY >= 2``（依赖缺口 8）；现在编造的「第 n 条」被拦
    counts = queue.count_by_status()
    assert counts[READY] == 0
    assert counts[FAILED] == 2
    assert report.fulfillment[MICRO_POST]["generation_shortfall"] == 0
    assert report.fulfillment[MICRO_POST]["ready_now_shortfall"] == 2
    assert set(report.fulfillment) == {MICRO_POST}
    # 报告序列化可用
    assert json.dumps(report.to_dict(), ensure_ascii=False)


def make_digitless_distinct_client():
    """D-046：与 ``make_distinct_client`` 相同，但文案不含任何阿拉伯数字
    （用天干区分各条），从而不产生需要核验的数字断言。"""
    labels = itertools.cycle("甲乙丙丁戊己庚辛壬癸")

    def route(system: str, user: str):
        n = next(labels)
        return {
            "opening": f"这是热点{n}的开场白。",
            "body": f"这是热点{n}事件的详细正文内容，仅用于离线测试且彼此不同。",
            "tags": ["热点", "测试"],
        }

    return MockModelClient([route] * 60)


def test_dry_run_generates_micro_posts_without_unverified_numbers_d046(
        app_config, queue, media_service, media_registry, seed):
    """D-046 正对照：文案不编造数字时，干跑闭环照常产出 READY（门槛未放宽）。"""
    seed(queue, title="热点甲")
    seed(queue, title="热点乙")
    runner = _runner(app_config, queue, media_service, media_registry,
                     make_digitless_distinct_client())

    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    assert report.real_publish_executed is False
    assert report.publish_channel == "DRY_RUN"
    assert report.model_calls == 2
    assert report.generated_ok == 2
    assert queue.count_by_status()[READY] >= 2


def test_article_is_blocked_by_media_rights(app_config, queue, media_service,
                                            media_registry, make_mock_client, seed):
    seed(queue, title="热点丙")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())

    report = runner.run_once(mode="dry_run", content_types=[ARTICLE])

    assert report.outcomes[0]["final_status"] == QUALITY_PASSED
    assert report.media_blocked >= 1          # 平台图授权 unknown → 拦截
    # 文案已生成（计入已完成），但因素材被拦截停在 QUALITY_PASSED，未到 READY
    assert report.counters_after["deficit"][ARTICLE] == 1
    assert queue.count_by_status()[READY] == 0


# ------------------------------------------------------- 复用 / 不重复生成
def test_second_run_is_noop_when_quota_satisfied(app_config, queue, media_service,
                                                 media_registry, seed):
    seed(queue, title="热点甲")
    seed(queue, title="热点乙")
    runner = _runner(app_config, queue, media_service, media_registry, make_distinct_client())

    first = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert first.model_calls == 2

    second = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert second.model_calls == 0            # 绝不重复调用模型
    assert second.quota_satisfied is True
    assert second.skipped.get("quota_satisfied") == 1


def test_reuse_existing_content_skips_model(app_config, queue, media_service,
                                            media_registry, make_mock_client, seed):
    task = seed(queue, title="已有文案的热点")
    client = make_mock_client()
    runner = _runner(app_config, queue, media_service, media_registry, client)

    # 人工注入「同一体裁且生成成功」的既有文案（模拟上一轮已生成）
    queue.update_status(task.task_id, SELECTED, payload={
        "content": {"content_type": MICRO_POST, "title": "已有", "body": "已经有正文了"},
        "generation": {"ok": True, "generated_at": "2026-10-11T09:00:00+08:00"},
    })
    stored = queue.get_task(task.task_id)
    assert task_has_valid_content(stored, MICRO_POST) is True

    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert report.model_calls == 0
    assert report.generation_reused == 1
    assert client.calls == []                  # 模型一次都没被调用


def test_new_runner_after_restart_respects_persisted_quota(
        app_config, queue, media_service, media_registry, seed):
    seed(queue, title="热点甲")
    seed(queue, title="热点乙")
    runner = _runner(app_config, queue, media_service, media_registry, make_distinct_client())
    runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    # 模拟进程重启：用一个全新的 runner（全新模型客户端）再跑一次
    fresh = _runner(app_config, queue, media_service, media_registry, make_distinct_client())
    report = fresh.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert report.model_calls == 0
    assert report.counters_before["generated"][MICRO_POST] == 2
    assert report.quota_satisfied is True


# ------------------------------------------------------------ 预算 / 任务上限
def test_budget_cap_stops_calling_model(app_config, queue, media_service,
                                        media_registry, make_mock_client, seed):
    for i in range(3):
        seed(queue, title=f"预算热点{i}")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())

    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=1)
    assert report.model_calls == 1
    assert report.budget["exhausted"] is True
    assert report.skipped.get("budget_exhausted") == 1
    # 仍缺 1 条，如实报告
    assert report.quota_completion[MICRO_POST]["deficit"] == 1


def test_task_cap_stops_processing(app_config, queue, media_service,
                                   media_registry, make_mock_client, seed):
    for i in range(3):
        seed(queue, title=f"上限热点{i}")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())

    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_tasks=1)
    assert report.model_calls == 1
    assert report.skipped.get("task_cap_reached") == 1


# ------------------------------------------------------------ 并发领取互斥
def test_preclaimed_task_is_not_processed(app_config, queue, media_service,
                                          media_registry, make_mock_client, seed):
    t1 = seed(queue, title="已被占用的热点")
    seed(queue, title="空闲热点")
    # 另一个 worker 先领走 t1（租约新鲜）
    assert queue.claim_for_processing(t1.task_id, worker_id="other-worker",
                                      statuses=(COLLECTED, SELECTED), lease_seconds=900) is True

    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=5)

    # 只处理了未被占用的那条
    assert report.model_calls == 1
    still = queue.get_task(t1.task_id)
    assert still.claimed_by == "other-worker"
    assert still.status in (COLLECTED, SELECTED)


def test_instance_lock_prevents_concurrent_run(app_config, queue, media_service,
                                               media_registry, make_mock_client, seed):
    from ttauto.scheduler import SchedulerState

    seed(queue, title="锁热点")
    holder = SchedulerState(queue, timezone=TZ, lock_stale_seconds=180)
    holder.init_db()
    assert holder.acquire("other-instance").ok

    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client(),
                     worker_id="me")
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert report.aborted is True
    assert "已有调度实例在运行" in report.abort_reason
    assert report.model_calls == 0


# ------------------------------------------------------------ 异常与失败
def test_model_exception_is_recorded_not_crashed(app_config, queue, media_service,
                                                 media_registry, make_mock_client, seed):
    seed(queue, title="模型异常热点")
    client = make_mock_client(error=ModelTimeout("模型请求超时"))
    runner = _runner(app_config, queue, media_service, media_registry, client)

    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=1)
    assert report.aborted is False
    assert report.generated_failed == 1
    assert report.failures                    # 有明确的失败记录
    assert queue.count_by_status()[FAILED] == 1


def test_model_timeout_marks_task_failed_with_reason(
        app_config, queue, media_service, media_registry, make_mock_client, seed):
    task = seed(queue, title="模型超时热点")
    runner = _runner(app_config, queue, media_service, media_registry,
                     make_mock_client(error=ModelTimeout("超时")))
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=1)
    stored = queue.get_task(task.task_id)
    assert stored.status == FAILED
    assert stored.last_error                       # 写入了失败原因
    assert report.outcomes[0]["model_status"] != "OK"


def test_pipeline_unexpected_exception_is_caught(
        app_config, queue, media_service, media_registry, make_mock_client, seed,
        monkeypatch):
    seed(queue, title="未预期异常热点")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())

    def _boom(task_id, content_type):
        raise RuntimeError("流水线内部炸了")

    monkeypatch.setattr(runner.pipeline, "run_for_task", _boom)
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=1)
    assert report.aborted is False
    assert report.generated_failed == 1
    assert report.outcomes[0]["stage"] == "exception"


def test_collector_single_source_failure_survives(app_config, queue, media_service,
                                                  media_registry, make_mock_client, seed):
    stats = {
        "total_sources": 2, "ok_sources": 1, "failed_sources": 1,
        "sources": [
            {"name": "douyin", "status": "OK", "item_count": 1, "error": ""},
            {"name": "toutiao", "status": "FAILED", "item_count": 0,
             "error_type": "SourceFetchError", "error": "HTTP 503"},
        ],
    }
    collector = FakeCollector(result=FakeResult(stats=stats, items=[{"title": "采集到的新热点"}]))
    seed(queue, title="已有热点")
    runner = _runner(app_config, queue, media_service, media_registry,
                     make_mock_client(), collector=collector)

    report = runner.run_once(mode="dry_run", collect=True, content_types=[MICRO_POST])
    assert report.collector is not None
    assert report.collector["failed_sources"] == 1
    assert report.collector["ok_sources"] == 1
    assert report.aborted is False
    assert report.generated_ok >= 1           # 采集部分失败不影响生成


def test_collector_total_failure_does_not_abort(app_config, queue, media_service,
                                                 media_registry, make_mock_client, seed):
    collector = FakeCollector(exc=RuntimeError("全部数据源不可达"))
    seed(queue, title="已有热点")
    runner = _runner(app_config, queue, media_service, media_registry,
                     make_mock_client(), collector=collector)

    report = runner.run_once(mode="dry_run", collect=True, content_types=[MICRO_POST])
    assert report.collector["ok_sources"] == 0
    assert "error" in report.collector
    assert report.aborted is False            # 复用库里已有热点继续跑


# ------------------------------------------------------------ 发布绝不触发
def test_publish_blocked_and_real_publisher_never_called(
        app_config, queue, media_service, media_registry, make_mock_client, seed):
    seed(queue, title="发布通道热点")
    spy = SpyPublisher()
    runner = _runner(app_config, queue, media_service, media_registry,
                     make_mock_client(), publisher=spy)

    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert report.publish_channel == "BLOCKED"
    assert report.real_publish_executed is False
    assert spy.calls == 0                      # 真实发布器一次都没被触碰
    assert any("发布通道未验证" in a for a in report.next_actions)


def test_toutiao_publisher_reports_blocked_not_invoked(
        app_config, queue, media_service, media_registry, make_mock_client, seed):
    seed(queue, title="头条通道热点")
    runner = _runner(app_config, queue, media_service, media_registry,
                     make_mock_client(), publisher=ToutiaoPublisher(enabled=True))
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert report.publish_channel == "BLOCKED"
    assert report.real_publish_executed is False


# ------------------------------------------------------------ 报告落盘 / 边界
def test_run_reports_are_written(app_config, queue, media_service, media_registry,
                                 make_mock_client, seed, tmp_path):
    seed(queue, title="报告热点")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    reports_dir = tmp_path / "reports"
    sched_files = list(reports_dir.glob("scheduler-*.md"))
    daily_files = list(reports_dir.glob("daily-*.md"))
    assert sched_files and daily_files
    text = sched_files[0].read_text(encoding="utf-8")
    assert report.run_id in text
    assert "真实发布" in text


def test_no_valid_content_type_aborts(app_config, queue, media_service,
                                      media_registry, make_mock_client):
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())
    report = runner.run_once(mode="dry_run", content_types=["bogus"])
    assert report.aborted is True
    assert report.model_calls == 0


def test_noop_status_when_quota_already_satisfied(app_config, queue, media_service,
                                                  media_registry, seed):
    seed(queue, title="热点甲")
    seed(queue, title="热点乙")
    runner = _runner(app_config, queue, media_service, media_registry, make_distinct_client())
    runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    second = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    assert second.quota_satisfied is True
    assert second.outcomes == []
    assert runner.sched.status()["last_run_status"] == "NOOP"


def test_quota_satisfied_run_still_reports_budget_and_quota(
        app_config, queue, media_service, media_registry, seed):
    """回归：配额已满提前返回时，报告里的预算与配额完成度曾是空的。

    空白的报告会被误读成「这一轮什么都没发生/没跑」，而实际上队列里已有内容。
    §七 要求配额完成度始终可读，因此 NOOP 轮次也必须给出真实计数。
    """
    seed(queue, title="热点甲")
    seed(queue, title="热点乙")
    runner = _runner(app_config, queue, media_service, media_registry, make_distinct_client())
    runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    second = runner.run_once(mode="dry_run", content_types=[MICRO_POST],
                             max_calls=3)
    assert second.model_calls == 0
    # 预算必须有上限且已用 0，不能是 None
    assert second.budget.get("max_model_calls") == 3
    assert second.budget.get("used") == 0
    # 配额完成度必须三类都有，而不是空字典
    assert set(second.quota_completion) == set(CONTENT_TYPES)
    assert second.quota_completion[MICRO_POST]["target"] == 2
    assert second.quota_completion[MICRO_POST]["done"] >= 1
    assert second.counters_after, "NOOP 轮次也要有落库后的真实计数"
    assert second.next_actions[0] == "今日生成配额已完成，无需再调用模型"
    assert second.fulfillment
    assert all(row["generation_shortfall"] == 0 for row in second.fulfillment.values())


def test_run_report_to_dict_has_required_fields(app_config, queue, media_service,
                                                media_registry, make_mock_client, seed):
    seed(queue, title="字段热点")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])
    payload = report.to_dict()
    for key in ("run_id", "started_at", "finished_at", "timezone", "collector",
                "budget", "model_calls", "quota_completion", "publish_channel",
                "real_publish_executed", "failures", "next_actions"):
        assert key in payload
    assert payload["timezone"] == TZ


# ======================================================================
# 阶段 3.5 验收补充（需求 §八.9 / §八.11 / §八.12）
# ======================================================================
class DedupCollector:
    """模拟真实 ``CollectorService.enqueue`` 的去重语义：同标题不产生重复任务。"""

    def __init__(self, items):
        self.items = items
        self.enqueue_calls = 0

    def collect(self):
        stats = {
            "total_sources": 1, "ok_sources": 1, "failed_sources": 0,
            "sources": [{"name": "fake", "status": "OK", "item_count": len(self.items),
                         "error": ""}],
        }
        return FakeResult(stats=stats, items=list(self.items), raw=len(self.items))

    def enqueue(self, queue, result):
        from ttauto.collector import make_dedup_key

        self.enqueue_calls += 1
        enqueued = skipped = 0
        for item in result.items:
            _, created = queue.create_task(
                task_type="hotspot", dedup_key=make_dedup_key(item["title"]),
                title=item["title"], source="fake", source_url="https://example.com/",
                payload=dict(item),
            )
            if created:
                enqueued += 1
            else:
                skipped += 1
        return {"enqueued": enqueued, "skipped_existing": skipped}


def test_video_media_check_deferred_without_ffmpeg(app_config, queue, media_service,
                                                    media_registry, make_mock_client,
                                                    mp4_bytes, seed):
    """§八.9：FFmpeg 未安装时，视频检查必须如实标记「未完成」（DEFERRED），不得假装通过。"""
    res = media_service.import_asset(
        source_url="https://self.example.com/clip.mp4", media_type="video",
        trend_id="t-video-deferred", rights_status="owned",
        license_evidence="自有拍摄素材", data=mp4_bytes, filename="clip.mp4",
    )
    assert res.saved_file is True
    rec = res.record
    assert rec.verification_status == "DEFERRED"        # 未完成，而不是 VERIFIED
    assert "FFmpeg" in rec.verification_notes
    assert "时长" in rec.verification_notes              # 明确列出未做的检查项
    assert rec.publish_candidate is True                 # 容器级检查通过，可作候选

    seed(queue, title="视频热点标题", trend_id="t-video-deferred")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())
    report = runner.run_once(mode="dry_run", content_types=[VIDEO], max_calls=1)

    assert report.model_calls == 1
    assert report.outcomes[0]["final_status"] == QUALITY_PASSED
    assert report.outcomes[0]["media_ready"] is False
    task = queue.get_task(report.outcomes[0]["task_id"])
    assert task.payload["video_render"]["publish_authorized"] is False
    assert task.payload["rights_check"]["ok"] is False
    # 素材依旧停在 DEFERRED：转码 / 时长 / 音视频同步没有被假装完成
    present = [a for a in media_registry.list_by_trend("t-video-deferred") if a.file_present]
    assert [a.verification_status for a in present] == ["DEFERRED"]
    assert report.real_publish_executed is False


def test_repeated_run_does_not_create_duplicate_tasks(app_config, queue, media_service,
                                                       media_registry, make_mock_client):
    """§八.11：重复运行不得重复创建任务（dedup_key 唯一约束生效）。"""
    items = [{"title": "重复采集热点一"}, {"title": "重复采集热点二"}]
    collector = DedupCollector(items)
    runner = _runner(app_config, queue, media_service, media_registry,
                     make_mock_client(), collector=collector)

    before = queue.stats()["total"]
    first = runner.run_once(mode="dry_run", collect=True,
                            content_types=[MICRO_POST], max_calls=0)
    after_first = queue.stats()["total"]
    assert after_first == before + 2
    assert first.collector["enqueue"]["enqueued"] == 2
    assert first.model_calls == 0                      # max_calls=0 → 不调用模型

    second = runner.run_once(mode="dry_run", collect=True,
                             content_types=[MICRO_POST], max_calls=0)
    assert queue.stats()["total"] == after_first       # 总数不变，没有重复创建
    assert second.collector["enqueue"]["enqueued"] == 0
    assert second.collector["enqueue"]["skipped_existing"] == 2


def test_budget_zero_never_calls_model(app_config, queue, media_service,
                                       media_registry, make_mock_client, seed):
    """§八.15 边界：预算为 0 时必须在调用模型之前就停下来。"""
    seed(queue, title="预算边界热点")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=0)

    assert report.model_calls == 0
    assert report.outcomes == []
    assert report.skipped.get("budget_exhausted") == 1
    # 任务仍停在 COLLECTED / SELECTED，未被消费
    task = queue.list_tasks(status=COLLECTED, limit=5)
    assert task, "任务不应被领取"


def test_daily_report_statistics_match_database(app_config, queue, media_service,
                                                 media_registry, seed, tmp_path):
    """§八.12：日报统计必须与 SQLite 中的实际记录一致。

    这里的「一致」是**用独立 SQL 复现**，不是拿同一个函数再算一遍糊过去。
    """
    import json as _json

    from ttauto.scheduler import DailyQuota, compute_daily_counters

    seed(queue, title="日报热点甲")
    seed(queue, title="日报热点乙")
    runner = _runner(app_config, queue, media_service, media_registry, make_distinct_client())
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST])

    day = report.counters_after["day"]
    daily_md = tmp_path / "reports" / f"daily-{day}.md"
    assert daily_md.is_file()
    text = daily_md.read_text(encoding="utf-8")

    # 用全新连接重新统计，验证报告数字不是内存里的临时值
    live = compute_daily_counters(queue, DailyQuota.from_config(app_config),
                                  day=day, media_registry=media_registry)
    assert report.counters_after["generated_total"] == live.generated_total
    assert report.counters_after["quality_passed"] == live.quality_passed
    assert report.counters_after["publish_candidates"] == live.publish_candidates
    assert live.generated_total >= 1

    # ---- 独立 SQL 复核：日报里每一个数字都能被查出来 ----
    rows = queue.conn.execute(
        "SELECT status, payload_json FROM tasks WHERE payload_json LIKE '%\"generation\"%'"
    ).fetchall()
    sql_generated = 0
    sql_quality_ok = 0
    sql_blocked = 0
    sql_model_failed = 0
    for r in rows:
        payload = _json.loads(r["payload_json"] or "{}")
        gen = payload.get("generation") or {}
        if str(gen.get("generated_at") or "")[:10] != day:
            continue
        if not gen.get("ok"):
            sql_model_failed += 1
            continue
        sql_generated += 1
        if r["status"] in ("QUALITY_PASSED", "READY", "RUNNING"):
            sql_quality_ok += 1
        elif r["status"] == "FAILED":
            sql_blocked += 1

    assert sql_generated == live.generated_total
    assert sql_quality_ok == live.quality_passed
    assert sql_blocked == live.quality_blocked
    assert sql_model_failed == live.model_call_failed

    # ---- 报告文本里的行必须与该口径对应 ----
    assert (f"| 文案生成成功数 | generated_at=当日 | "
            f"{report.counters_before['generated_total']} | {live.generated_total} |") in text
    assert f"| 内容质量拦截数 | generated_at=当日 | " in text
    assert f"| 真实发布数 | published_at=当日 | " in text
    assert f"目标合计 {report.quota['total']}" in text
    assert "是否执行真实发布：**否**" in text
    # 口径说明必须写进报告本身，读表的人不用去翻代码
    assert "## 五、口径说明（读表前请先看这里）" in text
    assert "`generated_total`" in text
    assert "`quality_blocked`" in text


def test_run_overrides_cannot_raise_configured_caps(
        app_config, queue, media_service, media_registry, make_mock_client, seed):
    app_config.scheduler.max_model_calls_per_run = 1
    app_config.scheduler.max_tasks_per_run = 1
    for i in range(3):
        seed(queue, title=f"配置上限热点{i}")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST],
                             max_calls=100, max_tasks=100)
    assert not report.aborted
    assert report.model_calls == 1
    assert report.budget["max_model_calls"] == 1
    assert len(report.outcomes) == 1
    assert any("max_calls" in warning for warning in report.warnings)
    assert any("max_tasks" in warning for warning in report.warnings)
    assert report.real_publish_executed is False


def test_zero_budget_stops_before_topic_review(
        app_config, queue, media_service, media_registry, make_mock_client, seed, monkeypatch):
    seed(queue, title="零预算选题热点")
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())

    def forbidden(*args, **kwargs):
        raise AssertionError("zero attempt budget must stop before topic review")

    monkeypatch.setattr(runner.pipeline, "review_topic", forbidden)
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=0)
    assert not report.aborted
    assert report.model_calls == 0
    assert not report.outcomes
    assert report.skipped.get("budget_exhausted") == 1


def test_invalid_run_override_stops_before_recovery(
        app_config, queue, media_service, media_registry, make_mock_client, monkeypatch):
    runner = _runner(app_config, queue, media_service, media_registry, make_mock_client())

    def forbidden(*args, **kwargs):
        raise AssertionError("invalid override must stop before recovery")

    monkeypatch.setattr(queue, "recover_interrupted", forbidden)
    report = runner.run_once(mode="dry_run", content_types=[MICRO_POST], max_calls=-1)
    assert report.aborted
    assert "invalid requested run limit" in report.abort_reason
    assert not report.outcomes
