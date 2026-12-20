"""V4.2-B1.2 / 第 6 步 T-11：新闻来源准入机制。

## 本文件锁死的边界

``SOURCE_APPROVED`` **只表示"这家媒体的正文可以作为待核验的证据材料"**。
它不表示内容为真，不表示审核通过，不解锁任何一个 PASS。所以这里既测
"批准之后能做什么"，也逐条测"批准之后**仍然不能**做什么"。

## 状态语义（四级，只能向下不能向上）

====================  ============================================================
级别                   含义
====================  ============================================================
``SOURCE_APPROVED``   身份已核实 + 人工审批通过 → 正文可进 ``allowed_numbers``
``SOURCE_KNOWN``      身份已核实，**未**审批 → 正文只能当背景
``SOURCE_UNKNOWN``    未登记 / host 不匹配 / 机制关闭 → 正文不进提示词
``SOURCE_REJECTED``   明确拒绝 → 与 UNKNOWN 同样不可用，但原因不同、必须可区分
====================  ============================================================

``effective_status`` 永远不高于 ``declared_status``：配置写 APPROVED 而 host 不匹配
时结果是 UNKNOWN —— 这条防的是"声明即通过"。

全部离线；不修改生产 ``config.yaml``（只在 ``tmp_path`` 里构造配置片段）。
"""
from __future__ import annotations

import datetime as _dt

import pytest
import yaml

from content_quality import source_registry as sr
from content_quality import topic_gate
from ttauto.config import ConfigError, load_config

from _b12_helpers import (
    APPROVED_BASIS,
    SAMPLE_BODY,
    approved_registry,
    hotspot_topic,
    make_ctx,
    make_draft,
    news_block,
    news_topic,
    sha256_text,
)

# ======================================================================
# 一、resolve：规则顺序与"只能向下"
# ======================================================================
def test_hotspot_topic_resolves_to_none():
    """没有 news 段 = 不是新闻选题。机制对热榜**零影响**。"""
    assert sr.resolve(hotspot_topic()) is None


def test_approved_source_resolves_to_approved():
    with sr.override_registry(approved_registry()):
        p = sr.resolve(news_topic())
    assert p is not None
    assert p.effective_status == sr.SOURCE_APPROVED
    assert p.declared_status == sr.SOURCE_APPROVED
    assert p.host_ok is True
    assert p.is_admitted is True
    assert p.reason.startswith("approved")
    # 七属性逐项可读，不是压成一个布尔
    for key in ("P1_identity", "P2_domain_trust", "P3_original_publish",
                "P4_reprint", "P5_independent", "P6_content", "P7_published_at"):
        assert key in p.dimensions


def test_declared_approved_but_host_mismatch_falls_back_to_unknown():
    """**声明即通过**防线：配置写 APPROVED，host 对不上 → UNKNOWN。"""
    topic = news_topic(news=news_block(original_url="https://evil.example.org/x",
                                       final_url="https://evil.example.org/x"))
    with sr.override_registry(approved_registry()):
        p = sr.resolve(topic)
    assert p.effective_status == sr.SOURCE_UNKNOWN
    assert p.declared_status == sr.SOURCE_APPROVED        # 申报值保留，便于审计
    assert p.host_ok is False
    assert p.reason.startswith("host_mismatch")
    assert p.is_admitted is False


def test_final_url_host_is_checked_not_only_original_url():
    """一个 302 就能把内容换到任意站点，所以 P1/P3 必须看 ``final_url``。"""
    topic = news_topic(news=news_block(final_url="https://evil.example.org/redirected"))
    with sr.override_registry(approved_registry()):
        p = sr.resolve(topic)
    assert p.effective_status == sr.SOURCE_APPROVED           # original_url 仍合规
    assert p.dimensions["P3_original_publish"] == "redirected"

    both_bad = news_topic(news=news_block(original_url="https://evil.example.org/a",
                                          final_url="https://evil.example.org/b"))
    with sr.override_registry(approved_registry()):
        assert sr.resolve(both_bad).effective_status == sr.SOURCE_UNKNOWN


