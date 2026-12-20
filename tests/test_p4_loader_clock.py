"""锁死 loader 来源注册表 / 配置日期校验跟注入的上海时钟走，而不是 date.today()。

不放宽既有审批完整性、未来日期、权益或配额断言。
"""
from __future__ import annotations

import ast
import datetime as dt
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from ttauto.config import ConfigError, load_config
from ttauto.timeutil import get_tz, now_iso, today as shanghai_today

TZ = "Asia/Shanghai"
# 固定注入日，用于「注入 today 被遵守」与远未来日期不得放宽
SH_NOW = datetime(2026, 11, 14, 0, 30, 0, tzinfo=get_tz(TZ))
SH_DAY = date(2026, 11, 14)
APPROVED_BASIS = (
    "中央级新闻网站；RSS 为站方公开发布；正文容器稳定；2026-11-05 实测 2/2 抽取成功"
)


def _inject_shanghai(monkeypatch, when: datetime) -> None:
    """只注入 timeutil.now；now_iso / today 都经 now 派生，不另起一套时钟。"""
    import ttauto.timeutil as tu

    if when.tzinfo is None:
        when = when.replace(tzinfo=tu.get_tz(TZ))
    monkeypatch.setattr(tu, "now", lambda tz_name=None: when)


def _write_config(tmp_path: Path, checked_at: str) -> Path:
    cfg = {
        "app": {"mode": "dry_run"},
        "news": {
            "registry_enabled": True,
            "sources": [{
                "name": "news_src",
                "source_name": "中国新闻网",
                "adapter": "news_rss",
                "url": "https://www.chinanews.com.cn/rss/scroll-news.xml",
                "domains": ["chinanews.com.cn"],
                "registry": {
                    "source_type": "state_media",
                    "approval_status": "SOURCE_APPROVED",
                    "approval_basis": APPROVED_BASIS,
                    "checked_at": checked_at,
                    "approved_by": "ops",
                },
            }],
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return path


def test_registry_checked_at_follows_shanghai_today_when_date_today_lags(
        tmp_path, monkeypatch):
    """date.today() 落后一天时，checked_at 等于上海日必须仍被接受。

    分歧由注入的上海时钟制造，不依赖进程 TZ，也不去改不可变的
    ``datetime.date.today``（Python 3.13 不允许）。
    """
    lag = dt.date.today()
    sh_day = lag + timedelta(days=1)
    sh_now = datetime(sh_day.year, sh_day.month, sh_day.day, 0, 30, 0, tzinfo=get_tz(TZ))
    _inject_shanghai(monkeypatch, sh_now)
    assert dt.date.today() == lag
    assert shanghai_today(TZ) == sh_day
    assert now_iso(TZ)[:10] == sh_day.isoformat()
    assert dt.date.today() != shanghai_today(TZ)
    # 若仍走 date.today()，上海当日会被当成未来日期拒掉
    cfg = load_config(_write_config(tmp_path, sh_day.isoformat()), use_env=False)
    assert cfg.news.sources[0].checked_at == sh_day.isoformat()
    assert cfg.news.sources[0].approval_status == "SOURCE_APPROVED"


def test_registry_checked_at_still_rejects_future_vs_shanghai_when_date_today_is_later(
        tmp_path, monkeypatch):
    """注入的上海日早于 checked_at 时，即使 date.today() 已到该日，也必须拒绝。不得放宽。"""
    later = dt.date.today()
    sh_day = later - timedelta(days=1)
    early = datetime(sh_day.year, sh_day.month, sh_day.day, 16, 0, 0, tzinfo=get_tz(TZ))
    _inject_shanghai(monkeypatch, early)
    assert shanghai_today(TZ) == sh_day
    assert dt.date.today() == later
    assert dt.date.today() != shanghai_today(TZ)
    with pytest.raises(ConfigError, match="不得晚于今天"):
        load_config(_write_config(tmp_path, later.isoformat()), use_env=False)


def test_registry_checked_at_honors_injected_shanghai_today(tmp_path, monkeypatch):
    """注入的上海 today 必须被校验遵守：当日通过，次日拒绝。"""
    injected = datetime(2026, 12, 1, 12, 0, 0, tzinfo=get_tz(TZ))
    _inject_shanghai(monkeypatch, injected)
    assert shanghai_today(TZ) == date(2026, 12, 1)
    assert now_iso(TZ)[:10] == "2026-12-01"
    cfg = load_config(_write_config(tmp_path, "2026-12-01"), use_env=False)
    assert cfg.news.sources[0].checked_at == "2026-12-01"
    future = tmp_path / "future"
    future.mkdir()
    with pytest.raises(ConfigError, match="不得晚于今天"):
        load_config(_write_config(future, "2026-12-02"), use_env=False)


def test_registry_checked_at_still_rejects_far_future_under_injected_clock(
        tmp_path, monkeypatch):
    """既有「2099 未来日期」断言不得因换时钟而放宽。"""
    _inject_shanghai(monkeypatch, SH_NOW)
    assert shanghai_today(TZ) == SH_DAY
    with pytest.raises(ConfigError, match="不得晚于今天"):
        load_config(_write_config(tmp_path, "2099-01-01"), use_env=False)


def test_loader_config_date_check_has_no_executable_date_today():
    """本路径产品代码不得再留下可执行的 date.today()。"""
    import ttauto.config.loader as loader_mod

    src_path = Path(loader_mod.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "today":
            hits.append(getattr(node, "lineno", None))
    assert hits == [], f"loader.py still has executable .today() at lines {hits}"
