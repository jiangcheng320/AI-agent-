"""D-052 第 1 项（负责人 16:41 下达，授权 16:45）：1c 重做，只收紧。

去掉标准末段后，剩余正文做 NFKC → 去全部空白与零宽/格式字符 → 小写，再按三类匹配：
1) 「ai」「人工智能」「机器生成」前 8 个字以内出现否定词；2) 纯人工/人工撰写/人工创作/
真人撰写/全人工；3) 英文 not/non/no + ai。任一命中，审核记录（cq review 与流水线两条路径）
与闸门（ReleaseGate 与 gate_checks_for_publish）都拒。不删句；ZWSP/BOM 偏严不放宽。
测试报告 qa-cloud-90ad34e-report.md 第 3 节中被放行的全部例子逐条写成反例。全部离线。
"""
from __future__ import annotations

import hashlib

import pytest

import content_quality.algorithm_boundary as ab
from content_quality.algorithm_boundary import (
    ALG_AI_LABEL_NEGATED,
    check_publish_ai_marking,
    gate_checks_for_publish,
)
from content_quality.policy_checker import check as policy_check
from ttauto.writer import ARTICLE, ContentDraft
from ttauto.writer.service import EXPLICIT_AI_LABEL, apply_explicit_ai_label

from test_p5_d051_ai_label_strict import PATHS, _gate_checks, _std_draft

BASE = "云顶滑雪公园发布新赛季赛程，多项国际赛事落户。"
TITLE = "新赛季赛程发布"

#: 测试报告第 3 节「缺口」行中在 90ad34e 上记录与闸门都放行的全部例子
REPORT_LEAKS = {
    "fullwidth_AI": "本文并非ＡＩ生成。",
    "space_AI": "本文并非 AI 生成。",
    "space_fei": "此稿非 AI生成。",
    "rengong_bushiyou": "本文不是由人工智能生成。",
    "rengong_bingfei": "本文并非人工智能生成。",
    "meiyou_shiyong": "本文没有使用AI。",
    "chun_rengong": "纯人工撰写。",
    "wei_shiyong": "未使用AI生成。",
    "feiyou": "非由AI生成。",
    "bushi_xie": "不是AI写的。",
    "wu_canyu": "无AI参与。",
    "zhenren_jiqi": "真人撰写，非机器生成。",
    "en_not": "This article is not AI-generated.",
    "zwsp_inside": "非A\u200bI生成。",
}

#: 三类规则各自的补充反例（含其余否定词与人工说法、英文 non/no）
RULE_SAMPLES = {
    "w_bu": "本文不涉及AI。",
    "w_jue_fei": "本稿绝非AI所写。",
    "w_bing_bu": "本文并不依赖人工智能。",
    "w_mei": "全文没用过AI。",
    "w_wei_jiqi": "未经机器生成。",
    "h_rengong_zhuanxie": "本文由编辑人工撰写。",
    "h_rengong_chuangzuo": "系人工创作。",
    "h_quan_rengong": "全人工完成。",
    "h_zhenren": "真人撰写。",
    "en_non": "Non-AI content.",
    "en_no": "No AI was used.",
    "nbsp_ideographic": "本文\u3000并\u00a0非 AI 生成。",
    "bom_inside": "本文\ufeff不是A\u200dI生成。",
}


def _draft(sentence: str) -> ContentDraft:
    body = BASE + "\n\n" + sentence + "\n\n" + EXPLICIT_AI_LABEL
    return ContentDraft(ARTICLE, title=TITLE, body=body,
                        extra={"ai_label_applied": True, "platform_cite_ai": True})


def _assert_blocked_everywhere(d: ContentDraft, path: str) -> None:
    sha = hashlib.sha256(d.body.encode("utf-8")).hexdigest()
    assert ab.canonical_ai_label_in_body(d.body) == EXPLICIT_AI_LABEL
    assert ab.explicit_ai_label_ok(d.body) == ""
    # 记录侧
    data = policy_check(PATHS[path](d)).data
    assert data["ai_label_in_text"] == ""
    assert data["ai_label_explicit_ok"] is False
    assert data["platform_cite_ai"] is False
    # 闸门侧（ReleaseGate）
    checks = _gate_checks(d, data)
    assert checks["explicit_ai_label"].ok is False
    assert checks["ai_label_applied"].ok is False
    # 闸门侧（gate_checks_for_publish / check_publish_ai_marking）
    g = {c["name"]: c["ok"] for c in gate_checks_for_publish(
        content={"title": d.title, "body": d.body},
        trusted_record={"platform_cite_ai": True})}
    assert g["explicit_ai_label"] is False
    res = check_publish_ai_marking({"title": d.title, "body": d.body},
                                   trusted_record={"platform_cite_ai": True})
    assert ALG_AI_LABEL_NEGATED in res.codes
    assert res.details.get("negation_hit")
    # 不删句：哈希不变
    assert hashlib.sha256(d.body.encode("utf-8")).hexdigest() == sha


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("key", sorted(REPORT_LEAKS))
def test_report_leaks_blocked_record_and_gate(path, key):
    d = _draft(REPORT_LEAKS[key])
    _assert_blocked_everywhere(d, path)
    assert REPORT_LEAKS[key] in d.body


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("key", sorted(RULE_SAMPLES))
def test_rule_samples_blocked_record_and_gate(path, key):
    d = _draft(RULE_SAMPLES[key])
    _assert_blocked_everywhere(d, path)


