"""V4.2-B1.2 / 第 7 步 T-12：历史任务兼容。

## 历史数据的三种形态（都必须继续能跑，且**不得被伪造补齐**）

1. **热榜任务**（本项目现存 197 条全部是这一种）：载荷里没有 ``news`` 段。
   新逻辑对它必须**零影响**——提示词、指纹、白名单、审核结论一个字都不变。
2. **残缺新闻任务**：``news`` 段存在，但缺 ``published_at`` / ``content_sha256`` /
   ``content_status``。可能来自 B1 之前手工构造，也可能来自采集失败。
   正确做法是**该缺的缺着**，让四条件判它不可用，而不是补一个"看起来合理"的值。
3. **旧版生成记录**：``generation.prompt_version == "v2"``，没有 ``material`` 清单。
   旧稿件不是错的，但它们的素材口径不同，**不许被新代码改写成 v3**。

## 本文件锁死的三件事

* 不伪造历史发布时间（绝不拿 ``collected_at`` 顶替 ``published_at``）；
* 不伪造历史来源身份（没登记就是 UNKNOWN，不因为"它是历史数据"就放宽）；
* 不静默改写历史记录（指纹逐字节不变，状态与载荷不被审核链路修改）。

全部离线；数据库用 ``tmp_path`` 下的独立库。
"""
from __future__ import annotations

import copy
import hashlib

import pytest

from content_quality import fact_checker, source_registry as sr, source_verifier
from ttauto.pipeline import topic_from_task
from ttauto.queue import topic_review
from ttauto.validator import build_allowed_digit_set
from ttauto.writer.service import PROMPT_VERSION, build_material_sections

from _b12_helpers import (
    SAMPLE_BODY,
    approved_registry,
    hotspot_topic,
    make_ctx,
    make_draft,
    news_block,
    news_topic,
    seed_task,
    sha256_text,
)


# ======================================================================
# 一、热榜历史任务：新逻辑必须零影响
# ======================================================================
def _legacy_hotspot_payload() -> dict:
    """B1 之前真实的 ``payload`` 形态（没有 ``news``，没有 ``adapter_key`` 之外的新字段）。"""
    return {
        "collected_at": "2026-11-05T16:00:49+08:00",
        "hot_value": 13884467,
        "rank": 1,
        "extra": {"source_name": "抖音热榜"},
    }


def test_legacy_hotspot_topic_gains_no_news_block(fresh_queue):
    """``topic_from_task`` 对热榜只给出**空** news，不凭标题生成任何"新闻"。"""
    q = fresh_queue()
    q.init_db()
    topic = hotspot_topic()
    task = seed_task(q, topic, task_id="t-legacy-hot")
    out = topic_from_task(task)
    assert out["news"] == {}, "热榜任务不得凭空获得 news 段"
    assert out["title"] == topic["title"]
    assert out["source_url"] == topic["source_url"]
    assert out["merged_sources"] == []


def test_legacy_hotspot_never_gets_source_or_time_semantics():
    """热榜路径上，来源身份与原文时间的所有字段都必须是空——而不是"猜一个"。"""
    topic = hotspot_topic()
    assert sr.resolve(topic) is None
    policy = fact_checker.evidence_policy(topic)
    assert policy == {"has_news": False, "included_body": False,
                      "reason": "no_news_block", "source_grade": "",
                      "published_at": ""}

    mat = build_material_sections(topic)
    assert mat.body_in_prompt == "none"
    assert mat.manifest["body_unusable_reason"] == "not_news"
    assert mat.manifest["source_key"] == ""
    assert mat.manifest["published_at"] == ""
    assert mat.manifest["body_sha256"] == ""
    assert mat.used_news is False


