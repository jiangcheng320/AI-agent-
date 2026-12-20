"""V4.2 Phase 1-R —— 时效分离与失败关闭定向测试（25 项）。

## 这个文件锁住的三件事

1. **发布时间与采集时间分离**（A 组）。三个时间字段语义不同，谁也不能顶替谁：
   ``published_at``（原文发布）/ ``collected_at``（任务采集）/ ``fetched_at``（正文抓取）。
   旧实现的缺陷是 ``basis_ts = published if published is not None else collected``
   —— 发布时间缺失时回退采集时间，于是「刚采集到的 2022 年旧闻」被判成新鲜。
2. **证据冲突与不确定状态自动阻断**（B 组）。不再有"停在 NEEDS_REVIEW 等一个
   不存在的人"这条路径。
3. **写作入口真的接上了闸门**（C 组）。只改 ``fact_checker`` 返回值、却让
   ``ContentGenerator.generate`` 照旧开工，等于没修 —— 这里直接断言"模型零调用"。

## 时钟被固定住，结论不随真实日期漂移

所有时效判定都以 :data:`NOW` 为"现在"。生产路径不注入时走系统时间，行为不变。

## 隔离

本文件只调用纯函数（``topic_gate.check`` / ``fact_checker.check`` /
``evidence_gate``），不建库、不写库、不联网、不调模型 API。仓储层隔离由
``tests/conftest.py`` 的会话级夹具负责。

## 每个负例的断言顺序

**先断言"被阻断"，再断言"阻断原因"**。只检查错误字符串出现过，无法区分
"确实拦住了"与"拦错了地方但恰好也打印了那句话"。
"""
from __future__ import annotations

import inspect
import json
from datetime import datetime

import pytest

from content_quality import fact_checker
from content_quality import source_registry as sr
from content_quality import topic_gate
from content_quality.models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_NOT_APPLICABLE,
    CHECK_PASS,
    DECISION_FAIL_CLOSED,
    DECISION_PASS,
    DECISION_REJECT,
    CheckResult,
    decide,
)
from ttauto.writer.model_client import MockModelClient
from ttauto.writer.service import ContentGenerationService, evidence_gate

from _b12_helpers import (
    SAMPLE_BODY,
    approved_registry,
    hotspot_topic,
    make_ctx,
    make_draft,
    news_block,
    news_topic,
    sha256_text,
)
from _br_helpers import passing_queue_for

#: **固定审核时钟**。A/B 两组的所有"新鲜/过期"都是相对它算的。
NOW = "2026-11-08T12:00:00+08:00"
#: 相对 NOW 约 1.1 天 —— 在 7 天窗口内
FRESH_PUB = "2026-11-07T09:00:00+08:00"
#: 相对 NOW 约 3.9 年 —— 远超 7 天窗口
OLD_PUB = "2022-12-14T10:00:00+08:00"
#: 采集时刻（相对 NOW 4 小时）—— 刻意做得**很新鲜**，用来证明它救不了旧闻
FRESH_COLLECTED = "2026-11-08T08:00:00+08:00"
#: ``NOW`` 的 datetime 形态（``topic_gate.check`` 接受 datetime 入参）
NOW_DT = datetime.fromisoformat(NOW)
#: 正文抓取时刻，与 FRESH_COLLECTED 相差 5 分钟（不触发 skew 留痕）
FETCHED_AT = "2026-11-08T08:05:00+08:00"


# ------------------------------------------------------------------ 辅助
def _news(*, published_at: str = FRESH_PUB, published_at_status: str = "OK",
          content: str = SAMPLE_BODY, content_status: str = "OK",
          content_sha256: str | None = None, **over) -> dict:
    block = news_block(published_at=published_at,
                       published_at_status=published_at_status,
                       content=content, content_status=content_status,
                       content_sha256=content_sha256)
    block["collected_at"] = FETCHED_AT
    block.update(over)
    return block


