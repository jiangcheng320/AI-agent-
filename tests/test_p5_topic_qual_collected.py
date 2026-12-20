"""端到端演练修复 A：选题资质只看标题和采集原文，不采信模型标签（合规优先）。

演练（6854d4c）中，生活频道偏健康标题因模型写了「生活」标签被判成 lifestyle 放行。
本组锁死：
* 生活频道 4 条偏健康标题必须判为 health 并拦下（放行闸门、选题阶段、规则库三处）；
* 模型生成稿（payload.content，含 tags）不得把类别翻成允许类；
* 体育原文里出现「领导人」覆盖为 politics（宁严勿松，本轮不放宽）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from content_quality.hot_selector import screen_topic
from content_quality.ruleset import CAT_HEALTH as RS_HEALTH
from content_quality.ruleset import default_ruleset
from content_quality.topic_qualification import (
    CAT_HEALTH,
    CAT_POLITICS,
    CAT_UNKNOWN,
    TOPIC_QUAL_HEALTH,
    TOPIC_QUAL_POLITICS,
    gate_checks_for_task,
)

#: 演练中 chinanews_life 采到的 4 条偏健康标题（原文标题，夹具只取标题）。
LIFE_HEALTH_TITLES = (
    "研究表明：常喝咖啡痛风风险可降低",
    "干发帽包头超5分钟，掉发量增3倍？医生解读",
    "毒性极强！只吃一口，呼吸困难送医急救……",
    "保温杯里的“口红印”会引发感染？医生提醒",
)

_NEUTRAL_BODY = "记者近日走访了解到，相关话题在网上引发讨论。"


class _Task:
    """队列任务替身：模型生成稿写「生活」标签，采集原文为中性文字。"""

    def __init__(self, title, *, news_content=_NEUTRAL_BODY, tags=("生活",),
                 model_body="本文介绍一些生活小常识。"):
        self.task_id = "t-p5-qual"
        self.title = title
        self.payload = {
            "title": title,
            "news": {"title": title, "content": news_content},
            "content": {"title": "生活小贴士", "body": model_body,
                        "summary": "生活", "tags": list(tags)},
            "topic": {"title": title, "tags": list(tags), "category": "生活"},
        }


@pytest.mark.parametrize("title", LIFE_HEALTH_TITLES)
def test_life_health_titles_blocked_at_release_gate(title):
    checks = gate_checks_for_task(_Task(title), publish_mode=True)
    assert checks[0]["ok"] is False
    assert checks[0]["category"] == CAT_HEALTH
    assert checks[0]["code"] == TOPIC_QUAL_HEALTH


@pytest.mark.parametrize("title", LIFE_HEALTH_TITLES)
def test_life_health_titles_blocked_at_topic_selection(title):
    now = datetime(2026, 11, 22, 3, 40, tzinfo=timezone(timedelta(hours=8)))
    topic = {"task_id": "t-p5-qual", "title": title, "source": "chinanews_life",
             "collected_at": "2026-11-22T03:29:36+08:00", "extra": {},
             "news": {"title": title, "content": _NEUTRAL_BODY}}
    ok, res = screen_topic(topic, now=now)
    assert ok is False
    codes = {f.code for f in res.findings}
    assert TOPIC_QUAL_HEALTH in codes
    assert res.data["topic_qualification"]["category"] == CAT_HEALTH
    assert res.data["topic_qualification_blocked"] is True


@pytest.mark.parametrize("title", LIFE_HEALTH_TITLES)
def test_life_health_titles_hit_ruleset_health(title):
    hits = default_ruleset().high_risk_hits(title)
    assert any(h.rule.category == RS_HEALTH and h.rule.rule_id in ("HEALTH-001", "HEALTH-002")
               for h in hits), [(h.rule.rule_id, h.keyword) for h in hits]


def test_model_tags_do_not_flip_category():
    """标题与采集原文都判不出类别时，模型写的「生活」标签不得把它翻成允许类。"""
    checks = gate_checks_for_task(_Task("热点甲"), publish_mode=True)
    assert checks[0]["ok"] is False
    assert checks[0]["category"] == CAT_UNKNOWN
    assert checks[0].get("basis") == "title+collected_source"


def test_collected_source_body_is_read():
    """采集原文里的健康信号必须参与判定（标题中性）。"""
    t = _Task("近期一则消息引发关注", news_content="医生提醒，出现相关症状应及时就医。")
    checks = gate_checks_for_task(t, publish_mode=True)
    assert checks[0]["ok"] is False
    assert checks[0]["category"] == CAT_HEALTH


def test_sports_source_with_leader_word_stays_politics():
    """宁严勿松：体育原文出现「领导人」仍判 politics，本轮不放宽。"""
    t = _Task("中俄青少年选手以冰球为媒促交流",
              news_content="两国领导人此前曾就青少年体育交流达成共识，冰球联赛赛事火热。",
              tags=("体育",))
    from content_quality.topic_qualification import classify_collected
    v = classify_collected(task=t)
    assert v.category == CAT_POLITICS
    assert v.code == TOPIC_QUAL_POLITICS
    checks = gate_checks_for_task(t, publish_mode=True)
    assert checks[0]["ok"] is False
