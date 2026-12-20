"""D-061：配图提示词按规则库题材类别确定性选择；无类别失败关闭；不再用体育场馆兜底。

全部断网、打桩（FakeGen），不调用真实生图。
"""
from __future__ import annotations

import inspect
import json

import pytest

from content_quality import topic_qualification as tq
from ttauto.media import ai_illustration as ai
from ttauto.media.ai_illustration import (
    AI_ILLUST_CATEGORY_RESTRICTED,
    AI_ILLUST_NO_CATEGORY,
    PROMPT_RULE_VERSION,
    IllustrationService,
    build_evidence,
    build_safe_prompt,
    check_prompt_policy,
    select_prompt,
)
from ttauto.writer import ARTICLE, ContentDraft

from test_article_art_priority import FakeGen

# addc8073（d062p 演练，VISION_OFF_TOPIC）的稿件内容摘录：原标题/生成标题/摘要开头
ADDC_TOPIC = {
    "title": "行进中国丨中餐里的“陕西味儿”",
    "news": {"title": "行进中国丨中餐里的“陕西味儿”",
             "content": "中餐列入人类非物质文化遗产代表作名录后，陕西美食受到关注，牛羊肉泡馍、灌汤包子。"},
}
ADDC_TITLE = "世界级名片里的陕西烟火：一碗泡馍，一脉匠心"
ADDC_SUMMARY = "中餐列入人类非物质文化遗产代表作名录后，陕西三项饮食技艺随这张世界级名片受到关注。"

#: D-061 前的兜底场景文字（已删除），任何提示词都不得再出现
OLD_VENUE = "一座抽象、空旷的体育场馆或户外场地"

#: 每条提示词都必须带上的显式约束（锁死）
REQUIRED_EXCLUSIONS = (
    "不要出现任何人物", "真实人物", "真实运动员", "可识别人物面孔", "队徽", "赛事商标",
    "品牌 logo", "店铺招牌", "可辨认的真实地标建筑或新闻现场", "任何文字、字母或数字",
    "非写实、非摄影、非照片", "「AI生成」显式标识",
)


def _all_scene_rows():
    for cat, rows in ai._CATEGORY_SCENES.items():
        for key, triggers, scene in rows:
            yield cat, key, triggers, scene


# ---------- 正例：addc8073 ----------

def test_addc8073_content_selects_lifestyle_food_not_venue():
    sel = select_prompt(ADDC_TOPIC, ADDC_TITLE, ADDC_SUMMARY)
    assert sel.ok is True
    assert sel.category == tq.CAT_LIFESTYLE
    assert sel.scene_key == "food"
    assert "美食" in sel.hits
    for banned in (OLD_VENUE, "体育", "场馆", "球场", "雪道", "运动"):
        assert banned not in sel.prompt.split("\n")[0]
    for leak in ("陕西", "泡馍", "中餐", "行进中国", "非物质文化遗产"):
        assert leak not in sel.prompt
    verdict = check_prompt_policy(ADDC_TOPIC, title=ADDC_TITLE, summary=ADDC_SUMMARY)
    assert verdict.ok is True and verdict.safe_prompt == sel.prompt


def test_addc8073_category_matches_gate_topic_qualification():
    gate = tq.classify_collected(ADDC_TOPIC)
    sel = select_prompt(ADDC_TOPIC, ADDC_TITLE, ADDC_SUMMARY)
    assert gate.category == sel.category == tq.CAT_LIFESTYLE


# ---------- 正例：体育稿仍选对应体育项 ----------

@pytest.mark.parametrize("title,key", [
    ("网球公开赛决赛", "tennis"),
    ("滑雪大跳台世界杯北京站：中国队3人晋级决赛", "snow"),
    ("中超联赛第30轮进球集锦", "football"),
    ("cba常规赛球队排名", "basketball"),
    ("国乒世锦赛夺冠", "table_tennis"),
    ("羽毛球公开赛半决赛", "badminton"),
    ("排球联赛决赛", "volleyball"),
    ("城市马拉松赛事报名", "running"),
    ("游泳比赛决赛", "swimming"),
    ("体育总局发布全民健身赛事日历", "generic"),
])
def test_sports_titles_choose_matching_sports_scene(title, key):
    sel = select_prompt({"title": title})
    assert sel.ok is True, sel.reason
    assert sel.category == tq.CAT_SPORTS
    assert sel.scene_key == key
    assert OLD_VENUE not in sel.prompt