def _topic(**over) -> dict:
    """一条**新鲜**的新闻选题；用 ``over`` 覆盖任意字段。"""
    news = over.pop("news", None) or _news()
    return news_topic(news=news, collected_at=FRESH_COLLECTED, **over)


def _ctx(topic: dict, *, body: str = "本次博览会吸引了大量参展企业。"):
    return make_ctx(topic, draft=make_draft(body=body), now=NOW)


def _codes(res) -> set:
    return {f.code for f in (res.findings or [])}


@pytest.fixture(autouse=True)
def _registry():
    """统一注入"已批准"测试注册表，并在结束后清空覆盖与缓存。

    不清空会污染同进程内的其他用例（``source_registry`` 是模块级状态）。
    """
    sr.set_registry_override(approved_registry())
    try:
        yield
    finally:
        sr.set_registry_override(None)
        sr.reset_cache()


# ==================================================================
# A 组：发布时间与采集时间分离（7 项）
# ==================================================================
def test_a1_old_news_with_fresh_collection_is_blocked():
    """A1 **核心缺陷**：发布时间是 2022 年、采集时间是刚刚 → 必须拦。

    旧实现会在 published 缺失时回退 collected，这里 published 存在但过期，
    所以两种回退路径都要被证明堵死。
    """
    topic = _topic(news=_news(published_at=OLD_PUB))
    res = topic_gate.check(_ctx(topic), now=NOW_DT)

    assert res.status == CHECK_FAIL, f"旧闻没有被阻断：{sorted(_codes(res))}"
    assert "TOPIC_STALE" in _codes(res)
    assert res.data["freshness"]["publication"]["status"] == "STALE"
    assert res.data["freshness"]["publication"]["basis_field"] == "published_at"
    # 采集快照本身是新鲜的 —— 这正是旧实现蒙混的入口
    assert res.data["freshness"]["collection"]["status"] == "FRESH"


def test_a2_fresh_news_passes_and_records_publication_basis():
    """A2 正向对照：窗口内的新闻必须通过，且时效依据是 published_at。"""
    res = topic_gate.check(_ctx(_topic()), now=NOW_DT)

    assert res.status == CHECK_PASS, f"新鲜新闻被误拦：{sorted(_codes(res))}"
    assert res.data["fresh_basis"] == "published_at"
    assert res.data["freshness"]["publication"]["status"] == "FRESH"


def test_a3_missing_published_at_cannot_be_rescued_by_collection_time():
    """A3 发布时间缺失 → 阻断；采集时间再新鲜也不能当发布时间。"""
    topic = _topic(news=_news(published_at="", published_at_status="MISSING"))
    res = topic_gate.check(_ctx(topic), now=NOW_DT)

    assert res.status == CHECK_FAIL, f"缺失发布时间被放过：{sorted(_codes(res))}"
    assert "TOPIC_PUBLISHED_AT_MISSING" in _codes(res)
    pub = res.data["freshness"]["publication"]
    assert pub["status"] == "MISSING"
    # 采集判定与发布判定是两块独立数据，谁也顶替不了谁
    assert res.data["freshness"]["collection"]["status"] == "FRESH"


def test_a4_unparsable_published_at_is_blocked():
    """A4 发布时间格式错误 → 阻断（不得当作"没有时间"轻轻放过）。"""
    res = topic_gate.check(_ctx(_topic(news=_news(published_at="昨天下午"))),
                           now=NOW_DT)

    assert res.status == CHECK_FAIL, f"格式错误被放过：{sorted(_codes(res))}"
    assert "TOPIC_PUBLISHED_AT_INVALID" in _codes(res)
    assert res.data["freshness"]["publication"]["status"] == "INVALID"


