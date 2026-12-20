"""V4.2-B1.2 / 第 5 步：C2（事实核验）+ C3（生成后校验）+ C4（来源核验）同批接入。

## 为什么这三处必须在**同一个文件**里测

B1.1 审计的 F-08 缺陷是"「已知事实」被四处各自定义"。它的危害不是四个函数各自
写错了，而是**四处之间可以悄悄不一致**：只改一处 → 模型照抄 A 段的数字 →
事实核验判"不在证据里" → 生成必然失败，而模型什么都没做错。

因此本文件锁的不是"某个函数返回什么"，而是**四个函数必须同时给出同一个答案**：

===============================  ================================================
位置                              判定"正文能不能当证据"的方式
===============================  ================================================
C1 ``writer.build_material_sections``   ``manifest.body_evidence_usable`` / A 段是否含正文
C2 ``fact_checker.usable_body_text``    直接调用 ``body_usable_as_evidence``
C2' ``fact_checker.build_evidence_text`` 同一个字符串 → ``allowed_numbers``
C3 ``validator.build_allowed_digit_set`` 同一个函数
===============================  ================================================

``test_c1_c2_c3_agree_on_every_combination`` 就是对这张表逐行取值的矩阵断言。

全部离线；``SAMPLE_BODY`` 是占位文字，数字仅为测试构造。
"""
from __future__ import annotations

import pytest

from content_quality import fact_checker, source_registry as sr, source_verifier
from content_quality.models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_PASS,
    FACT_PARTIALLY_VERIFIED,
    FACT_UNVERIFIED,
    FACT_VERIFIED,
    ClaimResult,
)
from ttauto.validator import build_allowed_digit_set
from ttauto.writer.service import build_material_sections

from _b12_helpers import (
    NEWS_COLLECTED_AT,
    PUBLISHED_AT,
    SAMPLE_BODY,
    approved_registry,
    hotspot_topic,
    known_registry,
    make_ctx,
    make_draft,
    news_block,
    news_topic,
    sha256_text,
)

#: 正文里的三个「数字 + 单位」。用带单位的探针而不是裸数字，理由见
#: ``test_v420b12_writing.py``：裸 ``1388`` 是规则文字里示例 ``13884467`` 的子串。
BODY_UNITS = ("1388 家", "4267 万元", "15 万人次")
BODY_BARE = ("1388", "4267", "15")


def _codes(res) -> set:
    return {f.code for f in res.findings}


# ======================================================================
# 一、C1 / C2 / C3 必须一致（F-08 的锁）
# ======================================================================
def _scenarios():
    """构造覆盖四条件全部组合的场景矩阵。

    每个场景是 ``(名字, topic, 是否期望正文可作证据)``。
    """
    base = news_topic()
    known = news_topic()
    unknown = news_topic()
    rejected = news_topic()
    no_time = news_topic(news=news_block(published_at="", published_at_status="MISSING",
                                         published_at_source="none"))
    bad_status = news_topic(news=news_block(content_status="TOO_SHORT"))
    bad_sha = news_topic(news=news_block(content= SAMPLE_BODY, content_sha256=""))
    empty_body = news_topic(news=news_block(content="", content_sha256=""))
    wrong_host = news_topic(news=news_block(original_url="https://evil.example.org/a",
                                            final_url="https://evil.example.org/a"))
    return [
        ("approved_body_ok", base, approved_registry(), True),
        ("approved_no_published_at", no_time, approved_registry(), False),
        ("approved_content_status_bad", bad_status, approved_registry(), False),
        ("approved_sha_invalid", bad_sha, approved_registry(), False),
        ("approved_body_empty", empty_body, approved_registry(), False),
        ("approved_host_mismatch", wrong_host, approved_registry(), False),
        ("known", known, known_registry(), False),
        ("unknown", unknown, {}, False),
        ("rejected", rejected, {
            "chinanews_scroll": {**approved_registry()["chinanews_scroll"],
                                 "approval_status": "SOURCE_REJECTED"}}, False),
    ]