@pytest.mark.parametrize("cat,key,triggers,scene", list(_all_scene_rows()))
def test_every_scene_row_reachable_by_its_first_trigger(cat, key, triggers, scene):
    # 用该组第一个触发词 + 同类别的通用规则词，保证类别判定落在 cat
    anchor = {"sports": "赛事", "lifestyle": "生活", "entertainment": "娱乐"}[cat]
    sel = select_prompt({"title": f"{triggers[0]}{anchor}"})
    assert sel.ok is True and sel.category == cat and sel.scene_key == key
    assert f"画面：{scene}。" in sel.prompt


@pytest.mark.parametrize("cat,anchor", [("sports", "赛事"), ("lifestyle", "生活"), ("entertainment", "娱乐")])
def test_category_without_group_hit_uses_category_generic_scene(cat, anchor):
    sel = select_prompt({"title": f"今日{anchor}要闻"})
    assert sel.ok is True and sel.category == cat and sel.scene_key == "generic"
    assert ai._CATEGORY_GENERIC_SCENE[cat] in sel.prompt


# ---------- 选择规则：确定性、优先级、平局 ----------

def test_selection_is_deterministic():
    a = [select_prompt(ADDC_TOPIC, ADDC_TITLE, ADDC_SUMMARY).to_dict() for _ in range(5)]
    assert all(x == a[0] for x in a)
    p = {build_safe_prompt(ADDC_TOPIC, ADDC_TITLE, ADDC_SUMMARY) for _ in range(5)}
    assert len(p) == 1


def test_tie_goes_to_table_order():
    # 网球、足球各命中 1 个不同触发词 → 表中靠前的 tennis
    assert select_prompt({"title": "网球与足球赛事"}).scene_key == "tennis"
    assert select_prompt({"title": "足球与网球赛事"}).scene_key == "tennis"


def test_more_distinct_hits_wins_over_table_order():
    # 足球命中 足球+中超（2）> 网球（1）
    assert select_prompt({"title": "网球之外，中超足球赛事"}).scene_key == "football"
    # 同一触发词重复出现只算 1 次：足球×3 计 1 < 冬奥+冰雪 计 2
    assert select_prompt({"title": "足球足球足球，冬奥冰雪赛事"}).scene_key == "snow"


def test_restricted_category_has_priority_and_fails_closed():
    sel = select_prompt({"title": "国务院发布足球赛事产业政策"})
    assert sel.ok is False
    assert sel.category in tq.RESTRICTED
    assert sel.code == AI_ILLUST_CATEGORY_RESTRICTED
    assert sel.prompt == ""
    v = check_prompt_policy({"title": "国务院发布足球赛事产业政策"})
    assert v.ok is False and v.code == AI_ILLUST_CATEGORY_RESTRICTED and v.safe_prompt == ""


def test_sports_before_lifestyle_per_rule_library_order():
    sel = select_prompt({"title": "足球赛事后的美食探店"})
    assert sel.category == tq.CAT_SPORTS and sel.scene_key == "football"


def test_scene_triggers_never_decide_category():
    for title in ("ski tennis", "滑雪", "雪上项目", "冰雪"):
        sel = select_prompt({"title": title})
        assert sel.ok is False and sel.code == AI_ILLUST_NO_CATEGORY, title


# ---------- 反例：无类别失败关闭 ----------

@pytest.mark.parametrize("topic", [
    {"title": "某地今日天气晴"}, {"title": ""}, {}, None, "字符串主题",
])
def test_no_category_fails_closed_with_code(topic):
    sel = select_prompt(topic)
    assert sel.ok is False and sel.code == AI_ILLUST_NO_CATEGORY and sel.prompt == ""
    assert build_safe_prompt(topic) == ""
    v = check_prompt_policy(topic)
    assert v.ok is False and v.code == AI_ILLUST_NO_CATEGORY and v.safe_prompt == ""


def test_no_category_ensure_for_topic_never_calls_generator(media_service):
    gen = FakeGen()
    draft = ContentDraft(ARTICLE, title="某地今日天气晴", body="正文。\n\n本文由AI生成。")
    out = IllustrationService(gen).ensure_for_topic(media_service, {"title": "某地今日天气晴"},
                                                    draft=draft, bind_id="t-d061-none")
    assert out.ok is False and out.code == AI_ILLUST_NO_CATEGORY
    assert gen.calls == 0