def test_a5_future_published_at_is_blocked():
    """A5 发布时间晚于"现在"+容差 → 阻断（时钟异常/时间伪造）。"""
    res = topic_gate.check(_ctx(_topic(news=_news(published_at="2027-06-01T00:00:00+08:00"))),
                           now=NOW_DT)

    assert res.status == CHECK_FAIL, f"未来时间被放过：{sorted(_codes(res))}"
    assert "TOPIC_PUBLISHED_AT_FUTURE" in _codes(res)
    assert res.data["freshness"]["publication"]["status"] == "FUTURE"


def test_a6_historical_background_is_allowed_but_never_current_news():
    """A6 历史背景：允许存在，但**不得**充当当前新闻证据。

    这条落实"时效规则按内容类型设计，不一刀切"：旧闻本身不是错，
    错的是拿它冒充今天的新闻。
    """
    topic = _topic(news=_news(published_at=OLD_PUB))
    topic["extra"]["content_role"] = topic_gate.ROLE_HISTORICAL
    res = topic_gate.check(_ctx(topic), now=NOW_DT)

    assert res.status == CHECK_PASS, f"历史背景角色被误拦：{sorted(_codes(res))}"
    verdict = res.data["freshness"]
    assert verdict["role"] == topic_gate.ROLE_HISTORICAL
    assert verdict["publication"]["historical_only"] is True
    assert verdict["usable_as_current_news"] is False
    assert "TOPIC_STALE" not in _codes(res)


def test_a7_one_fresh_source_cannot_refresh_a_stale_sibling():
    """A7 多来源：主来源新鲜，另一来源过期 → 整体阻断。

    "其中一源新鲜"不是"这条新闻新鲜"的理由；也不允许把过期来源悄悄剔掉
    只留新鲜的，因为"该留谁"没有可自动判定的答案。
    """
    topic = _topic()
    topic["merged_sources"] = [
        {"source_key": "people_politics", "published_at": "2021-05-01T00:00:00+08:00"},
    ]
    res = topic_gate.check(_ctx(topic), now=NOW_DT)

    assert res.status == CHECK_FAIL, f"混合新旧来源被放过：{sorted(_codes(res))}"
    assert "TOPIC_PUBLICATION_MIXED" in _codes(res)
    verdict = res.data["freshness"]
    assert verdict["publication"]["status"] == "FRESH"          # 主来源确实新鲜
    assert verdict["publication"]["mixed_sources"] is True
    assert verdict["publication"]["stale_sources"] == ["people_politics"]


# ==================================================================
# B 组：证据冲突与不确定状态自动阻断（8 项）
# ==================================================================
def test_b1_source_contradiction_fails_closed_not_needs_review():
    """B1 **N7 缺陷**：来源之间事实矛盾 → FAIL，不是 NEEDS_REVIEW。"""
    topic = _topic()
    topic["extra"] = dict(topic.get("extra") or {})
    topic["extra"]["title"] = "另一来源给出的完全不同标题"

    res = fact_checker.check(_ctx(topic))

    assert res.status == CHECK_FAIL, f"来源矛盾没有失败关闭：{res.status}"
    assert "FACT_SOURCE_CONTRADICTION" in _codes(res)
    assert res.status != CHECK_NEEDS_REVIEW
    assert "FACT_SOURCE_CONTRADICTION" in res.data["fail_closed_codes"]


def test_b2_missing_number_evidence_fails_closed():
    """B2 关键数字缺证据 → FAIL。"""
    topic = _topic()
    res = fact_checker.check(_ctx(topic, body="本次博览会共吸引参展企业 987654 家。"))

    assert res.status == CHECK_FAIL, f"无依据数字被放过：{res.status}"
    assert "FACT_NUMBER_UNVERIFIED" in _codes(res)


def test_b3_unusable_body_fails_closed():
    """B3 正文不可用（content_status != OK）→ FAIL。"""
    topic = _topic(news=_news(content_status="UNAVAILABLE"))
    res = fact_checker.check(_ctx(topic))

    assert res.status == CHECK_FAIL, f"正文不可用被放过：{res.status}"
    assert "FACT_BODY_NOT_USABLE" in _codes(res)


