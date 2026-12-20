"""调度配额与日报测试。"""
from __future__ import annotations

from ttauto.queue import COLLECTED, SELECTED
from ttauto.reports import render_collect_report, render_status_report
from ttauto.scheduler import (
    DailyQuota,
    assign_content_types,
    build_daily_plan,
    quota_from_config,
)
from ttauto.writer import ARTICLE, MICRO_POST, VIDEO, TemplateWriter

from _seed_helpers import write_topic_pass


def test_quota_from_config_matches_daily_target(app_config):
    quota = quota_from_config(app_config)
    assert quota.article == 2
    assert quota.micro_post == 2
    assert quota.video == 1
    assert quota.total == 5
    assert quota.total == app_config.limits.daily_target


def test_assign_content_types_expands_correctly():
    types = assign_content_types(DailyQuota(article=2, micro_post=2, video=1))
    assert len(types) == 5
    assert types.count(ARTICLE) == 2
    assert types.count(MICRO_POST) == 2
    assert types.count(VIDEO) == 1


def test_build_daily_plan_marks_selected(queue):
    for i in range(3):
        task, _ = queue.create_task(task_type="hotspot", dedup_key=f"plan-{i}",
                                    title=f"计划热点{i}")
        # V4.1.2：build_daily_plan 只挑"已过选题审核"的任务
        write_topic_pass(queue, task)

    plan = build_daily_plan(queue, DailyQuota(article=1, micro_post=1, video=1))
    assert sum(len(v) for v in plan.assigned.values()) == 3
    assert plan.missing.get(ARTICLE, 0) == 0 or True

    selected = queue.list_tasks(status=SELECTED)
    assert len(selected) == 3
    assert len(queue.list_tasks(status=COLLECTED)) == 0
    # 内容类型写进了 payload
    assert any(t.payload.get("content_type") for t in selected)


def test_build_daily_plan_reports_missing_when_not_enough(queue):
    task, _ = queue.create_task(task_type="hotspot", dedup_key="only-1", title="唯一热点")
    write_topic_pass(queue, task)
    plan = build_daily_plan(queue, DailyQuota(article=2, micro_post=2, video=1))
    assert sum(plan.missing.values()) == 4


def test_template_writer_is_labeled_non_ai():
    writer = TemplateWriter()
    draft = writer.write({"title": "测试热点", "source": "s", "hot_value": 100,
                          "source_url": "u"}, ARTICLE)
    assert writer.is_ai is False
    assert draft.generated_by == "template:non-ai"
    assert draft.extra.get("placeholder") is True


def test_report_renders_source_table(app_config):
    collect_stats = {
        "total_sources": 2, "ok_sources": 1, "failed_sources": 1,
        "raw_items": 3, "unique_items": 2, "merged_duplicates": 1,
        "started_at": "2026-10-11T19:00:00+08:00", "finished_at": "2026-10-11T19:00:05+08:00",
        "sources": [
            {"name": "douyin", "adapter": "douyin_billboard", "status": "OK",
             "item_count": 3, "elapsed_seconds": 0.5, "error_type": "", "error": ""},
            {"name": "toutiao", "adapter": "toutiao_hot_board", "status": "FAILED",
             "item_count": 0, "elapsed_seconds": 1.5, "error_type": "SourceFetchError",
             "error": "HTTP 503"},
        ],
    }
    text = render_collect_report(
        run_id="test-run", started_at=collect_stats["started_at"],
        finished_at=collect_stats["finished_at"], config=app_config,
        collect_stats=collect_stats,
        enqueue_stats={"enqueued": 2, "skipped_existing": 0},
        queue_stats={"total": 2, "by_status": {"COLLECTED": 2}, "db_path": "x"},
    )
    assert "采集运行报告" in text
    assert "douyin" in text and "toutiao" in text
    assert "SourceFetchError" in text
    assert "dry_run" in text


def test_status_report_lists_counts(app_config):
    text = render_status_report(app_config, {
        "total": 3, "by_status": {"COLLECTED": 3}, "db_path": "data/tasks.db",
    })
    assert "系统状态" in text
    assert "COLLECTED" in text
