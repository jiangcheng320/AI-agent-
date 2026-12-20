"""V4.2 Phase 1-S.3：多来源正文进入事实核验（失败关闭）。

本文件只锁定已公布的 S.3 验收：
- ``build_evidence_text()`` 仅在该来源 ``body_usable_as_evidence`` 通过时
  纳入 merged 正文；
- 案例 E（正文数字矛盾，如「2 人受伤」对「9 人受伤」）必须被检出并失败关闭；
- ``FACT_EVIDENCE_UNLOCATED`` 在白名单扩大后仍然有效；
- 不得出现「通过率上升但核验深度下降」。

占位正文是为测规则构造的，不对应任何真实事件。
"""
from __future__ import annotations

from content_quality import fact_checker, source_registry as sr
from content_quality.fact_checker import CHECKER
from content_quality.models import CHECK_FAIL, ClaimResult, FACT_VERIFIED

from tests._b12_helpers import (
    APPROVED_BASIS,
    approved_registry,
    make_ctx,
    make_draft,
    news_block,
    news_topic,
    sha256_text,
)

# 时钟稳定夹具。build_evidence_text() 会把 topic.collected_at 拼进证据，
# allowed_numbers() 用 r"\d+" 抽取证据中的全部数字串（含时间戳分量）。
# 共享夹具 _b12_helpers._ago() 在模块导入时按 datetime.now() 生成相对时间戳；
# 当导入瞬间的秒/分/时/日为 18 时，「18」会进入白名单，使下面 4 条
# assert "18" not in allowed 闪变失败，即使未获批正文并未进入证据。
# 这里把 published_at / collected_at 固定为不含数字 18 的时刻：
# 参照 now=2026-11-13T13:42:45+08:00（分量无 18），
# collected = now - 0.05 天 = 2026-11-13T12:30:45+08:00，
# published = now - 1 天 = 2026-11-12T13:42:45+08:00。
# 不用远早于 7 天窗口的日期，以免误伤可能的时效检查。
# 本文件只改夹具构造，四条断言的原意与字面均保留。
_FIXED_PUBLISHED_AT = "2026-11-12T13:42:45+08:00"
_FIXED_COLLECTED_AT = "2026-11-13T12:30:45+08:00"


def _news_block(**kwargs):
    kwargs.setdefault("published_at", _FIXED_PUBLISHED_AT)
    kwargs.setdefault("collected_at", _FIXED_COLLECTED_AT)
    return news_block(**kwargs)


def _news_topic(**kwargs):
    kwargs.setdefault("collected_at", _FIXED_COLLECTED_AT)
    if "news" not in kwargs:
        kwargs["news"] = _news_block()
    return news_topic(**kwargs)


def _people_entry(*, content: str, source_key: str = "people_politics",
                  **overrides):
    news = _news_block(
        source_key=source_key,
        source_name="人民网·时政",
        source_host="people.com.cn",
        original_url="https://www.people.com.cn/n1/2026/1105/c1.html",
        final_url="https://www.people.com.cn/n1/2026/1105/c1.html",
        content=content,
        **overrides,
    )
    return {
        "source_key": news["source_key"],
        "source_name": news["source_name"],
        "source_host": news["source_host"],
        "url": news["original_url"],
        "original_url": news["original_url"],
        "final_url": news["final_url"],
        "title": news["title"],
        "content": news["content"],
        "content_status": news["content_status"],
        "content_sha256": news["content_sha256"],
        "published_at": news["published_at"],
        "published_at_status": news["published_at_status"],
        "is_reprint": False,
        "independent_source": True,
    }


def _s3_registry(**extra):
    return approved_registry(
        people_politics={
            "source_key": "people_politics",
            "source_name": "人民网·时政",
            "allowed_hosts": ["people.com.cn"],
            "source_type": "state_media",
            "approval_status": "SOURCE_APPROVED",
            "approval_basis": APPROVED_BASIS,
            "checked_at": "2026-11-05",
            "approved_by": "test",
            "notes": "",
        },
        **extra,
    )