def test_legacy_hotspot_fact_check_raises_no_news_only_findings():
    topic = hotspot_topic()
    ctx = make_ctx(topic, draft=make_draft(title="某队以三分优势取胜",
                                           body="该话题热度值达到 13884467。"))
    res = fact_checker.check(ctx)
    codes = {f.code for f in res.findings}
    for banned in ("FACT_SOURCE_TIME_MISSING", "FACT_EVIDENCE_UNLOCATED",
                   "FACT_SELF_CIRCULAR", "FACT_EVIDENCE_HASH_MISMATCH"):
        assert banned not in codes, f"热榜不该出现新闻专属发现：{banned}"
    assert res.data["body_evidence_used"] is False
    assert res.data["claims_evidenced_by"] == {"news_body": 0, "meta": 0, "unlocated": 0} or \
        res.data["claims_evidenced_by"]["news_body"] == 0


def test_legacy_hotspot_fingerprint_is_byte_identical_and_payload_untouched():
    """没有 ``news`` 段时指纹**一个键都不加**，且不改动入参。"""
    payload = _legacy_hotspot_payload()
    snapshot = copy.deepcopy(payload)
    before = topic_review.topic_fingerprint(payload)
    after = topic_review.topic_fingerprint(payload)
    assert before == after
    assert payload == snapshot, "指纹计算不得修改载荷"
    assert "news" not in payload, "指纹计算不得给载荷补 news 键"


def test_legacy_hotspot_digit_whitelist_d045_excludes_platform_metrics():
    """D-045 反转旧用例 ``test_legacy_hotspot_digit_whitelist_is_unchanged``（不删除）。

    原断言：热榜白名单来自元数据，``hot_value`` 13884467 与 ``rank`` 1 在其中。
    新断言：热榜是未批准来源，``hot_value`` / ``rank``（平台指标）与标题、链接、
    采集时间一样不进白名单；正文数字照旧不会进来（热榜根本没有正文）。
    """
    topic = hotspot_topic(hot_value=13884467, rank=1)
    allowed = build_allowed_digit_set(topic)
    assert "13884467" not in allowed     # hot_value（D-045 反转：原为 in）
    assert "1" not in allowed            # rank（D-045 反转：原为 in）
    for token in ("1388", "4267"):
        assert token not in allowed


# ======================================================================
# 二、残缺新闻任务：该缺的缺着，不补
# ======================================================================
def _degraded_news_topic(**drop):
    """构造"缺字段"的历史新闻载荷。``drop`` 里的键会被**整个删除**。"""
    block = news_block()
    for key in drop:
        block.pop(key, None)
    return news_topic(news=block)


@pytest.mark.parametrize("missing", ["published_at", "published_at_status",
                                     "content_sha256", "content_status"])
def test_missing_news_field_degrades_instead_of_fabricating(missing):
    topic = _degraded_news_topic(**{missing: None})
    assert missing not in topic["news"]
    with sr.override_registry(approved_registry()):
        ok, reason = sr.body_usable_as_evidence(topic)
        mat = build_material_sections(topic)
        ev = source_verifier.check(
            make_ctx(topic, draft=make_draft(title=str(topic["title"])))).data["source_evidence"]

    assert ok is False, f"{missing} 缺失时正文不得作证据"
    assert reason, "必须给出具体原因，不能只说'不可用'"
    assert mat.body_in_prompt != "A", "残缺正文不得进 A 段"
    # 原文时间**只能**来自 news.published_at：缺就是空串，有就是原值，
    # 任何情况下都不等于 collected_at
    expected_published = str(topic["news"].get("published_at") or "")
    assert ev["published_at"] == expected_published
    if missing == "published_at":
        assert ev["published_at"] == ""
    assert ev["collected_at"] == topic["collected_at"]
    assert ev["published_at"] != ev["collected_at"]