def test_b4_empty_body_with_no_claims_is_not_silently_not_applicable():
    """B4 正文为空 + 稿件没有数字 → 以前会滑成 NOT_APPLICABLE，现在必须 FAIL。

    这是"证据越糟反而越容易过"的反向激励，本轮封掉。
    """
    topic = _topic(news=_news(content="", content_sha256=""))
    res = fact_checker.check(_ctx(topic))

    assert res.status == CHECK_FAIL, f"空正文被当成无事发生：{res.status}"
    assert res.status != CHECK_NOT_APPLICABLE
    assert "FACT_BODY_NOT_USABLE" in _codes(res)


def test_b5_body_hash_mismatch_fails_closed():
    """B5 正文与登记哈希不一致 → FAIL。"""
    topic = _topic(news=_news(content_sha256=sha256_text("完全不同的另一段正文")))
    res = fact_checker.check(_ctx(topic))

    assert res.status == CHECK_FAIL, f"哈希不一致被放过：{res.status}"
    assert "FACT_EVIDENCE_HASH_MISMATCH" in _codes(res)


def test_b6_missing_publication_time_fails_closed():
    """B6 发布时间缺失/不可用 → FAIL（不得用采集时间顶替后放行）。"""
    topic = _topic(news=_news(published_at="", published_at_status="MISSING"))
    res = fact_checker.check(_ctx(topic))

    assert res.status == CHECK_FAIL, f"时间缺失被放过：{res.status}"
    assert "FACT_SOURCE_TIME_MISSING" in _codes(res)


def test_b7_model_self_reported_unverified_fails_closed():
    """B7 模型自报依据为 UNVERIFIED（核验结果未知）→ FAIL。"""
    topic = _topic()
    draft = make_draft(body="本次博览会吸引了大量参展企业。",
                       facts=[{"claim": "参展规模", "evidence": "UNVERIFIED"}])
    res = fact_checker.check(make_ctx(topic, draft=draft, now=NOW))

    assert res.status == CHECK_FAIL, f"自报未核实被放过：{res.status}"
    assert "FACT_MODEL_SELF_UNVERIFIED" in _codes(res)


def test_b8_clean_evidence_without_claims_is_not_over_blocked():
    """B8 正向对照：证据完好、稿件没有具体断言 → 不得被判 FAIL。

    这条确认 B4 的收紧没有变成"一律 FAIL"的一刀切：证据合格时，
    没有断言的稿件既可能是 NOT_APPLICABLE，也可能是 PASS（取决于
    稿件里有没有可提取的断言），但**都不会**进失败关闭清单。
    """
    topic = _topic()
    res = fact_checker.check(_ctx(topic))

    assert res.status != CHECK_FAIL, f"证据完好却被判失败：{sorted(_codes(res))}"
    assert res.status in (CHECK_NOT_APPLICABLE, CHECK_PASS)
    assert res.data["fail_closed_codes"] == []
    assert res.data["body_usable"] is True


# ==================================================================
# C 组：写作入口真的接上了闸门（5 项）
# ==================================================================
def _article_payload() -> dict:
    return {
        "title": "博览会开幕：参展企业数量创新高",
        "summary": "依据原文正文梳理，不做原文之外的推断。",
        "body": "本次博览会吸引了大量参展企业，具体数量见原文。\n\n其余内容概括说明。",
        "subheadings": [],
        "facts": [{"claim": "参展企业较多", "evidence": "原文正文"}],
        "tags": ["展会"],
        "cover_requirement": "中性封面",
    }


def _client() -> MockModelClient:
    return MockModelClient([json.dumps(_article_payload(), ensure_ascii=False)])


