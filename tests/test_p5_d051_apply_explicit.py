"""D-051 第 B 项（1b 残余 1，负责人裁定）：apply_explicit_ai_label 行为锁定。

用 ``canonical_ai_label_in_body`` 判定：宽松子串不再阻止追加；已有标准末段
不重复追加；只追加「\\n\\n本文由AI生成。」，不删改正文其他内容。
"""
from __future__ import annotations

import hashlib

from content_quality.algorithm_boundary import canonical_ai_label_in_body
from ttauto.writer import ARTICLE, ContentDraft
from ttauto.writer.service import EXPLICIT_AI_LABEL, apply_explicit_ai_label

BASE = "云顶滑雪公园发布新赛季赛程，多项国际赛事落户。"


def test_loose_substring_no_longer_prevents_append():
    body = BASE + "\n\n这是关于AI生成内容的讨论。"
    d = ContentDraft(ARTICLE, title="t", body=body, extra={})
    before = d.body
    sha = hashlib.sha256(before.encode("utf-8")).hexdigest()
    assert "AI生成内容" in before
    assert canonical_ai_label_in_body(before) == ""
    assert apply_explicit_ai_label(d) is True
    assert d.body == before.rstrip() + "\n\n" + EXPLICIT_AI_LABEL
    assert d.body.startswith(before.rstrip())
    assert "AI生成内容" in d.body
    assert hashlib.sha256(before.encode("utf-8")).hexdigest() == sha  # 原文本身未改
    assert canonical_ai_label_in_body(d.body) == EXPLICIT_AI_LABEL


def test_canonical_last_paragraph_not_duplicated():
    body = BASE + "\n\n" + EXPLICIT_AI_LABEL
    d = ContentDraft(ARTICLE, title="t", body=body, extra={})
    assert apply_explicit_ai_label(d) is False
    assert d.body == body
    assert d.body.count(EXPLICIT_AI_LABEL) == 1
    assert d.extra["ai_label_applied"] is True


def test_does_not_delete_or_rewrite_existing_body():
    body = "第一段保留。\n\n本文并非AI生成。\n\n第三段也保留。"
    d = ContentDraft(ARTICLE, title="t", body=body, extra={})
    assert apply_explicit_ai_label(d) is True
    assert d.body == body.rstrip() + "\n\n" + EXPLICIT_AI_LABEL
    assert "第一段保留。" in d.body
    assert "本文并非AI生成。" in d.body
    assert "第三段也保留。" in d.body
    # 不得把否定句删掉来制造放行
    assert d.body.count("本文并非AI生成。") == 1
