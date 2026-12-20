"""阶段 3 校验扩展测试（需求 7.4 事实核验 / 7.6 去重 / 7.7 素材就绪 / 7.8 元数据）。

覆盖：
    * 具体数字断言抽取与"允许数字集合"比对 → 编造数字被检出；
    * 采访 / 独家 / 亲历类表述一律拦截；
    * 事实缺少依据（evidence 为空/UNVERIFIED）不得作为确定事实；
    * 内容指纹 + 相似度重复检测；
    * 模型调用元数据完整性（含"非 AI 生成不得计入成功"）；
    * 素材就绪度闸门。
"""
from __future__ import annotations

from types import SimpleNamespace

from ttauto.validator import (
    build_allowed_digit_set,
    check_content_duplicate,
    check_fact_verifiability,
    check_generation_metadata,
    check_media_readiness,
    content_fingerprint,
    extract_specific_claims,
    similarity_ratio,
    validate_generated_content,
)
from ttauto.writer import ARTICLE, ContentDraft


def _draft(body: str, *, title: str = "王曼昱横扫佐藤瞳夺冠", facts=None,
           content_type: str = ARTICLE) -> ContentDraft:
    return ContentDraft(content_type, title, body, facts=facts or [])


def _gen_meta(**over) -> dict:
    base = {
        "ok": True, "model": "deepseek-v4-pro", "generated_at": "2026-10-11T21:00:00+08:00",
        "prompt_version": "v1", "is_ai": True,
    }
    base.update(over)
    return base


# ------------------------------------------------------- 数字断言抽取
def test_extract_score_claim():
    claims = extract_specific_claims("王曼昱以 4-0 取胜")
    assert "4-0" in claims


def test_extract_percent_and_unit_claims():
    claims = extract_specific_claims("产量增长 12%，耗时 30 分钟")
    assert "12%" in claims
    assert "30分钟" in claims


def test_extract_claims_dedup():
    claims = extract_specific_claims("增长 12% 之后又增长 12%")
    assert claims.count("12%") == 1


def test_build_allowed_digit_set_d045_metadata_and_platform_metrics_not_in_whitelist(real_topic):
    """D-045（负责人 2026-11-22 05:34 裁定）：反转旧断言，不删除。

    原用例断言 ``hot_value`` / ``rank`` / ``trend_id`` 的数字都在 C3 白名单里。
    D-045 起三者都不再产生白名单数字：``trend_id`` 是平台条目标识（采集元数据），
    ``hot_value`` / ``rank`` 是未批准平台的指标，不是已批准来源对事实的陈述。
    C2 同口径；不恢复。
    """
    allowed = build_allowed_digit_set(real_topic)
    assert "16958527" not in allowed   # hot_value（D-045 反转：原为 in）
    assert "2" not in allowed          # rank（D-045 反转：原为 in）
    assert "7695000467810746422" not in allowed  # trend_id（D-045 反转：原为 in）


# ------------------------------------------------------- 事实可核验性
def test_flags_fabricated_score(real_topic):
    # "3" 不在已知事实的数字集合中 → 判为疑似编造
    res = check_fact_verifiability(_draft("王曼昱以 3-0 战胜对手，全场未失一局。"), real_topic)
    assert not res.ok
    assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.errors)


def test_d045_hot_value_is_unverified_specific_claim(real_topic):
    """D-045 反转旧用例 ``test_allows_known_hot_value``（不删除）。

    原断言：稿件写出榜单热度值 16958527 不触发 UNVERIFIED_SPECIFIC_CLAIM。
    新断言：热榜 ``hot_value`` 是未批准平台的指标，不进白名单，写出即判未核实。
    """
    res = check_fact_verifiability(_draft("该话题在榜单上的热度值为 16958527。"), real_topic)
    assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.issues)


def test_flags_interview_marker(real_topic):
    res = check_fact_verifiability(_draft("记者了解到，该选手近期状态不错。"), real_topic)
    assert any(i.code == "FORBIDDEN_FABRICATION" for i in res.errors)
    assert not res.ok