def test_c1_unusable_body_blocks_writing_before_any_model_call(tmp_path):
    """C1 正文不可用 → 写作被拒，**模型零调用**。"""
    client = _client()
    topic = _topic(news=_news(content_status="UNAVAILABLE"))
    q = passing_queue_for(tmp_path, topic)
    res = ContentGenerationService(client, timezone="Asia/Shanghai").generate(
        topic, "article", queue=q)

    assert res.ok is False, "正文不可用时仍然生成了内容"
    assert res.status == "BLOCKED"
    assert res.error_type == "EvidenceBlocked"
    assert "EVIDENCE_CONTENT_UNAVAILABLE" in res.gate["codes"]
    assert res.draft is None
    assert client.calls == [], "证据不足时仍调用了模型（白花钱）"


def test_c2_unconfirmed_source_blocks_writing(tmp_path):
    """C2 来源无法确认（SOURCE_UNKNOWN）→ 写作被拒。"""
    sr.set_registry_override({})          # 空注册表 → 任何来源都不可确认
    client = _client()
    topic = _topic()
    q = passing_queue_for(tmp_path, topic)
    res = ContentGenerationService(client, timezone="Asia/Shanghai").generate(
        topic, "article", queue=q)

    assert res.ok is False, "来源未确认仍然写作"
    assert "EVIDENCE_SOURCE_UNCONFIRMED" in res.gate["codes"]
    assert client.calls == []


def test_c3_missing_publication_time_blocks_writing(tmp_path):
    """C3 原文发布时间缺失 → 写作被拒（不得用采集时间开工）。"""
    client = _client()
    topic = _topic(news=_news(published_at="", published_at_status="MISSING"))
    q = passing_queue_for(tmp_path, topic)
    res = ContentGenerationService(client, timezone="Asia/Shanghai").generate(
        topic, "article", queue=q)

    assert res.ok is False, "发布时间缺失仍然写作"
    assert "EVIDENCE_PUBLISHED_AT_MISSING" in res.gate["codes"]
    assert client.calls == []


def test_c4_hash_mismatch_blocks_writing(tmp_path):
    """C4 正文哈希脱钩 → 写作被拒（不可证明的正文不得进入提示词）。"""
    client = _client()
    topic = _topic(news=_news(content_sha256=sha256_text("另一段正文")))
    q = passing_queue_for(tmp_path, topic)
    res = ContentGenerationService(client, timezone="Asia/Shanghai").generate(
        topic, "article", queue=q)

    assert res.ok is False, "哈希脱钩仍然写作"
    assert "EVIDENCE_HASH_MISMATCH" in res.gate["codes"]
    assert client.calls == []


def test_c5_hotspot_path_is_not_touched_by_the_gate(tmp_path):
    """C5 正向对照：热榜（无 news 段）不受此闸门影响。

    闸门 ``applicable=False`` 表示"不适用"，不是"放行"；热榜的证据要求
    由 topic_gate 与校验层负责。
    """
    topic = hotspot_topic()
    gate = evidence_gate(topic)
    assert gate["applicable"] is False and gate["blocked"] is False

    client = _client()
    q = passing_queue_for(tmp_path, topic)
    res = ContentGenerationService(client, timezone="Asia/Shanghai").generate(
        topic, "article", queue=q)
    assert res.ok is True, f"热榜被误拦：{res.error}"
    assert len(client.calls) == 1


# ==================================================================
# D 组：安全状态映射（5 项）
# ==================================================================
def test_d1_needs_review_maps_to_fail_closed_not_pass():
    """D1 判定层：NEEDS_REVIEW 收敛为 FAIL_CLOSED（V4.0 既有能力，此处锁住）。"""
    assert decide([CheckResult(checker="x", status=CHECK_NEEDS_REVIEW,
                               findings=[])]).decision == DECISION_FAIL_CLOSED
    assert decide([CheckResult(checker="ok", status=CHECK_PASS,
                               findings=[])]).decision == DECISION_PASS