def test_c1_c2_c3_agree_on_every_combination():
    """同一场景下，C1 的 A 段、C2 的正文白名单、C3 的数字白名单必须同进同退。"""
    for name, topic, registry, expected in _scenarios():
        with sr.override_registry(registry):
            usable_ok, usable_reason = sr.body_usable_as_evidence(topic)
            mat = build_material_sections(topic)
            c2_body = fact_checker.usable_body_text(topic)
            c2_allowed = fact_checker.allowed_numbers(fact_checker.build_evidence_text(topic))
            c3_allowed = build_allowed_digit_set(topic)

            assert usable_ok is expected, f"[{name}] 判定本身不符：{usable_reason}"
            # C1：能不能进 A 段
            assert (mat.body_in_prompt == "A") is expected, \
                f"[{name}] C1 把正文放在了 {mat.body_in_prompt}"
            assert mat.manifest["body_evidence_usable"] is expected, \
                f"[{name}] 素材清单与实际判定不一致"
            # C2：正文是否进入证据文本
            assert bool(c2_body) is expected, f"[{name}] C2 正文白名单不一致"
            # C2/C3：正文数字是否进了白名单
            assert (BODY_BARE[0] in c2_allowed) is expected, \
                f"[{name}] C2 数字白名单不一致"
            assert (BODY_BARE[0] in c3_allowed) is expected, \
                f"[{name}] C3 数字白名单不一致"
            if expected:
                assert mat.manifest["body_evidence_reason"] == "ok"
            else:
                assert mat.manifest["body_evidence_reason"] != "ok"


def test_body_tokens_absent_from_all_whitelists_when_unusable():
    """不可作证据时，正文里的三处「数字 + 单位」一个都不能进任何白名单。"""
    for name, topic, registry, expected in _scenarios():
        if expected:
            continue
        with sr.override_registry(registry):
            ev = fact_checker.build_evidence_text(topic)
            c3 = build_allowed_digit_set(topic)
            for unit in BODY_UNITS:
                assert unit not in ev, f"[{name}] 证据文本里出现了正文原文：{unit}"
                for bare in ("1388", "4267"):
                    if bare in unit:
                        assert bare not in c3, f"[{name}] C3 白名单里出现了 {bare}"


def test_hotspot_never_enters_the_news_evidence_path():
    """热榜没有 news 段：C2/C3 的正文通道完全不参与，且不产生时间类发现。"""
    topic = hotspot_topic()
    with sr.override_registry({}):
        assert sr.resolve(topic) is None
        assert sr.body_usable_as_evidence(topic)[0] is False
        assert fact_checker.usable_body_text(topic) == ""
        policy = fact_checker.evidence_policy(topic)
        assert policy["has_news"] is False and policy["reason"] == "no_news_block"
        mat = build_material_sections(topic)
        assert mat.body_in_prompt == "none"
        assert mat.manifest["body_unusable_reason"] == "not_news"

        ctx = make_ctx(topic, draft=make_draft(title="某队以三分优势取胜",
                                               body="这场比赛的胜负已经确定。"))
        res = fact_checker.check(ctx)
        assert "FACT_SOURCE_TIME_MISSING" not in _codes(res)


# ======================================================================
# 二、C2：正文进入证据之后的判定结果
# ======================================================================
def test_body_number_verified_and_located_with_unit_excerpt_d046():
    """正文里的数字被照抄 → VERIFIED，且必须指出依据在哪一句。

    D-046（反转，原名 ``test_body_number_verified_and_located``）：旧断言
    ``evidence_excerpt == "1388"`` 刻画的是缺口 8——「家」不在量词表里，只能走
    「≥3 位裸数」路径。D-046 起「家」进入两层共用量词表，走量词路径，摘录带量词
    「1388 家」（仍须在已批准正文中原样定位，并未放宽）。
    """
    topic = news_topic()
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次博览会共吸引参展企业 1388 家。"))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)

    assert res.status == CHECK_PASS, f"意外发现：{_codes(res)}"
    claims = res.data["claims"]
    numbered = [c for c in claims if c["claim_text"].startswith("本次博览会")]
    assert numbered, claims
    c = numbered[0]
    assert c["verification_status"] == FACT_VERIFIED
    assert c["evidence_source"] == "news_body"
    # D-046：量词路径的摘录带量词（旧值 "1388" 依赖缺口 8 的裸数路径）
    assert c["evidence_excerpt"] == "1388 家"
    assert len(c["evidence_excerpt_sha256"]) == 64
    assert c["evidence_url"] == topic["news"]["original_url"]
    assert c["evidence_published_at"] == topic["news"]["published_at"]
    assert res.data["body_evidence_used"] is True
    assert res.data["claims_evidenced_by"]["news_body"] >= 1
    assert res.data["evidence_policy"]["included_body"] is True


