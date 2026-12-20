"""V4.2-B1.2 / 第 3 步 T-01：审核指纹必须覆盖正文内容哈希（F-04）。

## 修的是什么

`topic_fingerprint` 旧口径只有六个字段：`title / source / source_url / trend_id /
collected_at / adapter_key`。**正文换了指纹不变**，于是旧 PASS 会被复用到新正文上——
这正是"先拿合规正文骗到 PASS，再换正文去生成"的入口。

## 本文件锁死的语义

1. 正文哈希变化 → 指纹变化 → 旧记录 `validate()` 判定作废；
2. 正文字段变化但哈希不变（如只改了 `is_reprint`）→ 指纹仍然变化（防事后改标）；
3. 哈希**缺失**（空串）与"哈希为某个具体值"必须区分 —— 不能把缺失当成"未变化"；
4. 哈希**格式非法** → 派生出一个永不与合法哈希相等的分量（强制重审）；
5. 热榜任务（无 `news` 段）的指纹与**旧算法逐字节相同**（不得因本次改动作废旧记录）；
6. 不得通过修改正文去迁就旧哈希（由 `store.merge_payload` 的哈希自洽校验保证，
   见 `test_v420b12_payload_merge.py`）。
"""
from __future__ import annotations

import hashlib
import json

import pytest

from ttauto.queue import topic_review

from _b12_helpers import hotspot_topic, news_block, news_topic, seed_task, sha256_text
from _seed_helpers import write_topic_pass

BODY_A = "本次博览会共吸引参展企业 1388 家。"
BODY_B = "本次博览会共吸引参展企业 1399 家。"


def _seed(db_name: str, queue_factory, *, content: str = BODY_A,
          sha: str = None, extra_news=None):
    """建一条新闻任务，并推进到 SELECTED（这样后续可以继续更新状态）。"""
    q = queue_factory(db_name)
    block = news_block(content=content, content_sha256=sha)
    if extra_news:
        block.update(extra_news)
    task = seed_task(q, news_topic(news=block))
    write_topic_pass(q, task)
    q.update_status(task.task_id, "SELECTED")
    return q, q.get_task(task.task_id)


def _legacy_fingerprint(task) -> str:
    """B1.2 之前的指纹算法（照抄旧实现），用于证明热榜任务口径未变。"""
    payload = getattr(task, "payload", None) or {}
    material = {f: str(getattr(task, f, "") or "") for f in
                ("title", "source", "source_url", "trend_id")}
    material["collected_at"] = str(payload.get("collected_at") or "")
    material["adapter_key"] = str(payload.get("adapter_key") or "")
    blob = json.dumps(material, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 1) 正文变化
def test_body_change_changes_fingerprint(fresh_queue):
    q, task = _seed("fp1.db", fresh_queue)
    fp_a = topic_review.topic_fingerprint(task)

    q.update_status(task.task_id, "CONTENT_GENERATED", payload={
        "news": {"content": BODY_B, "content_sha256": sha256_text(BODY_B)}})
    fp_b = topic_review.topic_fingerprint(q.get_task(task.task_id))

    assert fp_a != fp_b, "正文换了但指纹没变 —— 旧 PASS 会被复用到新正文上"


def test_body_change_invalidates_existing_review_record(fresh_queue):
    q, task = _seed("fp2.db", fresh_queue)
    record = topic_review.get(q, task.task_id)
    ok, _why = topic_review.validate(record, task)
    assert ok, "同内容时记录应当有效（前置条件不成立，后面的断言就没意义）"

    q.update_status(task.task_id, "CONTENT_GENERATED", payload={
        "news": {"content": BODY_B, "content_sha256": sha256_text(BODY_B)}})
    changed = q.get_task(task.task_id)
    ok2, why = topic_review.validate(topic_review.get(q, task.task_id), changed)
    assert not ok2, "正文已变化，旧审核记录必须作废"
    assert ("变化" in why) or ("作废" in why), why


def test_same_body_keeps_fingerprint_stable(fresh_queue):
    """内容不变时指纹必须稳定（否则每次更新都要重审，等于审核失效）。"""
    q, task = _seed("fp3.db", fresh_queue)
    fp1 = topic_review.topic_fingerprint(task)

    q.update_status(task.task_id, "CONTENT_GENERATED",
                    payload={"news": {"fact_check_status": "OK"}})
    fp2 = topic_review.topic_fingerprint(q.get_task(task.task_id))
    assert fp1 == fp2


def test_reprint_flag_change_also_changes_fingerprint(fresh_queue):
    """只改 `is_reprint`（正文没变）也必须改变指纹——否则可以事后把转载标成首发。"""
    q, task = _seed("fp4.db", fresh_queue)
    fp1 = topic_review.topic_fingerprint(task)
    q.update_status(task.task_id, "CONTENT_GENERATED", payload={"news": {"is_reprint": True}})
    fp2 = topic_review.topic_fingerprint(q.get_task(task.task_id))
    assert fp1 != fp2


# ---------------------------------------------------------------- 2) 缺失与非法
def test_missing_hash_is_not_treated_as_unchanged(fresh_queue):
    """没有哈希 ≠ 哈希为某个具体值：两者必须可区分。"""
    q1, no_hash = _seed("fp5a.db", fresh_queue, sha="")
    q2, with_hash = _seed("fp5b.db", fresh_queue)
    assert (topic_review.topic_fingerprint(no_hash)
            != topic_review.topic_fingerprint(with_hash))


def test_legacy_task_without_news_has_no_news_component(fresh_queue):
    """没有 news 段时不加任何键 —— 不是加一个空值键。"""
    q = fresh_queue("fp6.db")
    task = seed_task(q, hotspot_topic())
    assert topic_review._news_fingerprint_bits(task.payload.get("news")) == {}


def test_invalid_hash_format_degrades_to_unmatchable_component(fresh_queue):
    """哈希格式非法 → 派生出一个永不与合法哈希相等的分量。"""
    _q1, bad = _seed("fp7a.db", fresh_queue, sha="not-a-sha256")
    _q2, good = _seed("fp7b.db", fresh_queue)
    bits_bad = topic_review._news_fingerprint_bits(bad.payload["news"])
    bits_good = topic_review._news_fingerprint_bits(good.payload["news"])
    assert bits_bad["news_content_sha256"].startswith("!invalid:")
    assert bits_bad["news_content_sha256"] != bits_good["news_content_sha256"]
    # 同一个坏值派生结果必须稳定（否则同一条任务每次算都不同，记录永远对不上）
    again = topic_review._news_fingerprint_bits(dict(bad.payload["news"]))
    assert again["news_content_sha256"] == bits_bad["news_content_sha256"]


# ---------------------------------------------------------------- 3) 热榜不受影响
def test_hotspot_fingerprint_identical_to_legacy_algorithm(fresh_queue):
    """热榜任务指纹必须与旧算法**逐字节相同**：否则 197 条历史记录全部作废。"""
    q = fresh_queue("fp8.db")
    task = seed_task(q, hotspot_topic())
    assert topic_review.topic_fingerprint(task) == _legacy_fingerprint(task)
