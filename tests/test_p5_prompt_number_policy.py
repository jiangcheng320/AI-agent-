"""D-045（负责人 2026-11-22 05:40）：写作提示词 A/B 段数字口径与白名单一致。

B 段不得再要求「榜单热度值 / 排名……引用时必须原样照抄」；改为禁止引用平台指标
的具体数字，只能定性描述；热榜标题里的数字不得当作事实引用。
A 段写明：只有已批准来源的正文和标题里的数字可以引用；原文发布日期按完整日期
表达引用。SYSTEM_PROMPT 与提示词其余部分本轮未改，「已知事实」里允许的数字仍须
原样照抄。
"""
from __future__ import annotations

from content_quality import source_registry as sr
from ttauto.writer.service import build_material_sections, build_user_prompt

from _b12_helpers import (
    approved_registry,
    hotspot_topic,
    known_registry,
    news_topic,
)

OLD_B_CLAUSE = "引用时必须原样照抄，不得换算或取整"
A_TITLE_BODY = "只有已批准来源的正文和标题里的数字可以引用"
A_PUBLISH_DATE = "原文发布日期按完整日期表达引用"
B_NO_METRICS = "禁止引用榜单热度值、排名等平台指标的具体数字"
B_QUALITATIVE = "登上热榜"
B_HOT_TITLE = "热榜标题里的数字不得当作事实引用"


def _parts(topic, registry=None):
    ctx = sr.override_registry(registry) if registry is not None else sr.override_registry({})
    with ctx:
        mat = build_material_sections(topic)
        prompt = build_user_prompt(topic, "article")
    return "\n".join(mat.section_a), "\n".join(mat.section_b), prompt


def test_prompt_no_longer_requires_verbatim_copy_of_hot_value_or_rank():
    """锁住：提示词里不再出现热度值或排名「引用时必须原样照抄」的要求。"""
    for topic, reg in (
        (hotspot_topic(), None),
        (news_topic(), approved_registry()),
        (news_topic(), known_registry()),
    ):
        a_text, b_text, prompt = _parts(topic, reg)
        assert OLD_B_CLAUSE not in b_text, b_text
        assert OLD_B_CLAUSE not in prompt
        assert OLD_B_CLAUSE not in a_text


def test_section_b_forbids_platform_metric_digits_and_hot_title_digits():
    _, b_text, prompt = _parts(hotspot_topic())
    assert B_NO_METRICS in b_text
    assert B_QUALITATIVE in b_text
    assert B_HOT_TITLE in b_text
    assert B_NO_METRICS in prompt and B_HOT_TITLE in prompt
    # 旧口径的第一句仍在：热度/排名只说明「这件事在热」
    assert "只说明「这件事在热」" in b_text


def test_section_a_limits_citable_digits_to_approved_title_and_body():
    for topic, reg in (
        (hotspot_topic(), None),
        (news_topic(), approved_registry()),
    ):
        a_text, _, prompt = _parts(topic, reg)
        assert A_TITLE_BODY in a_text
        assert A_PUBLISH_DATE in a_text
        assert A_TITLE_BODY in prompt and A_PUBLISH_DATE in prompt
        # 允许引用的数字仍须原样照抄（本轮未放宽这条）
        assert "数字必须原样照抄" in a_text


def test_approved_number_verbatim_rule_in_system_prompt_unchanged():
    """SYSTEM_PROMPT 2.1 仍要求对「已知事实」里允许的数字原样照抄，本轮未改。"""
    from ttauto.writer.service import SYSTEM_PROMPT

    assert "必须**原样照抄**" in SYSTEM_PROMPT
    assert "1300万" in SYSTEM_PROMPT
    # 系统提示未引入本轮 B 段的新禁令（口径写在 A/B 段，SYSTEM 其余不动）
    assert B_NO_METRICS not in SYSTEM_PROMPT
    assert OLD_B_CLAUSE not in SYSTEM_PROMPT