def test_portrait_refusal_still_checked_before_category():
    v = check_prompt_policy({"title": "某地今日天气晴"}, extra_prompt="请画真人肖像")
    assert v.ok is False and v.code == ai.AI_ILLUST_PORTRAIT_REFUSED
    v2 = check_prompt_policy({"title": "某地今日天气晴"}, extra_prompt="要现场实拍")
    assert v2.ok is False and v2.code == ai.AI_ILLUST_NEWS_SCENE_REFUSED
    # 有类别时肖像/现场要求仍然拒绝（类别不放宽既有拒绝）
    v3 = check_prompt_policy(ADDC_TOPIC, title=ADDC_TITLE, extra_prompt="请画真人肖像")
    assert v3.ok is False and v3.code == ai.AI_ILLUST_PORTRAIT_REFUSED


def test_venue_fallback_removed_from_module():
    src = inspect.getsource(ai)
    assert OLD_VENUE not in src
    assert not hasattr(ai, "_generic_scene")


# ---------- 显式约束锁死 ----------

@pytest.mark.parametrize("cat,key,triggers,scene", list(_all_scene_rows()))
def test_every_prompt_carries_exclusions_and_scene_has_no_forbidden_subject(cat, key, triggers, scene):
    anchor = {"sports": "赛事", "lifestyle": "生活", "entertainment": "娱乐"}[cat]
    p = select_prompt({"title": f"{triggers[0]}{anchor}"}).prompt
    assert p.endswith(ai._PROMPT_EXCLUSION)
    for word in REQUIRED_EXCLUSIONS:
        assert word in p, word
    for bad in ("运动员", "明星", "球星", "logo", "商标", "招牌字", "标语", "文字", "新闻现场", "照片"):
        assert bad not in scene, (key, bad)


def test_generic_scenes_carry_exclusions_too():
    for cat, anchor in (("sports", "赛事"), ("lifestyle", "生活"), ("entertainment", "娱乐")):
        p = select_prompt({"title": anchor}).prompt
        for word in REQUIRED_EXCLUSIONS:
            assert word in p


def test_raw_text_never_enters_prompt():
    p = build_safe_prompt({"title": "郑钦文网球公开赛决赛", "news": {"content": "某某餐厅老板张三"}},
                          title="郑钦文晋级", summary="李娜")
    for leak in ("郑钦文", "李娜", "张三", "某某餐厅"):
        assert leak not in p


# ---------- 来源：只用规则库类别和词表，不自创 ----------

def test_categories_are_rule_library_allowed_categories():
    assert set(ai._CATEGORY_SCENES) == set(tq.ALLOWED)
    assert set(ai._CATEGORY_GENERIC_SCENE) == set(tq.ALLOWED)


def test_triggers_come_from_rule_library_except_legacy_scene_keywords():
    legacy = {"网球", "tennis", "滑雪", "雪道", "雪上", "冬奥", "冰雪", "ski"}
    terms = {cat: set(t) for cat, t in tq._ALLOWED_TERMS}
    for cat, key, triggers, _ in _all_scene_rows():
        for t in triggers:
            assert t in terms[cat] or t in legacy, (cat, key, t)


# ---------- 来源记录：类别写进 payload.generation_source；证明格式不变 ----------

def test_provenance_records_category_and_evidence_format_unchanged(media_service):
    gen = FakeGen()
    draft = ContentDraft(ARTICLE, title=ADDC_TITLE, body="正文。\n\n本文由AI生成。", summary=ADDC_SUMMARY)
    out = IllustrationService(gen).ensure_for_topic(media_service, ADDC_TOPIC, draft=draft, bind_id="t-d061-prov")
    assert out.ok is True, out.reason
    assert gen.calls == 1
    prov = out.provenance
    assert prov["prompt_category"] == "lifestyle"
    assert prov["prompt_scene"] == "food"
    assert prov["prompt_rule_version"] == PROMPT_RULE_VERSION
    assert prov["prompt"] == select_prompt(ADDC_TOPIC, ADDC_TITLE, ADDC_SUMMARY).prompt
    rec = media_service.registry.get(out.asset_id) if hasattr(media_service, "registry") else out.record
    gs = (getattr(rec, "payload", {}) or {}).get("generation_source") or {}
    assert gs.get("prompt_category") == "lifestyle" and gs.get("prompt_scene") == "food"
    ev = build_evidence(prov)
    assert ev == (
        "本系统原创 AI 配图（自有来源，非转载）。"
        f"模型={prov['model']}；生成时间={prov['generated_at']}；"
        f"政策版本={ai.POLICY_VERSION}；提示词哈希={prov['prompt_sha256']}。"
        "已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"
    )
    for k in ("类别", "category", "lifestyle", "food", PROMPT_RULE_VERSION):
        assert k not in ev
    assert json.dumps(prov, ensure_ascii=False)
