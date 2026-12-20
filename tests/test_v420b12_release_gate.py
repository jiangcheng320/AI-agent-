"""V4.2-B1.2 / 第 8 步 T-10：ReleaseGate 不可绕过。

## 为什么单独测这一层

C1～C4 都是在**写之前 / 写之后**的判定。真正的最后一道门是 ``ReleaseGate``：
如果那里不重新看新闻来源，那么"来源未获批"只会在生成阶段失败，
而一条**已经**生成成功的稿子仍然可以被放出去。

E4 在 ``_final_evidence_review`` 里追加了三项（走 ``_extra_checks`` 通道，
与内置检查项同等权重，**不存在"只记录不影响结论"的软检查**）：

| 检查项 | 防的是 |
|---|---|
| ``news_source_admitted`` | 未获批来源的内容被放出去 |
| ``news_time_known`` | 时间不明的文本被当作"最新发生"发布 |
| ``news_not_self_circular`` | 正文其实是模型自己写的，却被当证据 |

## 红线（本文件最重要的两条）

1. 热榜任务**一项都不追加**：现存 197 条任务的判定完全不变；
2. ``news_source_admitted`` 通过**不替代**任何内置检查项 —— 来源获批不等于
   有审核记录、不等于事实核验通过。所以下面专门有一条用例把这两件事分开测。

全部离线；``ToutiaoPublisher`` 不参与；数据库是 ``tmp_path`` 下的独立库。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from content_quality import ReleaseGate
from content_quality import source_registry as sr
from ttauto.queue import status as st

from _b12_helpers import (
    SAMPLE_BODY,
    approved_registry,
    hotspot_topic,
    news_block,
    sha256_text,
)

NEWS_CHECKS = {"news_source_admitted", "news_time_known", "news_not_self_circular"}


class _NoRecorder:
    """空审核仓库：让内置的 ``review_record_exists`` 一定不通过。

    这样"因为没审核记录而拒绝"与"因为新闻来源不合格而拒绝"就分得清了 ——
    断言只落在 ``NEWS_CHECKS`` 上，不会被其它失败项污染。
    """

    def latest_matching(self, content_id, sha):        # noqa: ARG002
        return None


def _gate(queue) -> ReleaseGate:
    return ReleaseGate(_NoRecorder(), timezone="Asia/Shanghai", task_queue=queue)


def _checks(res) -> dict:
    return {c.name: c for c in res.checks}


def _failed(res) -> set:
    return {c.name for c in res.checks if not c.ok}


def _group(topic, *, body: str = "", content_type: str = "micro_post"):
    """把 topic 变成一条真实的 READY 任务（新闻 / 热榜都走这里）。"""
    payload = {
        "collected_at": topic.get("collected_at"),
        "hot_value": topic.get("hot_value"),
        "rank": topic.get("rank"),
        "adapter_key": topic.get("adapter_key"),
        "merged_sources": list(topic.get("merged_sources") or []),
        "extra": dict(topic.get("extra") or {}),
        "content": {"title": "标题", "body": body or "这是一段待发布正文。",
                    "content_type": content_type},
    }
    if topic.get("news"):
        payload["news"] = dict(topic["news"])
    return payload


def _seed(queue, topic, *, body="", tid="t-gate", content_type="micro_post"):
    task, _ = queue.create_task(
        task_type="news" if topic.get("news") else "hotspot",
        dedup_key=f"gate:{tid}", source=str(topic.get("source") or ""),
        source_url=str(topic.get("source_url") or ""),
        trend_id=topic.get("trend_id"), title=str(topic.get("title") or ""),
        payload=_group(topic, body=body, content_type=content_type),
        task_id=tid, status=st.READY,
    )
    return queue.get_task(task.task_id)


# ====================================================================
# 一、热榜任务：三项一个都不追加（现存任务判定不变）
# ====================================================================
def test_hotspot_task_gets_no_news_checks(queue):
    task = _seed(queue, hotspot_topic(), tid="t-gate-hot")
    res = _gate(queue).check_by_task_id(task.task_id)
    names = set(_checks(res))
    assert not (NEWS_CHECKS & names), f"热榜任务不该出现新闻检查项：{NEWS_CHECKS & names}"


# ====================================================================
# 二、新闻任务：三项都出现，且按事实判
# ====================================================================
def test_news_task_gets_all_three_checks(queue):
    task = _seed(queue, news_topic_safe(), tid="t-gate-news")
    with sr.override_registry(approved_registry()):
        res = _gate(queue).check_by_task_id(task.task_id)
    assert NEWS_CHECKS <= set(_checks(res))


def test_unapproved_source_blocks_that_check(queue):
    """注册表里没有这家媒体 → ``news_source_admitted`` 失败。"""
    task = _seed(queue, news_topic_safe(), tid="t-gate-unapproved")
    with sr.override_registry({}):
        res = _gate(queue).check_by_task_id(task.task_id)
    c = _checks(res)["news_source_admitted"]
    assert c.ok is False
    assert "SOURCE_UNKNOWN" in c.detail
    assert res.ok is False


def test_known_source_also_blocks_release(queue):
    """``SOURCE_KNOWN``（身份已确认、未审批）同样不得放行。"""
    reg = approved_registry()
    reg["chinanews_scroll"] = dict(reg["chinanews_scroll"], approval_status="SOURCE_KNOWN")
    task = _seed(queue, news_topic_safe(), tid="t-gate-known")
    with sr.override_registry(reg):
        res = _gate(queue).check_by_task_id(task.task_id)
    assert _checks(res)["news_source_admitted"].ok is False
    assert "SOURCE_KNOWN" in _checks(res)["news_source_admitted"].detail


def test_approved_source_passes_only_that_check(queue):
    """来源合格时这一项必须通过 —— 否则它就成了"永远失败"的死检查。"""
    task = _seed(queue, news_topic_safe(), tid="t-gate-approved")
    with sr.override_registry(approved_registry()):
        res = _gate(queue).check_by_task_id(task.task_id)
    checks = _checks(res)
    assert checks["news_source_admitted"].ok is True
    assert checks["news_time_known"].ok is True
    assert checks["news_not_self_circular"].ok is True
    # 但整体仍然拒绝：没有审核记录。**来源合格不等于可以发布。**
    assert res.ok is False
    assert "review_record_exists" in _failed(res)


def test_approval_never_replaces_the_review_record(queue):
    """红线：把来源批到 APPROVED 也不能让一条没有审核记录的稿子通过。"""
    task = _seed(queue, news_topic_safe(), tid="t-gate-noredord")
    with sr.override_registry(approved_registry()):
        res = _gate(queue).check_by_task_id(task.task_id)
    failed = _failed(res)
    assert NEWS_CHECKS.isdisjoint(failed), "新闻三项都合格的情况下不该因它们失败"
    assert "review_record_exists" in failed


def test_missing_publish_time_blocks_release(queue):
    topic = news_topic_safe(news=news_block(published_at="", published_at_status="MISSING",
                                            published_at_source="none"))
    task = _seed(queue, topic, tid="t-gate-notime")
    with sr.override_registry(approved_registry()):
        res = _gate(queue).check_by_task_id(task.task_id)
    c = _checks(res)["news_time_known"]
    assert c.ok is False
    assert "published_at" in c.detail


def test_self_circular_body_blocks_release(queue):
    """待发布正文与"原文正文"逐字相同 → 证据就是稿件本身，必须拒绝。"""
    body = "本次博览会共吸引参展企业 1388 家。"
    topic = news_topic_safe(news=news_block(content=body, content_sha256=sha256_text(body)))
    task = _seed(queue, topic, body=body, tid="t-gate-circular")
    with sr.override_registry(approved_registry()):
        res = _gate(queue).check_by_task_id(task.task_id)
    c = _checks(res)["news_not_self_circular"]
    assert c.ok is False
    assert "自证" in c.detail


# ====================================================================
# 三、闸门结构与 fail-closed
# ====================================================================
def test_news_checks_are_not_soft(queue):
    """三项必须真的参与 ``all(c.ok ...)``，不是只往 data 里记一行。"""
    task = _seed(queue, news_topic_safe(), tid="t-gate-soft")
    with sr.override_registry({}):
        res = _gate(queue).check_by_task_id(task.task_id)
    assert res.ok is False
    assert "news_source_admitted" in res.block_reason_map()


def test_gate_refuses_without_task_store():
    """没有可信存储 → fail closed，不给"看起来像通过"的结果。

    注意 ``trusted`` 的语义：它表示"入参是否全部来自可信存储"。
    这里压根没有入参可被污染，所以 ``trusted=True`` 是对的 ——
    要断言的是**结论必须是拒绝**，而不是某个字段的取值方向。
    """
    res = ReleaseGate(_NoRecorder()).check_by_task_id("whatever")
    assert res.ok is False
    assert res.failed_check_names() == ["TASK_STORE_UNAVAILABLE"]
    assert res.block_reason_map()["TASK_STORE_UNAVAILABLE"]


def test_gate_refuses_unknown_task_id(queue):
    res = _gate(queue).check_by_task_id("t-does-not-exist")
    assert res.ok is False
    assert res.failed_check_names() == ["TASK_NOT_FOUND"]


# ------------------------------------------------------------------ 辅助
def news_topic_safe(**extra):
    """带完整 news 段的新闻选题（避免与本文件里其它导入重名）。"""
    from _b12_helpers import news_topic

    return news_topic(**extra)