def test_number_from_nowhere_still_fails_under_approved_source():
    """**红线**：来源获批不等于内容为真。数字在正文里找不到 → 依然 blocking。"""
    topic = news_topic()
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次博览会共吸引参展企业 9999 家。"))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)
    assert res.status == CHECK_FAIL
    assert "FACT_NUMBER_UNVERIFIED" in _codes(res)


def test_same_number_fails_when_source_only_known():
    """同一个数字，来源降为 KNOWN → 正文不进白名单 → 立刻判编造。"""
    topic = news_topic()
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次博览会共吸引参展企业 1388 家。"))
    with sr.override_registry(known_registry()):
        res = fact_checker.check(ctx)
    assert res.status == CHECK_FAIL
    assert "FACT_NUMBER_UNVERIFIED" in _codes(res)
    assert res.data["body_evidence_used"] is False


def test_missing_published_at_blocks_body_evidence_and_is_reported():
    """正文完整、来源已批准，但原文时间缺失 → 正文不得作证据，且必须显式报告。"""
    topic = news_topic(news=news_block(published_at="", published_at_status="MISSING",
                                       published_at_source="none"))
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次博览会共吸引参展企业 1388 家。"))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)
    codes = _codes(res)
    assert res.status in (CHECK_FAIL, CHECK_NEEDS_REVIEW)
    assert "FACT_SOURCE_TIME_MISSING" in codes
    assert "FACT_NUMBER_UNVERIFIED" in codes
    # 每条 claim 的 source_published_at 必须是空串，**绝不能是采集时间**
    for c in res.data["claims"]:
        assert c["source_published_at"] == ""
        assert topic["collected_at"] not in str(c)


def test_uncertainty_in_evidence_sentence_is_preserved():
    """正文原句在说"据传" → 稿件不得写成确定事实。"""
    body = "参展企业数量据传为 1388 家。"
    topic = news_topic(news=news_block(content=body, content_sha256=sha256_text(body)))
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次共有参展企业 1388 家。"))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)
    assert "FACT_EVIDENCE_UNCERTAIN" in _codes(res)
    numbered = [c for c in res.data["claims"] if "1388" in c["claim_text"]]
    assert numbered and numbered[0]["verification_status"] == FACT_PARTIALLY_VERIFIED


def test_self_circular_body_is_blocking():
    """正文哈希等于模型自己的输出 → 自证，blocking。"""
    body = "本次博览会共吸引参展企业 1388 家。"
    topic = news_topic(news=news_block(content=body, content_sha256=sha256_text(body)))
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕", body=body))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)
    assert res.status == CHECK_FAIL
    assert "FACT_SELF_CIRCULAR" in _codes(res)


def test_body_hash_mismatch_is_recorded():
    """声明哈希与实算不符 → 留痕（major），不静默放过。"""
    topic = news_topic(news=news_block(content=SAMPLE_BODY,
                                       content_sha256=sha256_text("完全不同的另一段正文")))
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕", body="这只是一句无关的话。"))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)
    assert "FACT_EVIDENCE_HASH_MISMATCH" in _codes(res)
    assert res.status in (CHECK_FAIL, CHECK_NEEDS_REVIEW)