def test_missing_source_rejected():
    res = check_fact_verifiability(_draft("正常内容"), {"title": "T", "source_url": ""})
    assert any(i.code == "SOURCE_MISSING" for i in res.errors)


def test_unverifiable_source_rejected():
    res = check_fact_verifiability(
        _draft("正常内容"), {"title": "T", "source_url": "ftp://example.com/x"}
    )
    assert any(i.code == "SOURCE_UNVERIFIABLE" for i in res.errors)


def test_missing_topic_title_rejected(real_topic):
    res = check_fact_verifiability(_draft("正常内容"), {"source_url": real_topic["source_url"]})
    assert any(i.code == "TOPIC_TITLE_MISSING" for i in res.errors)


def test_fact_without_evidence_rejected(real_topic):
    facts = [{"claim": "某选手夺冠", "evidence": "UNVERIFIED"}]
    res = check_fact_verifiability(_draft("正常内容", facts=facts), real_topic)
    assert any(i.code == "FACT_WITHOUT_EVIDENCE" for i in res.errors)


def test_forbid_false_downgrades_to_warning(real_topic):
    res = check_fact_verifiability(
        _draft("王曼昱以 3-0 战胜对手。"), real_topic, forbid_unverified_specifics=False
    )
    assert res.errors == []
    assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.warnings)


# ----------------------------------------------------------- 重复检测
def test_content_fingerprint_stable_and_type_sensitive():
    a = content_fingerprint(ARTICLE, "正文内容")
    b = content_fingerprint(ARTICLE, "正文 内容")   # 空格归一化后相同
    c = content_fingerprint("micro_post", "正文内容")
    assert a == b
    assert a != c
    assert a.startswith("c:")


def test_similarity_ratio():
    assert similarity_ratio("同样的文本", "同样的文本") == 1.0
    assert similarity_ratio("abcdef", "xyz") < 0.5
    assert similarity_ratio("王曼昱在比赛中表现出色最终取得胜利",
                            "王曼昱在比赛中表现出色最终取得胜利了") >= 0.9


def test_check_content_duplicate_by_fingerprint(queue):
    body = "王曼昱在比赛中表现出色最终取得胜利"
    fp = content_fingerprint(ARTICLE, body)
    queue.create_task(
        task_type="hotspot", dedup_key="dup-1", title="热点",
        payload={"content_fingerprint": fp, "content": {"content_type": ARTICLE, "body": body}},
    )
    res = check_content_duplicate(queue, content_type=ARTICLE, fingerprint=fp, text=body)
    assert any(i.code == "DUPLICATE_CONTENT" for i in res.errors)


def test_check_content_duplicate_by_similarity(queue):
    body = "王曼昱在比赛中表现出色最终取得胜利"
    queue.create_task(
        task_type="hotspot", dedup_key="dup-2", title="热点B",
        payload={"content_fingerprint": "c:other", "content": {"content_type": ARTICLE, "body": body}},
    )
    near = "王曼昱在比赛中表现出色最终取得胜利了"
    res = check_content_duplicate(
        queue, content_type=ARTICLE, fingerprint=content_fingerprint(ARTICLE, near), text=near
    )
    assert any(i.code == "DUPLICATE_CONTENT" for i in res.errors)


def test_check_content_duplicate_distinct_ok(queue):
    queue.create_task(
        task_type="hotspot", dedup_key="dup-3", title="热点C",
        payload={"content_fingerprint": "c:x", "content": {"content_type": ARTICLE, "body": "完全不同的内容"}},
    )
    res = check_content_duplicate(
        queue, content_type=ARTICLE, fingerprint="c:y", text="另一段毫不相干的新文案"
    )
    assert res.ok