def test_unregistered_source_is_unknown_with_reason():
    with sr.override_registry({}):
        p = sr.resolve(news_topic())
    assert p.effective_status == sr.SOURCE_UNKNOWN
    assert p.reason.startswith("not_registered")


def test_registry_disabled_degrades_everything_to_unknown():
    """``registry_enabled=false`` 是回滚方向：忽略注册表，**永远比现状更严格**。"""
    topic = news_topic()
    with sr.override_registry(approved_registry()):
        assert sr.resolve(topic, enabled=False).effective_status == sr.SOURCE_UNKNOWN
        assert sr.resolve(topic, enabled=False).reason.startswith("registry_disabled")
        # 关闭开关不会把任何来源变宽
        assert sr.body_usable_as_evidence(topic)[0] is True
    with sr.override_registry(approved_registry()):
        ok, reason = sr.body_usable_as_evidence(topic)
        assert ok is True


def test_rejected_is_distinguishable_from_unknown():
    reg = approved_registry()
    reg["chinanews_scroll"] = dict(reg["chinanews_scroll"],
                                   approval_status="SOURCE_REJECTED")
    with sr.override_registry(reg):
        p = sr.resolve(news_topic())
    assert p.effective_status == sr.SOURCE_REJECTED
    assert p.is_rejected is True
    assert p.is_admitted is False
    assert p.reason.startswith("declared_rejected")

    with sr.override_registry({}):
        q = sr.resolve(news_topic())
    assert q.effective_status == sr.SOURCE_UNKNOWN
    assert q.reason != p.reason, "拒绝与未登记必须能区分，否则运营看不出该不该复审"


def test_normalize_status_never_upgrades_unknown_strings():
    for bad in ("", None, "APPROVED", "approved ", "随便写", "SOURCE_TRUSTED"):
        assert sr.normalize_status(bad) == sr.SOURCE_UNKNOWN
    for good in sr.SOURCE_GRADES:
        assert sr.normalize_status(good) == good
        assert sr.normalize_status(good.lower()) == good


def test_host_matches_is_suffix_only_without_wildcards():
    assert sr.host_matches("www.chinanews.com.cn", ["chinanews.com.cn"]) is True
    assert sr.host_matches("sub.chinanews.com.cn", ["chinanews.com.cn"]) is True
    assert sr.host_matches("evilchinanews.com.cn", ["chinanews.com.cn"]) is False
    assert sr.host_matches("chinanews.com.cn.evil.org", ["chinanews.com.cn"]) is False
    # 不支持 *.x.com 这种泛化（会把准入面放宽）
    assert sr.host_matches("a.example.com", ["*.example.com"]) is False


# ======================================================================
# 二、body_usable_as_evidence：四条件逐条
# ======================================================================
@pytest.mark.parametrize("overrides, token", [
    ({"content_status": "TOO_SHORT"}, "content_status"),
    ({"content": "", "content_sha256": ""}, "content_empty"),
    ({"content_sha256": "not-a-sha"}, "content_sha256_invalid"),
    ({"published_at": "", "published_at_status": "MISSING"}, "published_at_unusable"),
    ({"published_at": "2026-11-05T15:51:41+08:00", "published_at_status": "ERROR"},
     "published_at_unusable"),
])
def test_each_condition_alone_blocks_body_evidence(overrides, token):
    topic = news_topic(news=news_block(**overrides))
    with sr.override_registry(approved_registry()):
        ok, reason = sr.body_usable_as_evidence(topic)
    assert ok is False
    assert token in reason


def test_source_grade_alone_blocks_body_evidence():
    topic = news_topic()
    with sr.override_registry(known_registry_safe()):
        ok, reason = sr.body_usable_as_evidence(topic)
    assert ok is False
    assert "source_not_approved" in reason


def known_registry_safe():
    reg = approved_registry()
    reg["chinanews_scroll"] = dict(reg["chinanews_scroll"],
                                   approval_status="SOURCE_KNOWN",
                                   approval_basis="", approved_by="")
    return reg