def test_normalization_steps():
    assert ab.normalize_for_negation("ＡＩ") == "ai"
    assert ab.normalize_for_negation(" A\tI\n") == "ai"
    assert ab.normalize_for_negation("A\u200bI\ufeff\u200d") == "ai"
    assert ab.normalize_for_negation("A\u3000I\u00a0") == "ai"


@pytest.mark.parametrize("text,expect_prefix", [
    ("本文不是由人工智能生成", "neg_before_target:"),
    ("纯人工撰写", "human_authored:"),
    ("not AI", "en_negation:"),
])
def test_hit_categories(text, expect_prefix):
    assert ab.ai_label_negation_hit(text).startswith(expect_prefix)


def test_window_is_eight_chars():
    # 否定词距目标词 8 字以内命中；超过 8 字不命中（仍可能被其他类命中，这里两句都不含其他类）
    assert ab.ai_label_negation_hit("不" + "甲" * 7 + "AI")
    assert ab.ai_label_negation_hit("不" + "甲" * 8 + "AI") == ""


@pytest.mark.parametrize("path", sorted(PATHS))
def test_positive_standard_end_still_ok(path):
    d = _std_draft()
    assert ab.explicit_ai_label_ok(d.body) == EXPLICIT_AI_LABEL
    data = policy_check(PATHS[path](d)).data
    assert data["ai_label_explicit_ok"] is True
    checks = _gate_checks(d, data)
    assert checks["explicit_ai_label"].ok is True
    assert checks["ai_label_applied"].ok is True


#: 中性句误拦（偏严，负责人 16:41 认可，写入 DECISIONS）
NEUTRAL_BLOCKED = (
    "平台要求区分AI生成与非AI生成内容。",
    "识别非AI生成的图片。",
    "调查称不是AI生成的视频更受欢迎。",
    "并非由AI生成的作品方可参赛。",
    "不少企业正在布局人工智能。",
    "中国队无缘决赛，AI裁判系统首次启用。",
    "这是一段不含任何 AI 标识的正文。",
)
NEUTRAL_STILL_OK = (
    "按规定，AI生成内容需标注。",
    "本文讨论AI生成技术。",
    "他说main event will start soon.",
)


@pytest.mark.parametrize("sentence", NEUTRAL_BLOCKED)
def test_neutral_sentences_false_blocked_accepted(sentence):
    assert ab.explicit_ai_label_ok(_draft(sentence).body) == ""


@pytest.mark.parametrize("sentence", NEUTRAL_STILL_OK)
def test_neutral_sentences_without_negation_still_ok(sentence):
    assert ab.explicit_ai_label_ok(_draft(sentence).body) == EXPLICIT_AI_LABEL


def test_apply_appends_but_keeps_negation_and_blocked():
    original = BASE + "\n\n" + "本文并非 ＡＩ 生成。"
    d = ContentDraft(ARTICLE, title=TITLE, body=original, extra={})
    assert apply_explicit_ai_label(d) is True
    assert d.body == original + "\n\n" + EXPLICIT_AI_LABEL
    assert ab.explicit_ai_label_ok(d.body) == ""
    for path in PATHS:
        data = policy_check(PATHS[path](d)).data
        assert data["ai_label_explicit_ok"] is False
        assert _gate_checks(d, data)["explicit_ai_label"].ok is False


def test_zwsp_and_bom_last_paragraph_still_strict():
    zwsp = BASE + "\n\n" + EXPLICIT_AI_LABEL + "\u200b"
    bom = BASE + "\n\n\ufeff" + EXPLICIT_AI_LABEL
    for body in (zwsp, bom):
        assert ab.canonical_ai_label_in_body(body) == ""
        assert ab.explicit_ai_label_ok(body) == ""