# ======================================================================
# 三、放宽的对价：VERIFIED 且依据来自正文 → 必须能指出是哪一句
# ======================================================================
def test_verified_by_body_without_excerpt_is_refused(monkeypatch):
    """人为构造"声称依据来自正文、却指不出哪一句" → 必须降级 + blocking。

    这条不是构造一个现实场景，而是**直接验证那道闸存在**：
    用 monkeypatch 让 ``verify_claim`` 返回一个"看起来已核验、依据来自正文、
    但没有摘录"的结果。如果闸没了，这条断言就会失败。
    """
    topic = news_topic()
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次博览会共吸引参展企业 1388 家。"))

    def fake_verify_claim(text, **kwargs):
        return ClaimResult(claim_id="", claim_text=text,
                           verification_status=FACT_VERIFIED,
                           evidence_source="news_body",
                           evidence_excerpt="",
                           evidence_excerpt_sha256="",
                           evidence_url=kwargs.get("evidence_url", "")), []

    monkeypatch.setattr(fact_checker, "verify_claim", fake_verify_claim)
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)

    assert "FACT_EVIDENCE_UNLOCATED" in _codes(res)
    assert res.status == CHECK_FAIL
    for c in res.data["claims"]:
        assert c["verification_status"] != FACT_VERIFIED


def test_meta_evidence_needs_no_excerpt():
    """依据来自元数据（非正文）时不要求摘录——正文才是"待核验材料"。"""
    topic = hotspot_topic(hot_value=13884467, rank=1)
    ctx = make_ctx(topic, draft=make_draft(title="某队以三分优势取胜",
                                           body="该话题热度值达到 13884467。"))
    with sr.override_registry({}):
        res = fact_checker.check(ctx)
    assert "FACT_EVIDENCE_UNLOCATED" not in _codes(res)
    for c in res.data["claims"]:
        assert c["evidence_source"] in ("meta", "")


# ======================================================================
# 四、C4：来源核验必须把身份、时间、完整性带进报告
# ======================================================================
def _source_evidence(topic):
    ctx = make_ctx(topic, draft=make_draft(title=str(topic.get("title") or "")))
    return source_verifier.check(ctx).data["source_evidence"]


def test_source_evidence_carries_identity_and_time():
    topic = news_topic()
    with sr.override_registry(approved_registry()):
        ev = _source_evidence(topic)
    assert ev["source_key"] == "chinanews_scroll"
    assert ev["source_name"] == "中国新闻网"
    assert ev["published_at"] == PUBLISHED_AT
    assert ev["published_at_status"] == "OK"
    assert ev["published_at_source"] == "rss_pubdate"
    assert ev["content_status"] == "OK"
    assert ev["content_sha256"] == sha256_text(SAMPLE_BODY)
    assert ev["content_length"] == len(SAMPLE_BODY)
    assert ev["source_grade"] == "SOURCE_APPROVED"
    assert ev["source_grade_reason"].startswith("approved")
    # 时间语义必须写在报告里，避免复核者把两个时间混为一谈
    assert "不得互相替代" in ev["time_semantics"]
    # collected_at 仍然保留，但**不等于** published_at
    assert ev["collected_at"] == NEWS_COLLECTED_AT
    assert ev["collected_at"] != ev["published_at"]


def test_source_grade_reflects_registry_not_optimism():
    topic = news_topic()
    with sr.override_registry({}):
        ev = _source_evidence(topic)
    assert ev["source_grade"] == "SOURCE_UNKNOWN"
    assert ev["source_grade_reason"].startswith("not_registered")


def test_page_published_at_only_from_page():
    """``page_published_at`` 只在时间确实取自页面时才填（RSS pubDate 不算）。"""
    rss = news_topic()
    page = news_topic(news=news_block(published_at_source="page_meta"))
    with sr.override_registry(approved_registry()):
        assert _source_evidence(rss)["page_published_at"] == ""
        assert _source_evidence(page)["page_published_at"] == page["news"]["published_at"]


def test_hotspot_source_evidence_has_no_news_fields():
    ev = _source_evidence(hotspot_topic())
    assert ev["source_key"] == ""
    assert ev["published_at"] == ""
    assert ev["source_grade"] == ""
    assert ev["content_status"] == ""
    # 热榜仍然要能核验它的链接与采集时间
    assert ev["original_url"].startswith("https://")
    assert ev["collected_at"]


def test_source_verifier_never_substitutes_collected_at():
    topic = news_topic(news=news_block(published_at="", published_at_status="ERROR",
                                       published_at_source="none"))
    with sr.override_registry(approved_registry()):
        ev = _source_evidence(topic)
    assert ev["published_at"] == ""
    assert ev["published_at_status"] == "ERROR"
    assert ev["page_published_at"] == ""
    assert ev["collected_at"] == topic["collected_at"]