def test_all_four_conditions_satisfied_is_the_only_way_in():
    topic = news_topic()
    with sr.override_registry(approved_registry()):
        ok, reason = sr.body_usable_as_evidence(topic)
    assert (ok, reason) == (True, "ok")


def test_sha_must_be_twelve_lowercase_hex():
    assert sr.is_valid_sha256(sha256_text("x")) is True
    assert sr.is_valid_sha256(sha256_text("x").upper()) is False
    assert sr.is_valid_sha256(sha256_text("x")[:63]) is False
    assert sr.is_valid_sha256("") is False


# ======================================================================
# 三、独立来源计数：单一来源永远拿不到多源互证
# ======================================================================
def test_independent_source_count_dedupes_three_ways():
    entries = [
        {"source_name": "A", "source_host": "a.com", "content_sha256": sha256_text("1")},
        {"source_name": "A2", "source_host": "a.com", "content_sha256": sha256_text("2")},
        {"source_name": "B", "source_host": "b.com", "content_sha256": sha256_text("1")},
        {"source_name": "C", "source_host": "c.com", "content_sha256": sha256_text("3"),
         "is_reprint": True},
        {"source_name": "D", "source_host": "d.com", "content_sha256": sha256_text("4"),
         "independent_source": False},
        {"source_name": "E", "source_host": "e.com", "content_sha256": sha256_text("5")},
    ]
    count, excluded = sr.independent_source_count(entries)
    assert count == 2, excluded                      # 只有 A(1) 与 E(5) 算独立
    reasons = {e["reason"] for e in excluded}
    assert {"same_host", "same_content", "reprint", "not_independent"} <= reasons


def test_single_source_can_never_reach_two():
    entries = [{"source_name": "A", "source_host": "a.com",
                "content_sha256": sha256_text("1")}]
    count, excluded = sr.independent_source_count(entries)
    assert count == 1 and excluded == []


def test_legacy_string_entries_are_counted_but_flagged():
    count, excluded = sr.independent_source_count(["中国新闻网", "中国新闻网", "新华社"])
    assert count == 2
    assert [e["reason"] for e in excluded].count("legacy_string_entry") == 2
    assert any(e["reason"] == "same_name" for e in excluded)


# ======================================================================
# 四、topic_gate 接入：来源分级必须影响选题判定
# ======================================================================
def _gate(topic):
    ctx = make_ctx(topic, draft=make_draft(title=str(topic.get("title") or "")))
    return topic_gate.check(ctx)


def test_approved_source_passes_source_dimension():
    topic = news_topic()
    with sr.override_registry(approved_registry()):
        res = _gate(topic)
    assert res.data["source_profile"]["effective_status"] == sr.SOURCE_APPROVED
    assert "TOPIC_SOURCE_UNTRUSTED" not in {f.code for f in res.findings}


def test_known_source_needs_review_with_major():
    topic = news_topic()
    with sr.override_registry(known_registry_safe()):
        res = _gate(topic)
    codes = {f.code for f in res.findings}
    assert "TOPIC_SOURCE_NOT_APPROVED" in codes
    assert res.status != "PASS"


def test_rejected_source_blocks():
    reg = approved_registry()
    reg["chinanews_scroll"] = dict(reg["chinanews_scroll"],
                                   approval_status="SOURCE_REJECTED")
    topic = news_topic()
    with sr.override_registry(reg):
        res = _gate(topic)
    codes = {f.code for f in res.findings}
    assert "TOPIC_SOURCE_REJECTED" in codes
    assert res.status == "FAIL"


def test_unregistered_news_source_is_untrusted():
    topic = news_topic()
    with sr.override_registry({}):
        res = _gate(topic)
    codes = {f.code for f in res.findings}
    assert "TOPIC_SOURCE_UNTRUSTED" in codes
    assert res.status != "PASS"