def _codes(res):
    return {f.code for f in (res.findings or [])}


def test_s3_usable_merged_body_enters_evidence_and_allowed_numbers():
    """获批且正文可用的第二来源，其独有数字必须进入白名单。"""
    primary = "现场确认 2 人受伤，救援正在进行。"
    other = "另据通报，疏散群众 18 人，现场秩序稳定。"
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[_people_entry(content=other)],
    )
    with sr.override_registry(_s3_registry()):
        evidence = fact_checker.build_evidence_text(topic)
        allowed = fact_checker.allowed_numbers(evidence)
        primary_body = fact_checker.usable_body_text(topic)
    assert "2 人受伤" in evidence
    assert "疏散群众 18 人" in evidence
    assert "2" in allowed
    assert "18" in allowed
    assert primary_body == primary


def test_s3_unapproved_merged_body_excluded_from_allowed_numbers():
    """未获批第二来源的正文不得进入证据，也不得扩大 allowed_numbers。"""
    primary = "现场确认 2 人受伤，救援正在进行。"
    other = "另据通报，疏散群众 18 人，现场秩序稳定。"
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[_people_entry(content=other)],
    )
    with sr.override_registry(approved_registry()):  # 不含 people_politics
        evidence = fact_checker.build_evidence_text(topic)
        allowed = fact_checker.allowed_numbers(evidence)
        ok, reason = sr.merged_body_usable_as_evidence(topic["merged_sources"][0])
    assert "18" not in allowed
    assert "疏散群众 18 人" not in evidence
    assert "2" in allowed
    assert ok is False
    assert "source_not_approved" in reason


def test_s3_unusable_merged_body_missing_published_at_excluded():
    """缺发布时间的第二来源正文不得作证据。"""
    primary = "现场确认 2 人受伤，救援正在进行。"
    other = "另据通报，疏散群众 18 人，现场秩序稳定。"
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[_people_entry(
            content=other, published_at="", published_at_status="MISSING")],
    )
    with sr.override_registry(_s3_registry()):
        evidence = fact_checker.build_evidence_text(topic)
        allowed = fact_checker.allowed_numbers(evidence)
    assert "18" not in allowed
    assert "疏散群众 18 人" not in evidence
    assert "2" in allowed


def test_s3_hash_mismatch_merged_body_excluded_and_fail_closed():
    """第二来源声明哈希与正文不符：不得进白名单，且失败关闭。"""
    primary = "现场确认 2 人受伤，救援正在进行。"
    other = "另据通报，疏散群众 18 人，现场秩序稳定。"
    entry = _people_entry(content=other)
    entry["content_sha256"] = sha256_text("完全不同的另一段正文")
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[entry],
    )
    draft = make_draft(title="救援通报", body="现场确认 2 人受伤。")
    with sr.override_registry(_s3_registry()):
        evidence = fact_checker.build_evidence_text(topic)
        allowed = fact_checker.allowed_numbers(evidence)
        res = fact_checker.check(make_ctx(topic, draft=draft))
    assert "18" not in allowed
    assert "FACT_EVIDENCE_HASH_MISMATCH" in _codes(res)
    assert res.status == CHECK_FAIL


def test_s3_case_e_body_number_conflict_fail_closed():
    """案例 E：A 源「2 人受伤」、B 源「9 人受伤」必须检出并失败关闭。"""
    primary = "据现场初步统计，事故造成 2 人受伤，救援正在进行。"
    other = "据现场初步统计，事故造成 9 人受伤，救援正在进行。"
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[_people_entry(content=other)],
    )
    findings = None
    with sr.override_registry(_s3_registry()):
        findings = fact_checker.detect_source_contradictions(topic)
        draft = make_draft(title="事故通报", body="据现场初步统计，事故造成 2 人受伤。")
        res = fact_checker.check(make_ctx(topic, draft=draft))
    assert any(f.code == "FACT_SOURCE_CONTRADICTION" for f in findings)
    assert "FACT_SOURCE_CONTRADICTION" in _codes(res)
    assert res.status == CHECK_FAIL
    # 白名单扩大不得把矛盾数字一并放行
    evidence = None
    with sr.override_registry(_s3_registry()):
        evidence = fact_checker.build_evidence_text(topic)
        allowed = fact_checker.allowed_numbers(evidence)
    # 两段正文都会进证据（都可用），但核验必须因矛盾失败，而不是择一采信
    assert "2 人受伤" in evidence and "9 人受伤" in evidence
    assert "2" in allowed and "9" in allowed
    assert res.status != "PASS"


