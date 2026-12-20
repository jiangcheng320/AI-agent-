"""V4.1.4 / P0-4：数量核验跳过漏洞回归。

## 原始缺陷

`evidence_linkage._verify_one()` 里这一行：

```python
n_counts = extract_counts(n_title + " " + n_excerpt)
if counts and n_counts and not set(counts) & set(n_counts):   # ← 三个条件
    return CLAIM_MISMATCH
```

`n_counts` 为空时（**绝大多数单人通报都没有数字**）整个数量比对被跳过。
于是「张三等 9 名高管被查」对一条只写"张三接受审查调查"的通报可以判
``VERIFIED`` —— 9 这个数字凭空得到了"官方证实"。

## 修复后的规则

**只要正文给出人数，就必须在通报里找到能对上的那个人数**：

| 情形 | 结论 |
|---|---|
| 正文 9 人，通报无任何人数 | `COUNT_UNVERIFIED`（失败关闭） |
| 正文 1 人，通报 9 人 | `CLAIM_MISMATCH` |
| 正文 9 人，通报 90 人 | `CLAIM_MISMATCH` |
| 正文 9 人，通报 9 人，但 9 绑定的是别人 | `COUNT_UNVERIFIED` |
| 正文无人数据，通报有数字 | 不拦（正文没声称数字，就没有"夸大"可言） |
| 正文无人数据，通报无数字 | 不拦（同上） |
"""
from __future__ import annotations

import pytest

from content_quality import evidence_linkage as el
from content_quality import public_event_checker as pec
from content_quality.models import ReviewContext
from ttauto.queue import evidence as ev

from _seed_helpers import seed_official_notice


def _notice(entity="张三", *, title, excerpt=None):
    return {
        "event_id": el.event_id_for("ccdi_notice", "https://www.ccdi.gov.cn/" + title[:8]),
        "adapter_key": "ccdi_notice",
        "involved_entity": entity,
        "title": title,
        "evidence_excerpt": excerpt if excerpt is not None else title,
        "published_at": "2026-10-31T17:30:00+08:00",
        "official_source": "中央纪委国家监委网站",
        "official_source_url": "https://www.ccdi.gov.cn/x",
    }


# ====================================================================
# A. 计数抽取
# ====================================================================
@pytest.mark.parametrize("text,expect", [
    ("张三等9名高管被查", [9]),
    ("张三等九名高管被查", [9]),
    ("张三等三人被查", [3]),
    ("张三等十一人被查", [11]),
    ("张三等二十三人被查", [23]),
    ("张三等十人被查", [10]),
    ("张三等两人被查", [2]),
    ("张三被查", []),
    ("2026年10月31日通报", []),          # 日期里的数字不得被当成人数
])
def test_extract_counts(text, expect):
    assert el.extract_counts(text) == expect


# ====================================================================
# B. 用户点名的六种情形
# ====================================================================
def test_case_1_vs_9_is_mismatch():
    v = el.verify_candidate("原董事长张三等1人被查",
                            [_notice(title="原董事长张三等9人被查")])
    assert v.result == el.RESULT_CLAIM_MISMATCH
    assert not v.verified


def test_case_9_vs_90_is_mismatch():
    v = el.verify_candidate("原董事长张三等9人被查",
                            [_notice(title="原董事长张三等90人被查")])
    assert v.result == el.RESULT_CLAIM_MISMATCH
    assert not v.verified


def test_case_evidence_has_no_number_is_not_verified():
    """**这是 P0-4 的核心用例**：通报一个字都不提人数，不得判 VERIFIED。"""
    v = el.verify_candidate(
        "原董事长张三等9名高管被查",
        [_notice(title="原董事长张三接受审查调查",
                 excerpt="原董事长张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。")])
    assert v.result == el.RESULT_COUNT_UNVERIFIED
    assert not v.verified
    assert "未给出任何人数" in v.reasons[0]


def test_case_news_has_number_evidence_has_number_match():
    """正文与通报人数一致时才可能通过（防止"修得太严把正常内容也拦了"）。"""
    v = el.verify_candidate("原董事长张三等9名高管被查",
                            [_notice(title="原董事长张三等9名高管被查")])
    assert v.result == el.RESULT_VERIFIED