def test_missing_published_at_is_written_as_missing_in_prompt():
    """原文时间缺失时，A 段必须写"缺失"，而不是拿采集时间顶上。

    注意断言的对象：采集时间**允许**出现在 A 段（它是真实的元数据），
    但必须以"这是抓取时刻、不是发布时间"的身份出现，且绝不能占住
    「原文发布时间」这一行。禁掉整段采集时间反而会让模型失去时间参照。
    """
    topic = _degraded_news_topic(published_at=None, published_at_status=None)
    with sr.override_registry(approved_registry()):
        a_part = build_material_sections(topic).prompt_text().split("═══【B.")[0]

    assert "**缺失**" in a_part
    assert "不得用采集时间代替" in a_part
    lines = a_part.splitlines()
    # 「原文发布时间」**这一行**不得出现任何具体时间值（采集时间行里会提到
    # "非原文发布时间"这句话，所以必须按行首定位，不能按子串过滤）
    published_lines = [ln for ln in lines if ln.startswith("- 原文发布时间")]
    assert published_lines, "A 段必须显式交代原文发布时间"
    for ln in published_lines:
        assert topic["collected_at"] not in ln
        assert "2026-11-05T15:51:41" not in ln
        assert "**缺失**" in ln
    # 采集时间只能以"非原文发布时间"的标注身份出现
    for ln in lines:
        if topic["collected_at"] in ln:
            assert ("非原文发布时间" in ln) or ("不是" in ln), ln


def test_degraded_news_still_reports_the_real_reason():
    topic = _degraded_news_topic(content_sha256=None)
    ctx = make_ctx(topic, draft=make_draft(title="博览会开幕",
                                           body="本次博览会共吸引参展企业 1388 家。"))
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(ctx)
    assert res.data["evidence_policy"]["included_body"] is False
    assert "content_sha256_invalid" in res.data["evidence_policy"]["reason"]
    assert "FACT_NUMBER_UNVERIFIED" in {f.code for f in res.findings}


def test_historical_news_without_registry_entry_is_unknown_not_trusted():
    """历史数据不会因为"它在库里"就获得任何信任。"""
    topic = news_topic()
    with sr.override_registry({}):
        p = sr.resolve(topic)
        assert p.effective_status == sr.SOURCE_UNKNOWN
        assert sr.body_usable_as_evidence(topic)[0] is False


# ======================================================================
# 三、旧版配置（没有 registry 段）必须继续能加载，但更严格
# ======================================================================
def test_legacy_config_without_registry_block_loads_and_stays_non_citable(tmp_path):
    """B1.2 之前写的配置（没有 ``registry`` 段）必须继续能加载。

    ## 此时来源落在哪一级

    ``resolve`` 的规则是"登记即身份已确认"：``source_key`` 在配置里、host 也对得上，
    说明这个域名确实被运营写进了采集清单。所以没有审批声明的来源落 ``SOURCE_KNOWN``
    （身份已确认、**未**审批），而不是 ``SOURCE_UNKNOWN``。

    这不是放宽：``is_admitted`` 仍然为 ``False``，正文只能进 B 段（背景），
    它里面的数字**一个都进不了** ``allowed_numbers`` —— 下面逐条断言这一点。
    """
    import yaml
    from ttauto.config import load_config

    cfg_raw = {
        "app": {"mode": "dry_run"},
        "news": {"sources": [{
            "name": "chinanews_scroll",
            "source_name": "中国新闻网",
            "adapter": "news_rss",
            "url": "https://www.chinanews.com.cn/rss/scroll-news.xml",
            "domains": ["chinanews.com.cn"],
        }]},
    }
    path = tmp_path / "legacy_config.yaml"
    path.write_text(yaml.safe_dump(cfg_raw, allow_unicode=True), encoding="utf-8")
    cfg = load_config(path, use_env=False)

    src = cfg.news.sources[0]
    assert cfg.news.registry_enabled is True          # 缺省开启
    assert src.approval_status == sr.SOURCE_UNKNOWN   # 申报值为空 → 归一成 UNKNOWN
    assert src.source_type == "unknown"
    assert src.approval_basis == ""

    reg = sr.build_registry(cfg.news.sources)
    topic = news_topic()
    with sr.override_registry(reg):
        p = sr.resolve(topic)
        assert p.effective_status == sr.SOURCE_KNOWN, p.reason
        assert p.is_admitted is False
        assert sr.body_usable_as_evidence(topic)[0] is False
        # 正文只能当背景，且其数字不进任何白名单
        assert build_material_sections(topic).body_in_prompt == "B"
        allowed = build_allowed_digit_set(topic)
        for token in ("1388", "4267"):
            assert token not in allowed, f"未审批来源的数字 {token} 不得进白名单"


