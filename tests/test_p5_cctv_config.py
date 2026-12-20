"""config.yaml 央视网四条草案来源的配置锁（离线，只读仓库内 config.yaml）。

锁住：四条由用户尘 张于 2026-11-22 04:45（Asia/Shanghai）亲自批准为 SOURCE_APPROVED
（卡片多选 4/4，D-044），approved_by=尘 张、enabled 仍为 false；domains 按频道收窄、只用
获批的三个 JSONP 频道；既有来源与 app.mode 不变；KNOWN 来源（夹具注册表）的正文数字仍不进
事实白名单，并以真实配置的 APPROVED 注册表做正对照。
"""
from __future__ import annotations

from pathlib import Path

from content_quality import source_registry as sr
from ttauto.collector import cctv
from ttauto.config import load_config

ROOT = Path(__file__).resolve().parents[1]
CCTV = ("cctv_sports", "cctv_tech", "cctv_ent", "cctv_society")


def _cfg():
    return load_config(ROOT / "config.yaml", use_env=False)


def _by_name():
    return {s.name: s for s in _cfg().news.sources}


def test_four_cctv_sources_user_approved_still_disabled():
    srcs = _by_name()
    for name in CCTV:
        s = srcs[name]
        assert s.enabled is False
        assert s.approval_status == "SOURCE_APPROVED"
        assert s.approved_by == "尘 张"
        assert s.checked_at == "2026-11-22"
        assert s.source_type == "state_media"
        assert len(s.approval_basis) >= 10
        assert "亲自批准" in s.approval_basis and "4/4" in s.approval_basis
        assert "2026-11-22 04:45" in s.approval_basis
        assert s.adapter in cctv.CCTV_ADAPTERS
        assert s.published_at_source == "page_meta"
        cctv.check_list_url(s)                    # 入口均过适配器守门
        assert not cctv.robots_forbidden(s.url)


def test_cctv_domains_narrowed_per_channel():
    srcs = _by_name()
    assert srcs["cctv_sports"].adapter == cctv.ADAPTER_CCTV_SPORTS
    assert srcs["cctv_sports"].domains == ("sports.cctv.com",)
    assert srcs["cctv_sports"].content_xpath == ("//div[@id='content_area']",)
    for name in ("cctv_tech", "cctv_ent", "cctv_society"):
        s = srcs[name]
        assert s.adapter == cctv.ADAPTER_CCTV_JSONP
        assert s.domains == ("news.cctv.com",)
        assert s.content_xpath == ()              # 不配宽泛 content XPath
    for s in srcs.values():
        assert "cctv.com" not in s.domains        # 不用整个 cctv.com 兜底


def test_existing_sources_and_mode_unchanged():
    cfg = _cfg()
    assert cfg.app.mode == "dry_run"
    srcs = {s.name: s for s in cfg.news.sources}
    expected = {
        "chinanews_scroll": (True, "SOURCE_KNOWN"),
        "people_politics": (True, "SOURCE_KNOWN"),
        "xinhua_politics": (True, "SOURCE_KNOWN"),
        "chinanews_sports": (False, "SOURCE_APPROVED"),
        "chinanews_life": (False, "SOURCE_APPROVED"),
    }
    assert set(srcs) == set(expected) | set(CCTV)
    for name, (enabled, status) in expected.items():
        assert (srcs[name].enabled, srcs[name].approval_status) == (enabled, status)
        assert srcs[name].adapter == "news_rss"


def test_config_registry_marks_cctv_approved_by_user():
    reg = sr.build_registry(_cfg().news.sources)
    for name in CCTV:
        assert reg[name]["approval_status"] == "SOURCE_APPROVED"
        assert reg[name]["approved_by"] == "尘 张"


def _known_fixture_registry():
    """夹具注册表：把真实配置里的 cctv_tech 改回 SOURCE_KNOWN（仅此测试内存中）。"""
    from dataclasses import replace

    tech = _by_name()["cctv_tech"]
    known = replace(tech, approval_status="SOURCE_KNOWN", approved_by="",
                    approval_basis="测试夹具：仅身份确认、未批准的 KNOWN 状态。")
    reg = sr.build_registry([known])
    assert reg["cctv_tech"]["approval_status"] == "SOURCE_KNOWN"     # 不是空断言
    return reg


def test_config_known_cctv_body_numbers_not_in_fact_whitelist(monkeypatch):
    """夹具注册表：KNOWN 的 cctv_tech 正文数字不得进入白名单（批准后仍锁住 KNOWN 语义）。"""
    from content_quality import fact_checker
    from test_p5_cctv_sources import _collected_item, _topic_from_item

    monkeypatch.setattr("ttauto.collector.news.now_iso",
                        lambda tz=None: "2026-11-22T03:06:25+08:00")
    topic = _topic_from_item(_collected_item())
    assert topic["source"] == "cctv_tech"
    with sr.override_registry(_known_fixture_registry()):
        ok, _reason = sr.body_usable_as_evidence(topic)
        nums = fact_checker.allowed_numbers(fact_checker.build_evidence_text(topic))
    assert ok is False
    assert "3721" not in nums and "58" not in nums


def test_config_approved_cctv_body_numbers_enter_positive_control():
    """正对照：真实 config.yaml 的 APPROVED 注册表下，同一条正文数字进入白名单。"""
    from content_quality import fact_checker
    from test_p5_cctv_sources import _collected_item, _topic_from_item

    topic = _topic_from_item(_collected_item())
    with sr.override_registry(sr.build_registry(_cfg().news.sources)):
        ok, _reason = sr.body_usable_as_evidence(topic)
        nums = fact_checker.allowed_numbers(fact_checker.build_evidence_text(topic))
    assert ok is True
    assert "3721" in nums and "58" in nums