# ======================================================================
# 五、配置解析：审批信息必须完整，否则直接报错
# ======================================================================
def _write_config(tmp_path, registry: dict, *, enabled=True, name="news_src"):
    cfg = {
        "app": {"mode": "dry_run"},
        "news": {
            "registry_enabled": enabled,
            "sources": [{
                "name": name,
                "source_name": "中国新闻网",
                "adapter": "news_rss",
                "url": "https://www.chinanews.com.cn/rss/scroll-news.xml",
                "domains": ["chinanews.com.cn"],
                "registry": registry,
            }],
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return path


def _good_registry(**overrides):
    base = {
        "source_type": "state_media",
        "approval_status": "SOURCE_APPROVED",
        "approval_basis": APPROVED_BASIS,
        "checked_at": "2026-11-05",
        "approved_by": "ops",
    }
    base.update(overrides)
    return base


def test_config_parses_registry_block(tmp_path):
    cfg = load_config(_write_config(tmp_path, _good_registry()), use_env=False)
    src = cfg.news.sources[0]
    assert cfg.news.registry_enabled is True
    assert src.approval_status == sr.SOURCE_APPROVED
    assert src.source_type == "state_media"
    assert src.approval_basis == APPROVED_BASIS
    assert src.checked_at == "2026-11-05"
    assert src.approved_by == "ops"


def test_config_registry_enabled_can_be_switched_off(tmp_path):
    cfg = load_config(_write_config(tmp_path, _good_registry(), enabled=False),
                      use_env=False)
    assert cfg.news.registry_enabled is False


@pytest.mark.parametrize("overrides", [
    {"approval_status": "SOURCE_TRUSTED"},          # 枚举外的级
    {"approval_basis": "因为好"},                     # 依据不足 10 字
    {"approval_basis": ""},
    {"checked_at": "2026/11/05"},                    # 日期格式
    {"checked_at": ""},
    {"checked_at": "2099-01-01"},                     # 未来日期
    {"approved_by": ""},                              # 审批人缺失
])
def test_approved_without_complete_evidence_is_a_config_error(tmp_path, overrides):
    path = _write_config(tmp_path, _good_registry(**overrides))
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)


def test_unknown_source_type_is_tolerated(tmp_path):
    """``source_type`` 只是描述性标签，不参与判定，写错不阻断。"""
    cfg = load_config(_write_config(tmp_path, _good_registry(source_type="自媒体")),
                      use_env=False)
    assert cfg.news.sources[0].source_type == "unknown"


def test_non_approved_status_needs_no_basis(tmp_path):
    cfg = load_config(_write_config(
        tmp_path, {"approval_status": "SOURCE_KNOWN", "source_type": "state_media"}),
        use_env=False)
    assert cfg.news.sources[0].approval_status == sr.SOURCE_KNOWN


# ======================================================================
# 六、生产配置的批准来源：只允许用户亲自签过字的那几条
# ======================================================================
# 用户尘 张亲自批准的来源集合（必须精确相等，见 D-042 / D-044）：
# - 2026-11-22 03:19：「中新网·体育」「中新网·生活」
# - 2026-11-22 04:45：央视网体育、科技、文娱、社会（卡片 t186s618 多选 4/4）
# 其余候选一律未批。本测试把这一运营决策锁死。
USER_SIGNED_APPROVED_SOURCES = {
    "chinanews_sports": {
        "source_name": "中国新闻网·体育",
        "url": "https://www.chinanews.com.cn/rss/sports.xml",
        "approved_by": "尘 张",
        "checked_at": "2026-11-22",
    },
    "chinanews_life": {
        "source_name": "中国新闻网·生活",
        "url": "https://www.chinanews.com.cn/rss/life.xml",
        "approved_by": "尘 张",
        "checked_at": "2026-11-22",
    },
    "cctv_sports": {
        "source_name": "央视网·体育",
        "url": "https://sports.cctv.com/scrollnews/index.shtml",
        "approved_by": "尘 张",
        "checked_at": "2026-11-22",
    },
    "cctv_tech": {
        "source_name": "央视网·科技",
        "url": "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/tech_1.jsonp?cb=tech",
        "approved_by": "尘 张",
        "checked_at": "2026-11-22",
    },
    "cctv_ent": {
        "source_name": "央视网·文娱",
        "url": "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/ent_1.jsonp?cb=ent",
        "approved_by": "尘 张",
        "checked_at": "2026-11-22",
    },
    "cctv_society": {
        "source_name": "央视网·社会",
        "url": "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/society_1.jsonp?cb=society",
        "approved_by": "尘 张",
        "checked_at": "2026-11-22",
    },
}
STILL_KNOWN_SOURCES = ("chinanews_scroll", "people_politics", "xinhua_politics")


def test_production_config_approved_sources_match_user_signature():
    """把来源批成 APPROVED 是**运营决策**，不能由代码或测试代劳。

    原先这条断言要求生产配置里 APPROVED 集合为空，并写明：一旦有人真的改过配置，
    测试必须改写成记录审批依据与审批人。现已按用户亲笔批准更新。
    """
    cfg = load_config(use_env=False)
    by_name = {s.name: s for s in cfg.news.sources}
    statuses = {s.name: s.approval_status for s in cfg.news.sources}
    approved = [n for n, st in statuses.items() if st == sr.SOURCE_APPROVED]
    assert sorted(approved) == sorted(USER_SIGNED_APPROVED_SOURCES), (
        f"生产配置里的 APPROVED 来源是 {approved}，"
        "与用户亲自批准的集合（D-042 中新网两条 + D-044 央视四条）不一致。"
        "新增或撤销批准必须同时更新本测试与 DECISIONS.md。")
    for name, expect in USER_SIGNED_APPROVED_SOURCES.items():
        src = by_name[name]
        assert src.enabled is False, f"{name} 应为 enabled: false"
        assert src.approved_by == expect["approved_by"]
        assert src.checked_at == expect["checked_at"]
        assert src.url == expect["url"]
        assert src.source_name == expect["source_name"]
        assert src.source_type == "state_media"
        assert len(src.approval_basis) >= 10
        assert "亲自批准" in src.approval_basis
    for name in STILL_KNOWN_SOURCES:
        assert statuses[name] == sr.SOURCE_KNOWN, f"{name} 应仍为 SOURCE_KNOWN"
        assert by_name[name].approved_by == ""
        assert by_name[name].enabled is True
    assert cfg.news.registry_enabled is True
    assert cfg.app.mode == "dry_run"
    for name, st in statuses.items():
        assert st in sr.SOURCE_GRADES, f"{name} 的准入级别非法：{st}"


def test_registry_built_from_config_matches_source_keys():
    cfg = load_config(use_env=False)
    reg = sr.build_registry(cfg.news.sources)
    for s in cfg.news.sources:
        assert s.name in reg
        assert reg[s.name]["source_key"] == s.name
        assert reg[s.name]["approval_status"] == s.approval_status
        assert reg[s.name]["allowed_hosts"] == [d.lower() for d in s.domains]


# ======================================================================
# 七、红线：APPROVED 不解锁任何 PASS
# ======================================================================
def test_approval_produces_no_fact_verification_by_itself():
    """来源已批准 + 正文可作证据，但断言无依据 → 依然 FAIL。"""
    from content_quality import fact_checker

    topic = news_topic()
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次博览会共吸引参展企业 9999 家。"))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)
    assert res.status == "FAIL"
    assert "FACT_NUMBER_UNVERIFIED" in {f.code for f in res.findings}


def test_approval_is_not_a_field_on_claim_results():
    """结构层面的红线：``ClaimResult`` 里没有任何"来源级别"字段可被当成核验结论。"""
    from content_quality.models import ClaimResult

    fields = set(ClaimResult.__dataclass_fields__)
    assert not ({"source_grade", "approval_status", "is_admitted"} & fields)
    assert {"evidence_source", "evidence_excerpt_sha256"} <= fields