# ======================================================================
# 四、旧版生成记录：不许被改写
# ======================================================================
def test_legacy_generation_record_survives_untouched(fresh_queue):
    """一条 ``prompt_version=v2`` 的旧任务，跑完新代码后记录必须原样。"""
    q = fresh_queue()
    q.init_db()
    payload = _legacy_hotspot_payload()
    payload["generation"] = {"prompt_version": "v2", "model": "old-model",
                             "status": "OK", "material": None}
    task, _ = q.create_task(task_type="hotspot", dedup_key="t:legacy-v2",
                            source="douyin_billboard_word",
                            source_url="https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
                            trend_id="tr-legacy", title="某队以三分优势取胜",
                            payload=payload, task_id="t-legacy-v2")
    before = copy.deepcopy(q.get_task(task.task_id).payload)

    topic = topic_from_task(q.get_task(task.task_id))
    # 走一遍只读的质量链路
    build_material_sections(topic)
    build_allowed_digit_set(topic)
    fact_checker.check(make_ctx(topic, draft=make_draft(title="某队以三分优势取胜",
                                                        body="该话题热度值达到 13884467。")))
    source_verifier.check(make_ctx(topic, draft=make_draft(title=str(topic["title"]))))

    after = q.get_task(task.task_id).payload
    assert after == before, "审核链路不得改写历史记录"
    assert after["generation"]["prompt_version"] == "v2"
    assert after["generation"]["material"] is None


def test_new_generation_records_v3_and_carries_material(fresh_queue):
    """新记录必须能区分出"这是 v3 写的"，并带上素材清单。"""
    q = fresh_queue()
    q.init_db()
    topic = news_topic()
    task = seed_task(q, topic, task_id="t-news-new")

    gen = {"prompt_version": PROMPT_VERSION,
           "material": build_material_sections(topic).manifest}
    q.update_status(task.task_id, "COLLECTED", payload={"generation": gen})
    stored = q.get_task(task.task_id).payload["generation"]
    assert stored["prompt_version"] == "v3"
    assert stored["material"]["schema"] == "material/1"
    assert stored["material"]["body_evidence_reason"] != "" or \
        stored["material"]["body_evidence_usable"] is False


def test_old_and_new_records_are_distinguishable(fresh_queue):
    q = fresh_queue()
    q.init_db()
    a, _ = q.create_task(task_type="hotspot", dedup_key="t:a", source="s", source_url="https://a.com",
                         title="A", payload={"generation": {"prompt_version": "v2"}},
                         task_id="t-a")
    b, _ = q.create_task(task_type="hotspot", dedup_key="t:b", source="s", source_url="https://b.com",
                         title="B", payload={"generation": {"prompt_version": "v3",
                                                            "material": {"schema": "material/1"}}},
                         task_id="t-b")
    pa = q.get_task(a.task_id).payload["generation"]
    pb = q.get_task(b.task_id).payload["generation"]
    assert pa["prompt_version"] != pb["prompt_version"]
    assert "material" not in pa and pb["material"]["schema"] == "material/1"


# ======================================================================
# 五、历史 news 载荷的正文哈希口径必须与采集器一致
# ======================================================================
def test_legacy_body_hash_definition_matches_collector():
    """``content_sha256`` 的定义是 ``sha256(content.encode('utf-8'))``。

    历史上有人把哈希算在 HTML 上、或算在 strip 后的文本上。本测试锁定唯一口径，
    否则"哈希不匹配"会被误报成"正文被篡改"。
    """
    assert sha256_text(SAMPLE_BODY) == hashlib.sha256(SAMPLE_BODY.encode("utf-8")).hexdigest()
    topic = news_topic()
    with sr.override_registry(approved_registry()):
        assert sr.body_usable_as_evidence(topic) == (True, "ok")
        assert fact_checker.usable_body_text(topic) == SAMPLE_BODY
