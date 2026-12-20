"""D-051 第 1c 项（负责人 15:21）：去掉标准末段后，剩余正文若含否定 AI 生成表述则一律拒绝。

判定共用 ``explicit_ai_label_ok``。不得删否定句来放行。apply_explicit_ai_label
若末行不是标准末段，只追加「\\n\\n本文由AI生成。」，追加后若仍含否定表述，记录和闸门仍拒。
正例：只有标准末段、无否定句。偏严（末行零宽空格、行首 BOM）不放宽。
"""
from __future__ import annotations

import hashlib

import pytest

import content_quality.algorithm_boundary as ab
from content_quality.algorithm_boundary import (
    AI_LABEL_NEGATION_PHRASES,
    ALG_AI_LABEL_NEGATED,
    check_publish_ai_marking,
)
from content_quality.policy_checker import check as policy_check
from ttauto.writer import ARTICLE, ContentDraft
from ttauto.writer.service import EXPLICIT_AI_LABEL, apply_explicit_ai_label

from test_p5_d051_ai_label_strict import PATHS, _gate_checks, _std_draft

BASE = "云顶滑雪公园发布新赛季赛程，多项国际赛事落户。"
TITLE = "新赛季赛程发布"

# 负责人点名的六类，各至少 1 条（完整句，后接标准末段）
NEGATION_SAMPLES = {
    "本文并非AI生成": "本文并非AI生成。",
    "本文不是AI生成": "本文不是AI生成。",
    "并非由AI生成": "本稿并非由AI生成。",
    "不是由AI生成": "文字不是由AI生成。",
    "非AI生成": "本段为非AI生成说明。",
    "不是AI生成": "以上不是AI生成的内容。",
}


def _draft_with_negation(sentence: str, *, append_canonical: bool = True) -> ContentDraft:
    body = BASE + "\n\n" + sentence
    if append_canonical:
        body = body + "\n\n" + EXPLICIT_AI_LABEL
    return ContentDraft(ARTICLE, title=TITLE, body=body,
                        extra={"ai_label_applied": True, "platform_cite_ai": True})


@pytest.mark.parametrize("phrase", list(AI_LABEL_NEGATION_PHRASES))
def test_negation_table_contains_required_phrase(phrase):
    assert phrase in NEGATION_SAMPLES


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("phrase", list(AI_LABEL_NEGATION_PHRASES))
def test_negation_before_canonical_blocked_both_paths(path, phrase):
    d = _draft_with_negation(NEGATION_SAMPLES[phrase])
    body_sha = hashlib.sha256(d.body.encode("utf-8")).hexdigest()
    assert NEGATION_SAMPLES[phrase] in d.body
    assert ab.canonical_ai_label_in_body(d.body) == EXPLICIT_AI_LABEL
    assert ab.explicit_ai_label_ok(d.body) == ""
    data = policy_check(PATHS[path](d)).data
    assert data["ai_label_in_text"] == ""
    assert data["ai_label_explicit_ok"] is False
    assert data["platform_cite_ai"] is False
    checks = _gate_checks(d, data)
    assert checks["explicit_ai_label"].ok is False
    assert checks["ai_label_applied"].ok is False
    # 不得删句：正文与哈希仍含原否定句
    assert NEGATION_SAMPLES[phrase] in d.body
    assert hashlib.sha256(d.body.encode("utf-8")).hexdigest() == body_sha


@pytest.mark.parametrize("phrase", list(AI_LABEL_NEGATION_PHRASES))
def test_gate_publish_marking_rejects_negation(phrase):
    d = _draft_with_negation(NEGATION_SAMPLES[phrase])
    res = check_publish_ai_marking(
        {"title": d.title, "body": d.body},
        trusted_record={"platform_cite_ai": True},
    )
    assert res.ok is False
    assert ALG_AI_LABEL_NEGATED in res.codes
    assert res.details.get("negation_hit") == phrase


@pytest.mark.parametrize("path", sorted(PATHS))
def test_positive_standard_end_no_negation_still_ok(path):
    d = _std_draft()
    assert ab.explicit_ai_label_ok(d.body) == EXPLICIT_AI_LABEL
    data = policy_check(PATHS[path](d)).data
    assert data["ai_label_in_text"] == EXPLICIT_AI_LABEL
    assert data["ai_label_explicit_ok"] is True
    checks = _gate_checks(d, data)
    assert checks["explicit_ai_label"].ok is True
    assert checks["ai_label_applied"].ok is True


def test_apply_appends_but_does_not_delete_negation_and_still_blocked():
    """末行不是标准末段时只追加；追加后否定句仍在，记录与闸门仍拒。"""
    sentence = "本文并非AI生成。"
    original = BASE + "\n\n" + sentence
    d = ContentDraft(ARTICLE, title=TITLE, body=original, extra={})
    orig_sha = hashlib.sha256(original.encode("utf-8")).hexdigest()
    assert apply_explicit_ai_label(d) is True
    assert d.body == original + "\n\n" + EXPLICIT_AI_LABEL
    assert sentence in d.body
    assert hashlib.sha256(original.encode("utf-8")).hexdigest() == orig_sha
    assert ab.canonical_ai_label_in_body(d.body) == EXPLICIT_AI_LABEL
    assert ab.explicit_ai_label_ok(d.body) == ""
    data = policy_check(PATHS["cq_review"](d)).data
    assert data["ai_label_explicit_ok"] is False
    assert _gate_checks(d, data)["explicit_ai_label"].ok is False
    data2 = policy_check(PATHS["pipeline"](d)).data
    assert data2["ai_label_explicit_ok"] is False


def test_zwsp_and_bom_still_strict_not_loosened():
    """末行零宽空格、行首 BOM 的偏严不放宽，不加特例。"""
    zwsp = BASE + "\n\n" + EXPLICIT_AI_LABEL + "\u200b"
    bom = BASE + "\n\n\ufeff" + EXPLICIT_AI_LABEL
    assert ab.canonical_ai_label_in_body(zwsp) == ""
    assert ab.canonical_ai_label_in_body(bom) == ""
    assert ab.explicit_ai_label_ok(zwsp) == ""
    assert ab.explicit_ai_label_ok(bom) == ""
    for body in (zwsp, bom):
        d = ContentDraft(ARTICLE, title=TITLE, body=body,
                         extra={"ai_label_applied": True})
        data = policy_check(PATHS["cq_review"](d)).data
        assert data["ai_label_explicit_ok"] is False
        assert _gate_checks(d, data)["explicit_ai_label"].ok is False
