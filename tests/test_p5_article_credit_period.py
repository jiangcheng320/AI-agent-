"""端到端演练修复 C：AI 配图正文声明带句末句号。

演练（6854d4c）中，正文末尾追加的「配图由AI生成」没有句号，
结构检查判 STRUCT_ABRUPT_ENDING（疑似被截断）。本组锁死：
* ARTICLE_CREDIT == 「配图由AI生成。」；
* 追加声明后的正文不再触发 STRUCT_ABRUPT_ENDING；
* 声明仍能被 AI 标识检测命中（标识不因加句号失效）。
"""
from __future__ import annotations

from content_quality import structure_checker
from content_quality.models import ReviewContext
from content_quality.policy_checker import _ai_label_in_text
from ttauto.media.ai_illustration import ARTICLE_CREDIT, append_article_credit
from ttauto.writer import ARTICLE, ContentDraft

_BODY = (
    "中国队在主场比赛中发挥稳定，防守端的压迫让对手很难找到节奏。\n\n"
    "下半场替补球员的表现同样可圈可点，球队整体轮转顺畅。\n\n"
    "接下来球队将前往客场，继续备战后续赛程。"
)


def test_article_credit_ends_with_period():
    assert ARTICLE_CREDIT == "配图由AI生成。"


# D-051 配图项（D-045 方式反转，改名、注释、不删）：
# 原 ``test_credited_body_has_no_abrupt_ending`` 断言会把「配图由AI生成。」追加到正文末尾。
# 现口径：署名放图注，不得追加在正文标准末段之后；无标准末段时失败关闭、不改正文。
def test_credit_not_appended_to_body_d051():
    d = ContentDraft(content_type=ARTICLE, title="中国队主场取胜", body=_BODY,
                     summary="主场取胜。", tags=[], generated_by="llm:test")
    before = d.body
    assert append_article_credit(d) is False
    assert d.body == before
    assert not d.body.endswith("配图由AI生成。")
    assert d.extra.get("ai_illustration_caption") == ARTICLE_CREDIT
    ctx = ReviewContext(content_id="t-p5-credit", content_type=ARTICLE, version=1,
                        draft=d, topic={"title": "中国队主场取胜"}, generation={},
                        assets=(), media_required=False, mode="dry_run",
                        extra={}, now="2026-11-22T04:00:00+08:00")
    res = structure_checker.check(ctx)
    assert "STRUCT_ABRUPT_ENDING" not in {f.code for f in res.findings}


# D-051（D-045 方式）：原 ``test_credit_still_detected_as_ai_label`` 断言配图声明
# 能被旧宽松 ``_ai_label_in_text`` 命中。现不得把配图声明当成显式标识放行。
def test_article_credit_not_canonical_label_d051():
    from content_quality.algorithm_boundary import (
        canonical_ai_label_in_body, explicit_ai_label_ok)
    assert canonical_ai_label_in_body(ARTICLE_CREDIT) == ""
    assert explicit_ai_label_ok("正文。\n\n" + ARTICLE_CREDIT) == ""
    # 宽松子串助手仍可能命中，但不再用于判定
    assert _ai_label_in_text(ARTICLE_CREDIT)