def test_check_content_duplicate_excludes_self(queue):
    body = "自比较不应判重复"
    fp = content_fingerprint(ARTICLE, body)
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key="dup-4", title="热点D",
        payload={"content_fingerprint": fp, "content": {"content_type": ARTICLE, "body": body}},
    )
    res = check_content_duplicate(queue, content_type=ARTICLE, fingerprint=fp, text=body,
                                  exclude_task_id=task.task_id)
    assert res.ok


def test_check_content_duplicate_queue_none():
    res = check_content_duplicate(None, content_type=ARTICLE, fingerprint="c:z", text="x")
    assert res.ok


# --------------------------------------------------------- 元数据校验
def test_generation_metadata_ok():
    res = check_generation_metadata(_gen_meta())
    assert res.ok


def test_generation_metadata_not_ai_rejected():
    res = check_generation_metadata(_gen_meta(is_ai=False))
    assert any(i.code == "GENERATION_NOT_AI" for i in res.errors)


def test_generation_metadata_failure_reported():
    res = check_generation_metadata(_gen_meta(ok=False, error_type="ModelTimeout", error="超时"))
    assert any(i.code == "GENERATION_NOT_OK" for i in res.errors)


def test_generation_metadata_missing_fields():
    res = check_generation_metadata({"ok": True, "model": "", "generated_at": "",
                                     "prompt_version": "", "is_ai": True})
    codes = {i.code for i in res.errors}
    assert "GENERATION_MODEL_MISSING" in codes
    assert "GENERATION_TIME_MISSING" in codes
    assert "GENERATION_PROMPT_VERSION_MISSING" in codes


def test_generation_metadata_empty_rejected():
    res = check_generation_metadata({})
    assert any(i.code == "GENERATION_MISSING" for i in res.errors)


# --------------------------------------------------------- 素材就绪度
def test_media_readiness_not_required():
    assert check_media_readiness(None, ARTICLE, requires_media=False).ok


def test_media_readiness_missing_info():
    res = check_media_readiness(None, ARTICLE, requires_media=True)
    assert any(i.code == "MEDIA_REQUIRED_MISSING" for i in res.errors)


def test_media_readiness_blocked():
    readiness = SimpleNamespace(
        has_candidate=False,
        blocked=[SimpleNamespace(asset_id="abcdef1234567890", rights_status="unknown")],
    )
    res = check_media_readiness(readiness, ARTICLE, requires_media=True)
    assert any(i.code == "MEDIA_NOT_READY" for i in res.errors)


def test_media_readiness_has_candidate_ok(media_service, png_bytes):
    media_service.import_asset(
        source_url="https://self.example.com/ok.png", media_type="image", trend_id="t-v",
        rights_status="owned", data=png_bytes, filename="ok.png",
    )
    readiness = media_service.readiness("t-v")
    assert check_media_readiness(readiness, ARTICLE, requires_media=True).ok


# --------------------------------------------------------- 总校验入口
def test_validate_generated_content_ok(real_topic):
    draft = _draft("她在本场比赛中发挥稳定，最终取得胜利。")
    res = validate_generated_content(draft, real_topic, _gen_meta(), requires_media=False)
    assert res.ok, [i.to_dict() for i in res.errors]


def test_validate_generated_content_catches_fabrication(real_topic):
    draft = _draft("王曼昱以 3-0 战胜对手。")
    res = validate_generated_content(draft, real_topic, _gen_meta(), requires_media=False)
    assert not res.ok
    assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.errors)


def test_validate_generated_content_requires_media(real_topic):
    draft = _draft("正常内容，无具体数字。")
    res = validate_generated_content(
        draft, real_topic, _gen_meta(), requires_media=True,
        readiness=SimpleNamespace(has_candidate=False, blocked=[]),
    )
    assert any(i.code == "MEDIA_NOT_READY" for i in res.errors)


def test_validate_generated_content_rejects_non_ai(real_topic):
    draft = _draft("模板生成的内容")
    res = validate_generated_content(draft, real_topic, _gen_meta(is_ai=False), requires_media=False)
    assert any(i.code == "GENERATION_NOT_AI" for i in res.errors)