def test_d2_fact_check_fail_becomes_elimination_not_human_review():
    """D2 核验 FAIL 之后不存在"转人工"这一终点。

    如实记录 **两段** 既有语义（本轮只改前者，不改后者）：

    * ``fact_checker.check`` 自己返回 ``CHECK_FAIL`` —— 本轮新增的失败关闭处置；
    * 判定层对"来源矛盾"给出的结论是 ``FAIL_CLOSED``（无修订轮次时）。
      ``severity`` 仍是 ``major``，因此**有**修订轮次时它会落到 ``REVISE``
      （既有自动修订能力，本轮不动，见 ``FAIL_CLOSED_CODES`` 的注释）。

    无论哪条分支，都**不会** ``PASS``，也不会 ``needs_human``。
    """
    topic = _topic()
    topic["extra"] = dict(topic.get("extra") or {})
    topic["extra"]["title"] = "另一来源给出的完全不同标题"
    res = fact_checker.check(_ctx(topic))
    assert res.status == CHECK_FAIL, f"核验层没有失败关闭：{res.status}"
    assert "FACT_SOURCE_CONTRADICTION" in res.data["fail_closed_codes"]

    no_revision = decide([res], revision_available=False)
    assert no_revision.decision == DECISION_FAIL_CLOSED, no_revision.decision
    assert no_revision.needs_human is False

    with_revision = decide([res], revision_available=True)
    assert with_revision.decision == "REVISE", with_revision.decision
    assert with_revision.decision != DECISION_PASS

    # 矛盾无法在稿件里修好：改完再核仍是同一条矛盾 → 最终仍是淘汰
    again = fact_checker.check(_ctx(topic))
    assert again.status == CHECK_FAIL
    assert decide([again], revision_available=False).decision == DECISION_FAIL_CLOSED


def test_d3_writer_never_treats_missing_evidence_as_pass(tmp_path):
    """D3 写作入口对外契约：被拒时 ``ok=False`` 且**不带草稿**。"""
    topic = _topic(news=_news(content_status="UNAVAILABLE"))
    q = passing_queue_for(tmp_path, topic)
    res = ContentGenerationService(_client(), timezone="Asia/Shanghai").generate(
        topic, "article", queue=q)
    assert res.ok is False and res.draft is None
    assert res.to_dict()["gate"]["blocked"] is True
    assert res.model_status == "MODEL_BLOCKED"


def test_d4_gate_is_pure_and_idempotent():
    """D4 闸门不修改入参、多次调用结果一致（不产生隐藏状态）。"""
    topic = _topic(news=_news(content_status="UNAVAILABLE"))
    snapshot = json.dumps(topic, ensure_ascii=False, sort_keys=True)

    first = evidence_gate(topic)
    second = evidence_gate(topic)

    assert first == second
    assert json.dumps(topic, ensure_ascii=False, sort_keys=True) == snapshot


def test_d5_staleness_has_exactly_one_implementation():
    """D5 静态约束：核验层**不重复实现**"过期"判定。

    ``_FACT_FRESHNESS_HANDLED`` 若混进 STALE 类 code，就说明出现了第二条
    按"现在"判过期的路径 —— 同一条内容会随运行时刻得出不同结论。
    """
    handled = set(fact_checker._FACT_FRESHNESS_HANDLED)
    assert "PUBLISHED_STALE" not in handled
    assert "COLLECTED_STALE" not in handled
    # 需要时钟但语义稳定的两类（格式错误 / 未来时间）必须由核验层兜住
    assert "PUBLISHED_INVALID" in handled
    assert "PUBLISHED_FUTURE" in handled
    # 写作闸门同样不得判过期：它的判定包里不应出现 STALE 类 code
    gate_src = inspect.getsource(evidence_gate)
    assert "F_PUB_STALE" not in gate_src
    assert "F_COL_STALE" not in gate_src