def test_s3_consistent_numbers_across_sources_are_not_conflict():
    """两源对同一单位+上下文给出相同数字，不得误报矛盾。"""
    body = "据现场初步统计，事故造成 2 人受伤，救援正在进行。"
    topic = _news_topic(
        news=_news_block(content=body),
        merged_sources=[_people_entry(content=body + " 当地已启动应急响应。")],
    )
    with sr.override_registry(_s3_registry()):
        findings = fact_checker.detect_source_contradictions(topic)
    assert not any(f.code == "FACT_SOURCE_CONTRADICTION" for f in findings)


def test_s3_legacy_seven_field_merged_entry_does_not_widen_whitelist():
    """S.3 之前的 7 字段条目没有正文，不得凭空扩大白名单。"""
    primary = "现场确认 2 人受伤，救援正在进行。"
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[{
            "source_key": "people_politics",
            "source_name": "人民网·时政",
            "source_host": "people.com.cn",
            "url": "https://www.people.com.cn/n1/2026/1105/c1.html",
            "content_sha256": sha256_text("另据通报，疏散群众 18 人。"),
            "is_reprint": False,
            "independent_source": True,
        }],
    )
    with sr.override_registry(_s3_registry()):
        evidence = fact_checker.build_evidence_text(topic)
        allowed = fact_checker.allowed_numbers(evidence)
    assert "18" not in allowed
    assert "2" in allowed


def test_s3_fact_evidence_unlocated_still_holds_with_merged_bodies(monkeypatch):
    """白名单纳入第二来源后，VERIFIED 却指不出正文原句仍必须降级并阻断。"""
    primary = "现场确认 2 人受伤，救援正在进行。"
    other = "另据通报，疏散群众 18 人，现场秩序稳定。"
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[_people_entry(content=other)],
    )

    def fake_verify_claim(text, **kwargs):
        return ClaimResult(claim_id="", claim_text=text,
                           verification_status=FACT_VERIFIED,
                           evidence_source="news_body",
                           evidence_excerpt="",
                           evidence_excerpt_sha256="",
                           evidence_url=kwargs.get("evidence_url", "")), []

    monkeypatch.setattr(fact_checker, "verify_claim", fake_verify_claim)
    ctx = make_ctx(topic, draft=make_draft(
        title="救援通报", body="现场确认 2 人受伤，另有 18 人被疏散。"))
    with sr.override_registry(_s3_registry()):
        res = fact_checker.check(ctx)
    assert "FACT_EVIDENCE_UNLOCATED" in _codes(res)
    assert res.status == CHECK_FAIL
    for c in res.data["claims"]:
        assert c["verification_status"] != FACT_VERIFIED


def test_s3_meta_text_does_not_absorb_merged_bodies():
    """构造元数据证据时不得把 merged 正文算成 meta，否则会绕过定位闸。"""
    primary = "现场确认 2 人受伤，救援正在进行。"
    other = "另据通报，疏散群众 18 人，现场秩序稳定。"
    topic = _news_topic(
        news=_news_block(content=primary),
        merged_sources=[_people_entry(content=other)],
    )
    with sr.override_registry(_s3_registry()):
        meta = fact_checker.build_meta_evidence_text(topic)
        evidence = fact_checker.build_evidence_text(topic)
        locate_body = fact_checker.evidence_body_text(topic)
    assert "18 人" not in meta
    assert "2 人受伤" not in meta
    assert "18 人" in evidence and "18 人" in locate_body
    assert "2 人受伤" in evidence and "2 人受伤" in locate_body