def test_case_multi_entity_multi_count():
    """多主体多数量：正文 12 人、通报 3 人 → 不得通过。"""
    v = el.verify_candidate(
        "原董事长张三、总经理李四等12人被查",
        [_notice(title="原董事长张三等3人被查")])
    assert v.result == el.RESULT_CLAIM_MISMATCH


def test_case_same_number_but_different_people():
    """数字都是 9，但 9 个人在正文里指张三、在通报里指王五 → 不是同一批人。"""
    v = el.verify_candidate(
        "原董事长张三等9人被查",
        [_notice(title="原董事长张三被查，另有原总经理王五等9人涉案")])
    assert v.result == el.RESULT_COUNT_UNVERIFIED
    assert "不是同一批人" in v.reasons[0]


# ====================================================================
# C. 不能反过来误伤
# ====================================================================
@pytest.mark.parametrize("news,notice_title", [
    ("原董事长张三被查", "原董事长张三等9人被查"),
    ("原董事长张三被查", "原董事长张三接受审查调查"),
])
def test_news_without_number_is_not_blocked_by_count_check(news, notice_title):
    """正文没声称人数，就不存在"数字被夸大"，数量环节不该拦它。"""
    v = el.verify_candidate(news, [_notice(title=notice_title)])
    assert v.result == el.RESULT_VERIFIED, v.reasons


def test_count_binding_is_empty_when_no_known_entity():
    """没有已知实体时不做绑定 —— 避免 ``色预警`` 这类垃圾绑定造成误判。"""
    assert el.extract_count_bindings("一条红色预警 9名公职人员被查") == {}
    assert el.extract_count_bindings("原董事长张三等9人被查") == {9: "张三"}


# ====================================================================
# D. 检查器层：结论要变成 blocking finding
# ====================================================================
def _draft(title, body):
    from ttauto.writer import MICRO_POST, ContentDraft
    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["测试"], opening=title)


def _ctx(title, body, extra):
    return ReviewContext(
        content_id="c-p04", content_type="micro_post", version=1,
        draft=_draft(title, body),
        topic={"source_url": "", "extra": dict(extra)},
        extra=dict(extra),
    )


def test_checker_blocks_count_without_evidence_number(queue):
    title = "原董事长张三等9名高管被查"
    body = "原董事长张三等9名高管被查。"
    seed_official_notice(queue, title="原董事长张三接受纪律审查和监察调查", entity="张三")
    topic = ev.attach_to_topic(queue, {"title": title, "source_url": "", "extra": {}})

    res = pec.check(_ctx(title, body, topic["extra"]))
    assert res.status == "FAIL"
    codes = {f.code for f in res.findings}
    assert "PUBLIC_EVENT_COUNT_UNVERIFIED" in codes, codes
    assert res.data["evidence_result"] == el.RESULT_COUNT_UNVERIFIED


def test_checker_passes_when_count_matches(queue):
    title = "原董事长张三等9人被查"
    body = "原董事长张三等9人被查。"
    seed_official_notice(queue, title="原董事长张三等9人被查", entity="张三")
    topic = ev.attach_to_topic(queue, {"title": title, "source_url": "", "extra": {}})

    res = pec.check(_ctx(title, body, topic["extra"]))
    assert res.status == "PASS", [(f.code, f.message) for f in res.findings]


# ====================================================================
# E. 结构性回归：那条"三条件与"不能再出现在源码里
# ====================================================================
def test_no_shortcircuit_count_check_left():
    """直接从源码断言：不允许再写 ``if counts and n_counts and ...``。

    这类"缺数据就跳过比对"的写法是本阶段最典型的一类缺陷，
    用一条源码级断言把它钉死，避免以后重构时又加回来。
    注释行会被排除：文档里引用旧代码是允许的。
    """
    import pathlib
    import re

    src = pathlib.Path(el.__file__).read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines()
                     if not line.strip().startswith("#"))
    assert not re.search(r"if\s+counts\s+and\s+n_counts\s+and", code)
