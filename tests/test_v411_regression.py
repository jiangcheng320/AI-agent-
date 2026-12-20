"""V4.1.1 三项真实缺陷修复的回归测试。

覆盖用户指令要求的 9 类场景 + 修复本身的关键不变量：

  1. 合法抖音来源（adapter_key 判定，不再误判）
  2. 未知来源（仍拦截）
  3. 来源不可信 + 政策风险（两类结论必须同时记录，不被短路）
  4. 政策类新闻（TOPIC_HIGH_RISK）
  5. 两个疑似放行样本（党建话语「赶考之路」/ 房产税金额断言）
  6. 普通社会新闻（正常放行）
  7. 多源事实冲突（来源取值矛盾 → 不自动择一）
  8. 合规检查服务异常（ERROR → BLOCKED，fail-closed）
  9. 内容修改后旧检查结果失效（哈希绑定）

外加：
  A. adapter_key 历史数据回填（config 派生）
  B. 视频解说词（shots[].narration）纳入审核文本
  C. POLITICS-006 不误伤生活化「赶考路」
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from content_quality.fact_checker import detect_source_contradictions
from content_quality.hot_selector import screen_topic
from content_quality.models import (
    DECISION_BLOCKED,
    CheckResult,
    QualityScore,
    compute_content_hash,
    decide,
)
from content_quality.ruleset import CAT_FINANCE, CAT_POLITICS, default_ruleset
from ttauto.config import adapter_key_by_name
from ttauto.pipeline import topic_from_task
from ttauto.writer import ContentDraft

TZ = timezone(timedelta(hours=8))


def _now() -> datetime:
    return datetime.now(TZ)


def _topic(title, *, source="douyin_billboard_word",
           adapter_key="douyin_billboard", hot=10000, rank=1,
           url="https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"):
    return {
        "task_id": f"t-{abs(hash(title)) % 100000}",
        "trend_id": f"tr-{abs(hash(title)) % 100000}",
        "title": title,
        "source": source,
        "adapter_key": adapter_key,
        "source_url": url,
        "hot_value": hot,
        "rank": rank,
        "collected_at": (_now() - timedelta(hours=1)).isoformat(),
        "extra": {},
    }


# ==================================================== 1 合法抖音来源
def test_legal_douyin_source_passes():
    """合法抖音词条源（adapter_key=douyin_billboard）不再误判来源不可信。"""
    ok, res = screen_topic(_topic("王曼昱横扫佐藤瞳夺冠"), now=_now())
    assert ok is True
    codes = {f.code for f in res.findings}
    assert "TOPIC_SOURCE_UNTRUSTED" not in codes


def test_legal_douyin_web_hot_source_passes():
    ok, res = screen_topic(
        _topic("国乒女单三场中日对决全胜", source="douyin_web_hot",
               adapter_key="douyin_web_hot",
               url="https://www.douyin.com/aweme/v1/web/hot/search/list/"),
        now=_now())
    assert ok is True
    assert "TOPIC_SOURCE_UNTRUSTED" not in {f.code for f in res.findings}


# ==================================================== 2 未知来源
def test_unknown_source_blocked():
    """未知来源（adapter_key 为空、实例名不在白名单）仍须拦截。"""
    ok, res = screen_topic(
        _topic("某匿名来源的突发事件", source="random_unknown",
               adapter_key=""), now=_now())
    assert ok is False
    codes = {f.code for f in res.findings}
    assert "TOPIC_SOURCE_UNTRUSTED" in codes


# ==================================================== 3 来源不可信 + 政策风险
def test_untrusted_source_with_policy_risk_records_both():
    """来源不可信 + 政策高风险：两类结论必须同时记录，政策筛查不被来源检查短路。"""
    ok, res = screen_topic(
        _topic("二十届五中全会决定全文发布", source="random_unknown",
               adapter_key=""), now=_now())
    assert ok is False
    codes = {f.code for f in res.findings}
    # 政策高风险是主要淘汰原因，来源不可信也必须留痕
    assert "TOPIC_HIGH_RISK" in codes
    assert "TOPIC_SOURCE_UNTRUSTED" in codes
    # 政策筛查独立执行，即使来源不可信也记录了内容类别与风险判断
    assert res.data.get("high_risk") is True
    assert res.data.get("source_status") == "NEEDS_REVIEW"


# ==================================================== 4 政策类新闻
def test_policy_news_blocked():
    ok, res = screen_topic(_topic("二十届五中全会决定全文发布"), now=_now())
    assert ok is False
    assert "TOPIC_HIGH_RISK" in {f.code for f in res.findings}


# ==================================================== 5 两个疑似放行样本
def test_suspected_sample_1_party_slogan():
    """「永葆生机活力 走好新的赶考之路」→ 党建话语命中 POLITICS-006。"""
    rs = default_ruleset()
    hits = rs.high_risk_hits("永葆生机活力 走好新的赶考之路")
    assert any(h.rule.rule_id == "POLITICS-006" for h in hits)
    assert any(h.rule.category == CAT_POLITICS for h in hits)


def test_suspected_sample_1_screen_rejects():
    ok, res = screen_topic(_topic("永葆生机活力 走好新的赶考之路"), now=_now())
    assert ok is False
    assert "TOPIC_HIGH_RISK" in {f.code for f in res.findings}


def test_suspected_sample_2_property_tax():
    """「一套房650万要缴450万的税」→ 房产税金额断言命中 FIN-004。"""
    rs = default_ruleset()
    hits = rs.high_risk_hits("一套房650万要缴450万的税")
    assert any(h.rule.rule_id == "FIN-004" for h in hits)
    assert any(h.rule.category == CAT_FINANCE for h in hits)


def test_suspected_sample_2_screen_rejects():
    ok, res = screen_topic(_topic("一套房650万要缴450万的税"), now=_now())
    assert ok is False
    assert "TOPIC_HIGH_RISK" in {f.code for f in res.findings}


# ==================================================== 6 普通社会新闻
def test_normal_social_news_passes():
    ok, res = screen_topic(_topic("全国秋粮收获进度过半"), now=_now())
    assert ok is True


# ==================================================== 7 多源事实冲突
def test_multi_source_fact_conflict():
    """来源之间对同一字段取值不一致 → 不得由模型自行择一（major → 不自动放行）。"""
    topic = _topic("某争议事件")
    topic["hot_value"] = 100
    topic["extra"] = {"hot_value": 200}
    findings = detect_source_contradictions(topic)
    assert any(f.code == "FACT_SOURCE_CONTRADICTION" for f in findings)


# ==================================================== 8 合规检查服务异常
def test_compliance_check_error_fails_closed():
    """合规检查器 ERROR → BLOCKED，绝不默认通过。"""
    d = decide([CheckResult.errored("policy_checker", "ruleset load failed")],
               score=QualityScore(), high_risk=False)
    assert d.decision == DECISION_BLOCKED
    assert not d.releases


# ==================================================== 9 内容修改后旧检查结果失效
def test_content_modification_changes_hash():
    a = ContentDraft(content_type="micro_post", title="原标题", body="正文内容")
    b = ContentDraft(content_type="micro_post", title="改过的标题", body="正文内容")
    assert compute_content_hash(a) != compute_content_hash(b)


def test_release_gate_rejects_stale_hash():
    """审核记录绑定旧哈希，内容改过后按新哈希查不到记录 → 拒绝放行。"""
    from content_quality.release_gate import ReleaseGate

    bound_sha = "a" * 64

    class _Recorder:
        def latest_matching(self, content_id, content_sha256):
            if content_sha256 == bound_sha:
                return {"version": 1, "completed": True,
                        "final_decision": "PASS", "blocking_reasons": [],
                        "checks": [], "fact_check_results": []}
            return None

    gate = ReleaseGate(_Recorder())
    result = gate.check(
        content_id="c1", content_sha256="b" * 64, task_status="READY",
    )
    assert result.ok is False
    names = [c.name for c in result.checks]
    assert "review_record_exists" in names
    assert not any(c.ok for c in result.checks if c.name == "review_record_exists")


# ==================================================== A adapter_key 历史回填
def test_adapter_key_backfill_from_config(app_config):
    """历史任务 payload 无 adapter_key → 用 config 派生映射回填。"""
    lookup = adapter_key_by_name(app_config)

    class _Task:
        pass

    t = _Task()
    t.task_id = "legacy-1"
    t.trend_id = None
    t.title = "某历史抖音热点"
    t.source = "douyin_billboard_word"
    t.source_url = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"
    t.payload = {"title": "某历史抖音热点", "source": "douyin_billboard_word",
                 "collected_at": (_now() - timedelta(hours=1)).isoformat()}

    topic = topic_from_task(t, adapter_lookup=lookup)
    assert topic["adapter_key"] == "douyin_billboard"


def test_adapter_key_payload_takes_precedence(app_config):
    """payload 里已有 adapter_key 时优先采用，不被 config 覆盖。"""
    lookup = adapter_key_by_name(app_config)

    class _Task:
        pass

    t = _Task()
    t.task_id = "new-1"
    t.trend_id = None
    t.title = "新采集热点"
    t.source = "douyin_billboard_word"
    t.source_url = "https://x/"
    t.payload = {"adapter_key": "douyin_billboard", "title": "新采集热点"}

    topic = topic_from_task(t, adapter_lookup=lookup)
    assert topic["adapter_key"] == "douyin_billboard"


# ==================================================== B 视频解说词纳入审核
def test_text_for_review_includes_shots_narration():
    """视频口播文本（shots[].narration）必须进入审核聚合文本，不得逃逸政策/事实审核。"""
    draft = ContentDraft(
        content_type="video",
        title="某视频标题",
        body="正文",
        shots=[{"index": 1, "shot": "镜头一", "narration": "本视频包含违禁宣传语"}],
        subtitles=["字幕"],
    )
    text = draft.text_for_review()
    assert "本视频包含违禁宣传语" in text
    assert "镜头一" in text


def test_text_for_review_catches_narration_policy_violation():
    """解说词里的政治话语必须能被 policy 命中（端到端验证体裁继承风险已堵上）。"""
    draft = ContentDraft(
        content_type="video",
        title="记录美好生活",
        body="正文",
        shots=[{"index": 1, "shot": "镜头", "narration": "走好新的赶考之路"}],
        subtitles=[],
    )
    rs = default_ruleset()
    assert any(h.rule.category == CAT_POLITICS for h in rs.high_risk_hits(draft.text_for_review()))


# ==================================================== C 党建话语不误伤生活化
def test_politics_006_does_not_overblock_student_exam():
    """「考生赶考路上」这类生活化表述不得命中党建规则（只认完整短语）。"""
    rs = default_ruleset()
    assert rs.high_risk_hits("高考临近 考生们赶考路上注意安全") == []


def test_politics_006_hits_full_phrase():
    rs = default_ruleset()
    assert any(h.rule.rule_id == "POLITICS-006"
               for h in rs.high_risk_hits("永葆生机活力 走好新的赶考之路"))
