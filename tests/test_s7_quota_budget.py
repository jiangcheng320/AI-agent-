# -*- coding: utf-8 -*-
"""阶段 1-S.7：配额与预算。

官方目标（reports/PHASE1S_FINAL_RISK_AND_NEXT_PHASE.md「阶段 1-S.7」，
并由 PROJECT_EXECUTIVE_SUMMARY.md 把 10/5/15 明确为三项 limits）：

* limits.article_target → 10
* limits.video_target → 5
* limits.daily_target → 15
* scheduler.max_model_calls_per_run → ≥15

本文件只验证配额/预算生效、不低于目标，以及调高配额不会打开运行开关、
不会放宽合规闸门。不启动调度器，不打开发布通道，不接入未授权后端。
"""
from __future__ import annotations

from pathlib import Path

from ttauto.config import load_config
from ttauto.config.loader import LimitsSection, SchedulerSection
from ttauto.scheduler import quota_from_config, quota_mismatch_warning


def _write_cfg(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "s7_config.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_project_config_limits_are_article_10_video_5_daily_15():
    """项目根 config.yaml 已按官方 10/5/15 落地（文章/视频/日总量）。"""
    cfg = load_config(use_env=False)
    assert cfg.limits.article_target == 10
    assert cfg.limits.video_target == 5
    assert cfg.limits.daily_target == 15
    assert cfg.limits.article_target >= 10
    assert cfg.limits.video_target >= 5
    assert cfg.limits.daily_target >= 15


def test_project_config_max_model_calls_per_run_at_least_15():
    cfg = load_config(use_env=False)
    assert cfg.scheduler.max_model_calls_per_run >= 15
    assert cfg.scheduler.max_model_calls_per_run == 15


def test_code_defaults_match_official_10_5_15_and_budget_15():
    """LimitsSection / SchedulerSection 无参默认值与官方目标一致。"""
    lim = LimitsSection()
    sch = SchedulerSection()
    assert lim.article_target == 10
    assert lim.video_target == 5
    assert lim.daily_target == 15
    assert sch.max_model_calls_per_run >= 15
    assert sch.max_model_calls_per_run == 15
    # 官方三项不含微头条；默认保持原值 2，不借本轮改写。
    assert lim.micro_post_target == 2
    # 发布硬上限与单次任务上限不在 S.7 范围内，保持原值。
    assert lim.publish_daily_cap == 10
    assert sch.max_tasks_per_run == 10


def test_loader_fallbacks_when_limits_and_budget_omitted(tmp_path):
    """配置省略 limits / max_model_calls_per_run 时，加载器回落值不得低于官方目标。"""
    path = _write_cfg(
        tmp_path,
        """
app:
  mode: dry_run
  timezone: Asia/Shanghai
""",
    )
    cfg = load_config(path, use_env=False)
    assert cfg.limits.article_target == 10
    assert cfg.limits.video_target == 5
    assert cfg.limits.daily_target == 15
    assert cfg.scheduler.max_model_calls_per_run >= 15
    assert cfg.scheduler.max_model_calls_per_run == 15
    assert cfg.limits.micro_post_target == 2


def test_explicit_legacy_override_still_honored(tmp_path):
    """显式写旧值 5/2/2/1 与预算 5 时仍按配置覆盖，不强制抬高夹具配额。"""
    path = _write_cfg(
        tmp_path,
        """
app:
  mode: dry_run
limits:
  daily_target: 5
  article_target: 2
  micro_post_target: 2
  video_target: 1
scheduler:
  max_model_calls_per_run: 5
""",
    )
    cfg = load_config(path, use_env=False)
    assert cfg.limits.daily_target == 5
    assert cfg.limits.article_target == 2
    assert cfg.limits.micro_post_target == 2
    assert cfg.limits.video_target == 1
    assert cfg.scheduler.max_model_calls_per_run == 5
    q = quota_from_config(cfg)
    assert (q.article, q.micro_post, q.video) == (2, 2, 1)
    assert q.total == 5
    assert quota_mismatch_warning(cfg) is None


def test_quota_from_official_config_reads_new_limits(tmp_path):
    path = _write_cfg(
        tmp_path,
        """
app:
  mode: dry_run
limits:
  daily_target: 15
  article_target: 10
  micro_post_target: 2
  video_target: 5
scheduler:
  max_model_calls_per_run: 15
""",
    )
    cfg = load_config(path, use_env=False)
    q = quota_from_config(cfg)
    assert q.article == 10
    assert q.video == 5
    assert q.micro_post == 2
    assert q.total == 17
    # 官方日总量 15 与三类之和 10+2+5=17 不一致；告警必须保留，不得为过关抹掉。
    warn = quota_mismatch_warning(cfg)
    assert warn is not None and "不一致" in warn
    assert "15" in warn and "17" in warn


def test_project_config_keeps_micro_post_and_records_sum_mismatch():
    """副本项目配置：微头条仍为 2，因此 10+2+5 与 daily_target 15 会告警。"""
    cfg = load_config(use_env=False)
    assert cfg.limits.micro_post_target == 2
    q = quota_from_config(cfg)
    assert q.total == (
        cfg.limits.article_target
        + cfg.limits.micro_post_target
        + cfg.limits.video_target
    )
    assert q.total == 17
    warn = quota_mismatch_warning(cfg)
    assert warn is not None and "不一致" in warn


def test_raising_quota_does_not_open_run_switches_or_publish_channel():
    cfg = load_config(use_env=False)
    assert cfg.app.mode == "dry_run"
    assert cfg.is_dry_run is True
    assert cfg.scheduler.enabled is False
    assert cfg.scheduler.collect_enabled is False
    assert cfg.publisher.enabled is False
    assert cfg.media.download_enabled is False
    # 本轮不得改这些既有字段
    assert cfg.scheduler.collect_on_daily is True
    assert cfg.news.enabled is True
    assert cfg.news.min_content_length == 120
    assert cfg.publisher.enabled is False
    assert cfg.app.mode != "publish"


def test_require_media_for_and_default_license_unchanged():
    cfg = load_config(use_env=False)
    assert list(cfg.media.require_media_for) == ["article", "video"]
    assert cfg.media.default_license == "unknown"


def test_raising_quota_does_not_relax_compliance_gates():
    cfg = load_config(use_env=False)
    assert cfg.pipeline.require_quality_check is True
    assert cfg.pipeline.require_rights_check is True
    assert cfg.pipeline.require_fact_check is True
    assert list(cfg.media.require_media_for) == ["article", "video"]
    assert cfg.media.default_license == "unknown"
    assert cfg.media.download_enabled is False
    assert cfg.publisher.enabled is False
    assert cfg.llm.forbid_unverified_specifics is True


def test_publish_daily_cap_and_max_tasks_per_run_not_changed_by_s7():
    """S.7 不改发布硬上限与单次任务上限；二者仍为 10，记入残留风险。"""
    cfg = load_config(use_env=False)
    assert cfg.limits.publish_daily_cap == 10
    assert cfg.scheduler.max_tasks_per_run == 10
    # 预算已提高到 ≥15，但单次任务上限仍是 10，单轮处理不完 15 条目标。
    assert cfg.scheduler.max_model_calls_per_run >= 15
    assert cfg.scheduler.max_tasks_per_run < cfg.limits.daily_target


def test_news_and_collect_on_daily_fields_exist_and_are_boolean_or_int():
    """不得借调配额改 news.enabled / collect_on_daily / min_content_length 的类型与存在性。"""
    cfg = load_config(use_env=False)
    assert cfg.news.enabled is True
    assert cfg.scheduler.collect_on_daily is True
    assert cfg.news.min_content_length == 120