def test_d5b_writer_gate_must_consume_authoritative_freshness():
    """D-5b：写作闸门必须调用权威的 ``evaluate_freshness``，不得自行实现时效规则。

    官方时钟目标 1294 = 既有 1293 + 本项。不改 ``test_d5`` 的既有断言。
    """
    gate_src = inspect.getsource(evidence_gate)
    assert "evaluate_freshness" in gate_src


def test_t4_topic_clock_unparsable_fails_closed():
    """T-4 / TOPIC_CLOCK_UNPARSABLE：注入无法解析的时钟必须失败关闭。

    选题本身相对真实系统时间是新鲜的：若实现把垃圾时钟静默退回系统时间，
    将得不到 ``TOPIC_CLOCK_UNPARSABLE``，甚至可能放行。解析失败不得与
    「未注入」（空时钟走系统时间）混为一谈。
    """
    ctx = _ctx(_topic())
    # 覆盖为无法解析的注入时钟；不传 now=，迫使 check 读取 ctx.now
    ctx.now = "not-a-time"
    res = topic_gate.check(ctx)
    assert res.status == CHECK_FAIL
    assert "TOPIC_CLOCK_UNPARSABLE" in _codes(res)
    # 失败关闭：不得 PASS
    assert res.status != CHECK_PASS

    # 对照：未注入（空时钟）不得被标成 UNPARSABLE —— 与解析失败可区分
    ctx_empty = _ctx(_topic())
    ctx_empty.now = ""
    res_empty = topic_gate.check(ctx_empty)
    assert "TOPIC_CLOCK_UNPARSABLE" not in _codes(res_empty)


def test_t8_content_change_under_fixed_clock_invalidates_fingerprint():
    """T-8：固定时钟下内容变更后，内容指纹必须变化，旧结论不得沿用。

    此前只在工作目录探针 ``T8_content_changed``（sha_changed、revision_note、
    revision_has_previous）里验证，未入库。本项把「同一注入时钟、内容变了
    则指纹必变，且时钟不得丢失」锁进仓库。编排层 REVISE 在内容变化后
    会重算 sha、写明旧结论作废——指纹变化是那条链路的必要前提。
    """
    from content_quality.models import compute_content_hash

    topic = _topic()
    d1 = make_draft(body="原稿正文甲。本次博览会吸引了大量参展企业。" * 3)
    d2 = make_draft(body="修订正文乙。主办方公布了新的参观安排。" * 3)
    ctx1 = make_ctx(topic, draft=d1, now=NOW)
    ctx2 = make_ctx(topic, draft=d2, now=NOW)
    assert ctx1.now == NOW
    assert ctx2.now == NOW
    assert ctx1.content_sha256 != ctx2.content_sha256
    assert compute_content_hash(d1) != compute_content_hash(d2)
    assert ctx1.content_sha256 == compute_content_hash(d1)
    assert ctx2.content_sha256 == compute_content_hash(d2)


def test_remaining_constructors_inject_now():
    """剩余构造点必须把 now 写入 ReviewContext，不得只在本地算完就丢掉。

    位点：hot_selector 两处、cli 审核构造、pipeline._run_review。
    未注入时仍允许空串（下游用系统时间，属生产默认）。本项只锁「会传 now」。
    """
    import content_quality.hot_selector as hot_selector
    from ttauto import cli as cli_mod
    from ttauto.pipeline import ContentPipeline

    hs = inspect.getsource(hot_selector.score_candidate)
    assert "now=_ctx_now_str(now)" in hs
    hs2 = inspect.getsource(hot_selector.screen_topic)
    assert "now=_ctx_now_str(now)" in hs2

    cli_src = inspect.getsource(cli_mod)
    assert 'now=str(getattr(args, "now", "") or "").strip()' in cli_src

    pipe_src = inspect.getsource(ContentPipeline._run_review)
    assert "now=" in pipe_src and "self" in pipe_src
    init_src = inspect.getsource(ContentPipeline.__init__)
    assert "now: str" in init_src or "now:" in init_src
