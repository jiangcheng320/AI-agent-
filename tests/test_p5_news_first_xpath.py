"""端到端演练修复 D：正文 XPath 按配置顺序取第一条命中，不取最长。

演练（6854d4c）中，chinanews 详情页的外层 div.content 同时包住正文 left_zw
与「相关推荐」标题列表；旧逻辑取最长节点，选中外层，推荐标题里的「500元」
进了 allowed_numbers（事实白名单）。本组锁死：
* 配置顺序第一条（left_zw）命中即采用，extractor 标明 left_zw；
* 「相关推荐」里的数字不进入正文，也不进入事实白名单；
* 正文自身的数字照常可用；第一条不命中时仍回落到下一条。
"""
from __future__ import annotations

from content_quality.fact_checker import allowed_numbers
from ttauto.collector.news import CONTENT_OK, NewsSourceConfig, extract_article

LEFT_ZW = "//div[contains(@class,'left_zw')]"
CONTENT = "//div[contains(@class,'content')]"

_ARTICLE_PARAS = (
    "中新网11月21日电 男篮世界杯亚洲区预选赛当晚继续进行，中国队在主场迎战对手。",
    "比赛开始后中国队迅速进入状态，凭借积极的防守和快速反击，首节就建立了领先优势。",
    "下半场对手一度追近比分，但中国队顶住压力，最终以87比74取得胜利，拿下宝贵积分。",
    "赛后主教练表示，球队还有很多需要改进的地方，将认真总结，备战下一阶段比赛。(完)",
)
_RECOMMEND = (
    "体育新闻精选：某地马拉松报名费上调至500元引发跑友热议讨论",
    "体育新闻精选：一年一度的冬季项目联赛将在下月正式拉开帷幕",
)


def _html():
    article = "".join(f"<p>{p}</p>" for p in _ARTICLE_PARAS)
    rec = "".join(f"<p>{p}</p>" for p in _RECOMMEND)
    return (
        "<html><head><title>中国男篮主场取胜-中新网</title></head><body>"
        "<div class=\"content\" id=\"cont_1_1_2\">"
        f"<div class=\"left_zw\">{article}</div>"
        f"<div class=\"adEditor\"><div class=\"xgtj\">相关推荐{rec}</div></div>"
        "</div></body></html>"
    )


def _src(xpath=(LEFT_ZW, CONTENT)) -> NewsSourceConfig:
    return NewsSourceConfig(
        name="chinanews_sports", adapter="news_rss",
        url="https://www.chinanews.com.cn/rss/sports.xml", enabled=True,
        source_name="中国新闻网", domains=("chinanews.com.cn",),
        content_xpath=xpath, published_at_source="rss_pubdate",
    )


def test_first_configured_xpath_wins_over_longer_outer_container():
    res = extract_article(_html(), source=_src(), min_length=60)
    assert res.extractor == f"xpath:{LEFT_ZW}"
    assert res.content_status == CONTENT_OK
    assert res.content.rstrip().endswith("(完)")
    assert "相关推荐" not in res.content
    assert "体育新闻精选" not in res.content


def test_recommendation_numbers_not_in_fact_whitelist():
    res = extract_article(_html(), source=_src(), min_length=60)
    nums = allowed_numbers(res.content)
    assert "500" not in nums
    assert "87" in nums and "74" in nums


def test_falls_back_to_next_xpath_when_first_misses():
    res = extract_article(_html(), source=_src(("//div[@id='nope']", LEFT_ZW, CONTENT)),
                          min_length=60)
    assert res.extractor == f"xpath:{LEFT_ZW}"
    assert "500" not in allowed_numbers(res.content)
