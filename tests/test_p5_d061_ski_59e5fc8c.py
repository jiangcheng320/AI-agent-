"""D-061 补充：d062p 文章 59e5fc8c（滑雪大跳台世界杯北京站）在 D-061 代码下归 sports/snow（雪道场景）。

夹具为内联最小摘录（标题 + 采集原文首段，来自 d062p 库副本），断网、生图打桩。
"""
from __future__ import annotations

from content_quality import topic_qualification as tq
from ttauto.media import ai_illustration as ai
from ttauto.media.ai_illustration import IllustrationService, check_prompt_policy, select_prompt
from ttauto.writer import ARTICLE, ContentDraft

from test_article_art_priority import FakeGen

SKI_TITLE = "滑雪大跳台世界杯北京站：中国队刘梦婷等3人晋级决赛"
SKI_TOPIC = {
    "title": SKI_TITLE,
    "news": {
        "title": SKI_TITLE,
        "content": ("中新社北京12月3日电 (刘梦青)2026-2027赛季国际雪联单板及自由式滑雪大跳台世界杯北京站3日在首钢滑雪大跳台开赛。"
                    "自由式滑雪大跳台女子组预赛中，中国队选手刘梦婷以总分172分拿下第一名，张家颖、程家慧分列第四、第十位，三人携手晋级决赛。"),
    },
    "extra": {"source_name": "中国新闻网·体育"},
}
SNOW_SCENE = "一条空旷的雪山雪道与远山，现场没有任何人物"


def test_59e5fc8c_selects_sports_snow_scene():
    sel = select_prompt(SKI_TOPIC)
    assert sel.ok is True
    assert sel.category == tq.CAT_SPORTS
    assert sel.scene_key == "snow"
    assert "决赛" in sel.hits
    assert sel.prompt == ("为新闻评述文章绘制一幅平面信息示意图。"
                          f"画面：{SNOW_SCENE}。\n" + ai._PROMPT_EXCLUSION)
    for leak in ("刘梦婷", "张家颖", "程家慧", "首钢", "北京", "中新社"):
        assert leak not in sel.prompt
    assert check_prompt_policy(SKI_TOPIC).safe_prompt == sel.prompt


def test_59e5fc8c_title_only_also_snow():
    sel = select_prompt({"title": SKI_TITLE})
    assert sel.ok and sel.category == tq.CAT_SPORTS and sel.scene_key == "snow"


def test_59e5fc8c_provenance_records_snow(media_service):
    gen = FakeGen()
    draft = ContentDraft(ARTICLE, title=SKI_TITLE, body="正文。\n\n本文由AI生成。")
    out = IllustrationService(gen).ensure_for_topic(media_service, SKI_TOPIC, draft=draft, bind_id="t-d061-ski")
    assert out.ok is True, out.reason
    assert gen.calls == 1
    assert out.provenance["prompt_category"] == "sports"
    assert out.provenance["prompt_scene"] == "snow"
    assert SNOW_SCENE in out.provenance["prompt"]
