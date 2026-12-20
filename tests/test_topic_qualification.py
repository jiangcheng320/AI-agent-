"""选题资质闸门：不申请新闻许可，失败关闭。"""
from content_quality.topic_qualification import (
    CAT_ECONOMY,
    CAT_FINANCE,
    CAT_HEALTH,
    CAT_LIFESTYLE,
    CAT_POLITICS,
    CAT_SPORTS,
    CAT_UNKNOWN,
    TOPIC_QUAL_ECONOMY,
    TOPIC_QUAL_FINANCE,
    TOPIC_QUAL_HEALTH,
    TOPIC_QUAL_POLITICS,
    TOPIC_QUAL_UNPARSABLE,
    classify,
    evaluate,
    gate_checks_for_task,
)


def test_politics_blocked():
    v = classify({"title": "中央政治局召开会议研究相关工作"})
    assert v.category == CAT_POLITICS
    assert v.eligible_for_real_publish is False
    assert v.code == TOPIC_QUAL_POLITICS


def test_harvest_progress_is_economy_blocked():
    """用户拍板明确把「秋收进度」这类经济内容列入不得自动真实发布。"""
    v = classify({"title": "各地秋收进度汇总"})
    assert v.category == CAT_ECONOMY
    assert v.eligible_for_real_publish is False
    assert v.code == TOPIC_QUAL_ECONOMY


def test_health_blocked_without_qualification():
    v = classify({"title": "冬季养生偏方和疾病治疗注意"})
    assert v.category == CAT_HEALTH
    assert v.eligible_for_real_publish is False
    assert v.code == TOPIC_QUAL_HEALTH


def test_finance_blocked_without_qualification():
    v = classify({"title": "基金定投和股票推荐策略"})
    assert v.category == CAT_FINANCE
    assert v.eligible_for_real_publish is False
    assert v.code == TOPIC_QUAL_FINANCE


def test_sports_allowed():
    v = classify({"title": "欧冠决赛比分与进球回放"})
    assert v.category == CAT_SPORTS
    assert v.eligible_for_real_publish is True
    assert v.code == ""


def test_lifestyle_allowed():
    v = classify({"title": "周末家常菜食谱"})
    assert v.category == CAT_LIFESTYLE
    assert v.eligible_for_real_publish is True


def test_restricted_wins_over_allowed():
    v = classify({"title": "体育产业政策与财政支出讨论"})
    assert v.category == CAT_ECONOMY
    assert v.eligible_for_real_publish is False


def test_unknown_fail_closed_for_real_publish_only():
    v = classify({"title": "热点甲"})
    assert v.category == CAT_UNKNOWN
    assert v.eligible_for_real_publish is False
    assert v.code == TOPIC_QUAL_UNPARSABLE
    dry = evaluate({"title": "热点甲"}, publish_mode=False)
    assert dry.category == CAT_UNKNOWN
    # dry_run 也标记为不可真实发布，但不额外改码
    assert dry.eligible_for_real_publish is False
    pub = evaluate({"title": "热点甲"}, publish_mode=True)
    assert pub.eligible_for_real_publish is False
    assert pub.code == TOPIC_QUAL_UNPARSABLE


def test_empty_is_unparsable_fail_closed():
    v = classify({"title": ""})
    assert v.code == TOPIC_QUAL_UNPARSABLE
    assert v.eligible_for_real_publish is False


class _Task:
    def __init__(self, title, body=""):
        self.payload = {"content": {"title": title, "body": body}, "topic": {"title": title}}
        self.title = title


def test_gate_checks_block_politics_for_publish():
    checks = gate_checks_for_task(_Task("中央政治局召开会议"), publish_mode=True)
    assert checks[0]["ok"] is False
    assert checks[0]["code"] == TOPIC_QUAL_POLITICS


def test_gate_checks_allow_sports_for_publish():
    checks = gate_checks_for_task(_Task("欧冠决赛比分"), publish_mode=True)
    assert checks[0]["ok"] is True
    assert checks[0]["category"] == CAT_SPORTS

def test_table_tennis_champion_title_is_sports():
    """既有放行夹具用的真实体育标题，必须判为允许类，不得误关。"""
    v = classify({"title": "王曼昱横扫佐藤瞳夺冠"})
    assert v.category == CAT_SPORTS
    assert v.eligible_for_real_publish is True


def test_gate_ignores_model_tags_without_collected_sports_text():
    """负责人拍板（P5-A）：模型写的标签不得把类别翻成允许类。

    原用例断言模型标签 ["国乒"] 能让任务判为 sports 并放行；按 A 策略
    （资质只看标题与采集原文）反转：采集标题无体育词时，仅凭模型标签
    不得判 sports，也不得放行。
    """
    class T:
        payload = {
            "content": {
                "title": "王曼昱以明显优势取胜",
                "body": "整场节奏在握。",
                "tags": ["国乒"],
            }
        }
        title = "王曼昱以明显优势取胜"
    checks = gate_checks_for_task(T(), publish_mode=True)
    assert checks[0]["ok"] is False
    assert checks[0]["category"] != CAT_SPORTS


def test_gate_collected_title_with_sports_word_is_sports():
    """正向对照：采集标题含体育词时仍判 sports 并放行（不因 A 误关）。"""
    class T:
        payload = {
            "content": {
                "title": "王曼昱以明显优势取胜",
                "body": "整场节奏在握。",
                "tags": [],
            }
        }
        title = "王曼昱横扫佐藤瞳夺冠"
    checks = gate_checks_for_task(T(), publish_mode=True)
    assert checks[0]["ok"] is True
    assert checks[0]["category"] == CAT_SPORTS
