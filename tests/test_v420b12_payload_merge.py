"""V4.2-B1.2 / 第 2 步 T-03：`update_status` 浅合并导致正文丢失（F-03）。

## 修的是什么

旧实现只有一句顶层 `new_payload.update(payload)`。于是

```python
queue.update_status(tid, X, payload={"news": {"fact_check_status": "OK"}})
```

会把**整个** `news` 对象换成一个只含单字段的字典 —— `content`、
`content_sha256`、`published_at`、`source_key` 全部消失。

`news` 块有 26 个字段，任何"只补一个状态"的写法都会踩到，所以这不是理论风险。

## 本文件锁死的语义

1. 顶层键：patch 覆盖同名旧键，未出现的键原样保留；
2. 字典值：**递归**合并（保留 patch 未提及的子字段）；
3. `news` 块：`None` / 空串 / 空字典**不得**擦掉已有非空值；
4. `news.content` 被改动时必须同时给出自洽的 `content_sha256`，否则拒绝写入；
5. 连续多次状态更新后，正文与全部关键字段仍在；
6. 不做任何 DDL（表结构一个字段都不加）。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from ttauto.queue import TaskQueue
from ttauto.queue.store import PayloadMergeRefused, merge_payload

from _b12_helpers import (
    PUBLISHED_AT,
    news_block,
    news_topic,
    seed_task,
    sha256_text,
)
from _seed_helpers import write_topic_pass

CONTENT = "本次博览会共吸引参展企业 1388 家，意向成交额 4267 万元。"
SHA = sha256_text(CONTENT)


def _news(**overrides):
    return news_block(content=CONTENT, content_sha256=SHA, **overrides)


def _seeded(queue):
    topic = news_topic(news=_news())
    return seed_task(queue, topic)


# ---------------------------------------------------------------- 1) 纯函数语义
def test_partial_news_patch_keeps_body_and_all_fields():
    """只补一个子字段，正文与其他字段必须全部保留。"""
    current = {"news": _news(), "collected_at": "2026-11-05T16:00:49+08:00"}
    merged = merge_payload(current, {"news": {"fact_check_status": "OK"}})

    news = merged["news"]
    assert news["content"] == CONTENT
    assert news["content_sha256"] == SHA
    assert news["published_at"] == PUBLISHED_AT
    assert news["source_key"] == "chinanews_scroll"
    assert news["fact_check_status"] == "OK"
    # 字段数量不应该塌缩
    assert len(news) >= len(_news())
    # 顶层未提及的键也保留
    assert merged["collected_at"] == "2026-11-05T16:00:49+08:00"


def test_empty_patch_values_cannot_erase_body():
    """空对象 / None / 空串都不得擦掉已有正文。"""
    current = {"news": _news()}
    for patch in ({"news": {}}, {"news": None}, {"news": {"content": ""}},
                  {"news": {"content_sha256": ""}}):
        merged = merge_payload(current, patch)
        assert merged["news"]["content"] == CONTENT, f"patch={patch} 擦掉了正文"
        assert merged["news"]["content_sha256"] == SHA


def test_content_update_without_hash_is_refused():
    """改正文却不给哈希 → 拒绝（正文与哈希脱钩后无法再证明来源）。"""
    current = {"news": _news()}
    with pytest.raises(PayloadMergeRefused):
        merge_payload(current, {"news": {"content": "换成了另一段正文"}})


def test_content_update_with_wrong_hash_is_refused():
    current = {"news": _news()}
    with pytest.raises(PayloadMergeRefused):
        merge_payload(current, {"news": {"content": "换成了另一段正文",
                                         "content_sha256": SHA}})


def test_content_update_with_matching_hash_is_accepted():
    new_content = "完全不同的另一段正文，包含 99 这个数字。"
    merged = merge_payload({"news": _news()},
                           {"news": {"content": new_content,
                                     "content_sha256": sha256_text(new_content)}})
    assert merged["news"]["content"] == new_content
    assert merged["news"]["content_sha256"] == sha256_text(new_content)
    # 其他字段仍然保留
    assert merged["news"]["published_at"] == PUBLISHED_AT


def test_non_news_top_level_replace_still_works():
    """非保护键保持"覆盖"语义（不能因为修 news 就把所有更新都变成只增不减）。"""
    merged = merge_payload({"asset_link_ids": ["a", "b"]}, {"asset_link_ids": ["c"]})
    assert merged["asset_link_ids"] == ["c"]


# ---------------------------------------------------------------- 2) 真库行为
def test_update_status_keeps_news_body_across_multiple_transitions(fresh_queue):
    """连续多次状态更新后，正文与关键字段仍在（真实 SQLite 落盘）。"""
    q = fresh_queue()
    task = _seeded(q)
    assert task.payload["news"]["content"] == CONTENT
    write_topic_pass(q, task)          # COLLECTED → SELECTED 需要选题审核 PASS

    q.update_status(task.task_id, "SELECTED",
                              payload={"content_type": "article"})
    q.update_status(task.task_id, "CONTENT_GENERATED",
                              payload={"news": {"fact_check_status": "OK"}})
    q.update_status(task.task_id, "QUALITY_PASSED",
                              payload={"news": {"note": "reviewed"},
                                       "generation": {"ok": True}})

    reloaded = q.get_task(task.task_id)
    news = reloaded.payload["news"]
    assert news["content"] == CONTENT
    assert news["content_sha256"] == SHA
    assert news["published_at"] == PUBLISHED_AT
    assert news["source_key"] == "chinanews_scroll"
    assert news["fact_check_status"] == "OK"
    assert news["note"] == "reviewed"
    assert reloaded.payload["generation"]["ok"] is True


def test_update_status_does_not_erase_news_with_empty_dict(fresh_queue):
    q = fresh_queue()
    task = _seeded(q)
    write_topic_pass(q, task)
    q.update_status(task.task_id, "SELECTED", payload={"news": {}})
    news = q.get_task(task.task_id).payload["news"]
    assert news["content"] == CONTENT


def test_update_status_refuses_desynced_content_in_real_db(fresh_queue):
    q = fresh_queue()
    task = _seeded(q)
    write_topic_pass(q, task)
    with pytest.raises(PayloadMergeRefused):
        q.update_status(task.task_id, "SELECTED",
                                  payload={"news": {"content": "被替换的正文"}})
    # 失败后库里仍是原文
    news = q.get_task(task.task_id).payload["news"]
    assert news["content"] == CONTENT


def test_no_ddl_added_for_news_merge(tmp_path):
    """不得为了修浅合并引入新的表/列。"""
    q = TaskQueue(tmp_path / "schema_check.db", busy_timeout_ms=2000)
    q.init_db()
    con = sqlite3.connect(tmp_path / "schema_check.db")
    cols = [r[1] for r in con.execute("PRAGMA table_info(tasks)")]
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    con.close()
    assert "payload_json" in cols
    assert not any("news" in c for c in cols), f"tasks 表不应有 news 相关列：{cols}"
    assert "news" not in tables
    q.close()
