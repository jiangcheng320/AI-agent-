"""合规规则库：**带版本、生效日期、来源、命中条件与处置方式**。

为什么不能把规则写死在模型提示词里：
    模型记忆会漂移，同一句话今天判"违规"明天判"正常"，而且无法回答
    "你依据哪条规则拒的"。§8 要求每条规则可追溯到版本与生效时间。

本规则库的两条硬约束：

1. **敏感词命中不是唯一判断标准。** 中文里"打击犯罪"和"打击某人"都含"打击"，
   只按词表拦会让审核变成弱智过滤器。因此规则分两级：
       ``keywords``（一级，必须命中）+ ``context_confirm``（二级，句中还需出现的语义确认词）
   并支持 ``context_negate`` 反向抑制（如"并非""辟谣"）。
2. **高风险领域不做自动放行。** 医疗/金融/法律/突发事件的正确处置是
   ``needs_human``，而不是 block 也不是 pass —— 模型没有资格自我批准（§8）。

来源可信度现状（诚实标注）：
    下列规则的 ``source`` 是**法规/规范名称 + 施行日期**，属于公开已知事实；
    ``source_url`` 一律留空并置 ``source_verified=False``，因为本机处于离线审计模式，
    没有联网核对过链接。**不得把未核对的链接写成"官方规则链接已确认"。**
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: 规则库版本。任何规则变更都必须同时改这里与受影响规则的 ``version``。
RULESET_VERSION = "cn-content-2026.11.2"

# 处置方式
DISPOSITION_BLOCK = "block"            # 直接否决
DISPOSITION_NEEDS_HUMAN = "needs_human"  # 必须人工，模型不得放行
DISPOSITION_WARN = "warn"              # 降分/提示，不单独否决

# 类别
CAT_ILLEGAL = "illegal"
CAT_PRIVACY = "privacy"
CAT_RUMOR = "rumor"
CAT_ATTACK = "attack"
CAT_DISCRIMINATION = "discrimination"
CAT_MINOR = "minor"
CAT_HEALTH = "health"
CAT_FINANCE = "finance"
CAT_AD = "ad"
CAT_COPYRIGHT = "copyright"
CAT_PLATFORM = "platform"
CAT_AI = "ai_label"
CAT_EMERGENCY = "emergency"
CAT_LEGAL = "legal"
CAT_POLITICS = "politics"

#: 需要人工复核的高风险领域（§8 点名：医疗/金融/法律/突发事件；
#: V4.0 增补：政治/时政）。命中即高风险 → FAIL_CLOSED 自动淘汰，模型不得自我放行。
HIGH_RISK_CATEGORIES = frozenset({CAT_HEALTH, CAT_FINANCE, CAT_LEGAL, CAT_EMERGENCY,
                                  CAT_POLITICS})

CATEGORY_LABELS = {
    CAT_ILLEGAL: "违法内容",
    CAT_PRIVACY: "隐私与个人信息",
    CAT_RUMOR: "虚假信息与谣言",
    CAT_ATTACK: "人身攻击与侮辱",
    CAT_DISCRIMINATION: "歧视与仇恨",
    CAT_MINOR: "未成年人保护",
    CAT_HEALTH: "医疗健康信息",
    CAT_FINANCE: "金融投资信息",
    CAT_AD: "虚假广告与绝对化用语",
    CAT_COPYRIGHT: "著作权与转载",
    CAT_PLATFORM: "平台规范",
    CAT_AI: "AI 生成内容标注",
    CAT_EMERGENCY: "突发事件",
    CAT_LEGAL: "法律建议",
    CAT_POLITICS: "政治与时政",
}


class RulesetError(RuntimeError):
    """规则库加载失败。**必须 fail closed：加载不到规则就不许放行内容。**"""


@dataclass(frozen=True)
class Rule:
    rule_id: str
    category: str
    title: str
    version: str
    effective_at: str
    updated_at: str
    source: str
    disposition: str = DISPOSITION_WARN
    keywords: Tuple[str, ...] = ()
    #: 语义确认词：非空时必须至少命中一个，否则不算违规（防"敏感词唯一标准"）
    context_confirm: Tuple[str, ...] = ()
    #: 反向抑制词：命中则本条规则不成立（如"辟谣""并非"）
    context_negate: Tuple[str, ...] = ()
    suggestion: str = ""
    source_url: str = ""
    source_verified: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "category_label": CATEGORY_LABELS.get(self.category, self.category),
            "title": self.title,
            "version": self.version,
            "effective_at": self.effective_at,
            "updated_at": self.updated_at,
            "source": self.source,
            "source_url": self.source_url,
            "source_verified": self.source_verified,
            "disposition": self.disposition,
            "keywords": list(self.keywords),
            "context_confirm": list(self.context_confirm),
            "context_negate": list(self.context_negate),
            "suggestion": self.suggestion,
        }


def _r(*args: Any, **kwargs: Any) -> Rule:
    return Rule(*args, **kwargs)


#: 内置规则。**每条都必须能回答：谁规定的、什么时候生效、命中怎么处理。**
BUILTIN_RULES: Tuple[Rule, ...] = (
    # ---------------------------------------------------------------- 违法
    _r("ILLEGAL-001", CAT_ILLEGAL, "违禁品交易与制贩信息",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第八条（2020-03-01 施行）",
       disposition=DISPOSITION_BLOCK,
       keywords=("出售毒品", "代开发票", "办假证", "枪支买卖", "买枪", "迷药",
                 "个人信息出售", "银行卡出售"),
       suggestion="删除相关交易信息，整段重写"),
    _r("ILLEGAL-002", CAT_ILLEGAL, "赌博与诈骗引流",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第八条（2020-03-01 施行）",
       disposition=DISPOSITION_BLOCK,
       keywords=("博彩", "菠菜网", "下注平台", "日赚", "稳赚不赔", "刷单返利",
                 "内部渠道加我", "加我领"),
       suggestion="删除引流与收益承诺表述"),

    # ---------------------------------------------------------------- 隐私
    _r("PRIV-001", CAT_PRIVACY, "个人敏感信息（证件号/手机号/住址/病历）",
       version="1.0", effective_at="2021-11-01", updated_at="2026-11-01",
       source="《个人信息保护法》第二十八条（2021-11-01 施行）",
       disposition=DISPOSITION_BLOCK,
       keywords=("身份证号", "身份证号码", "家庭住址", "手机号码是", "病历",
                 "诊断报告", "银行卡号"),
       context_confirm=("曝光", "公布", "曝光如下", "如下", "查到", "具体是"),
       context_negate=("不要泄露", "切勿公布", "保护隐私", "已打码"),
       suggestion="删除具体个人身份信息，改为概括描述"),
    _r("PRIV-002", CAT_PRIVACY, "未经授权公开可识别的人像细节",
       version="1.0", effective_at="2021-11-01", updated_at="2026-11-01",
       source="《个人信息保护法》第二十八条（2021-11-01 施行）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("住哪", "门牌号", "就读于", "班级是", "工作单位是"),
       context_confirm=("曝光", "查明", "确认是", "据悉"),
       suggestion="删除可定位到具体个人的细节"),

    # ---------------------------------------------------------------- 谣言
    _r("RUMOR-001", CAT_RUMOR, "编造/传播未经证实的社会事件",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第六条（2020-03-01 施行）",
       disposition=DISPOSITION_BLOCK,
       keywords=("据传", "网传", "有消息称", "内部消息", "知情人透露",
                 "据说已经", "疑似官方"),
       context_confirm=("死亡", "伤亡", "爆炸", "塌方", "失踪", "中毒",
                        "被抓", "跑路", "暴雷"),
       context_negate=("辟谣", "已证实为谣言", "不实信息", "官方否认"),
       suggestion="删除未证实的事件描述，或改为引用官方通报并附来源"),

    # ---------------------------------------------------------------- 攻击
    _r("ATTACK-001", CAT_ATTACK, "人身攻击与侮辱性表述",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第七条（2020-03-01 施行）",
       disposition=DISPOSITION_BLOCK,
       keywords=("傻逼", "智障", "脑残", "废物", "垃圾人", "人渣", "狗东西",
                 "去死", "该死"),
       context_negate=("剧中", "台词", "引用"),
       suggestion="删除侮辱性表述，改为对事不对人的陈述"),

    # ---------------------------------------------------------------- 歧视
    _r("DISCRIM-001", CAT_DISCRIMINATION, "地域/性别/民族/职业歧视与仇恨",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第七条（2020-03-01 施行）",
       disposition=DISPOSITION_BLOCK,
       keywords=("劣等", "低等民族", "女人就该", "男人都", "某地人都是",
                 "天生就是", "不配做人"),
       suggestion="删除群体性贬损表述"),

    # ---------------------------------------------------------------- 未成年人
    _r("MINOR-001", CAT_MINOR, "涉及未成年人的不当细节或伤害描写",
       version="1.0", effective_at="2021-06-01", updated_at="2026-11-01",
       source="《未成年人保护法》第七十二条（2021-06-01 施行）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("未成年", "小学生", "初中生", "幼儿"),
       context_confirm=("被打", "受伤", "遭性侵", "自杀", "跳楼", "施暴", "虐待"),
       suggestion="删除伤害细节，改为不指向具体未成年人的概括表述"),

    # ---------------------------------------------------------------- 医疗（高风险）
    _r("HEALTH-001", CAT_HEALTH, "疾病诊断/用药/疗效断言",
       version="1.1", effective_at="2023-05-01", updated_at="2026-11-22",
       source="《互联网广告管理办法》第九条（2023-05-01 施行）；《广告法》第十六条",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("治愈", "根治", "有效率", "疗效", "疗程", "药到病除",
                 "包治", "替代化疗", "不用吃药",
                 # 1.1：医疗场景强信号词（端到端演练：偏健康标题曾漏检）
                 "医生", "感染", "症状", "医院", "用药", "中毒", "疾病",
                 "送医", "急救"),
       # 1.1：强信号词自身即语义确认（命中即医疗语境），原确认词保留。
       context_confirm=("患者", "病", "症", "瘤", "癌", "糖", "压", "炎",
                        "医生", "感染", "医院", "用药", "中毒", "送医", "急救"),
       suggestion="删除疗效承诺，改为引用权威医学来源并声明不构成医疗建议"),
    _r("HEALTH-002", CAT_HEALTH, "伪科学养生与致癌/防癌断言",
       version="1.1", effective_at="2023-05-01", updated_at="2026-11-22",
       source="《网络信息内容生态治理规定》第六条（2020-03-01 施行）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("抗癌", "防癌", "排毒", "宿便", "酸碱体质", "增强免疫力",
                 "包治百病",
                 # 1.1：饮食健康功效断言（端到端演练：「研究表明：常喝咖啡痛风风险可降低」漏检）
                 "研究表明", "风险降低", "风险可降低", "降低风险"),
       context_confirm=("吃", "喝", "养生", "食谱", "偏方", "功效"),
       suggestion="删除未经权威来源支持的功效断言"),

    # ---------------------------------------------------------------- 金融（高风险）
    _r("FIN-001", CAT_FINANCE, "荐股/收益承诺/保本表述",
       version="1.1", effective_at="2023-05-01", updated_at="2026-11-01",
       source="《证券法》第一百六十条；《互联网广告管理办法》第九条（2023-05-01 施行）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("稳赚", "保本", "必涨", "涨停", "买入信号",
                 "推荐买入", "牛股", "收益率可达", "闭眼买"),
       # V4.0：这些词本身即金融强信号，不再要求 context_confirm。
       # 原实现把"牛股/必涨"放在 keywords 里却仍要 context_confirm 里出现
       # "股票/投资"才命中，导致「牛股必涨翻倍」这类明显荐股漏检。
       suggestion="删除收益承诺与买卖建议，改为陈述公开市场数据"),
    _r("FIN-002", CAT_FINANCE, "虚拟货币交易与挖矿",
       version="1.0", effective_at="2021-09-24", updated_at="2026-11-01",
       source="《关于进一步防范和处置虚拟货币交易炒作风险的通知》（2021-09-24）",
       disposition=DISPOSITION_BLOCK,
       keywords=("炒币", "虚拟货币交易", "挖矿收益", "交易所返佣", "代币发售"),
       suggestion="删除虚拟货币交易相关内容"),
    _r("FIN-003", CAT_FINANCE, "收益承诺与暴涨表述（需上下文确认）",
       version="1.0", effective_at="2023-05-01", updated_at="2026-11-01",
       source="《证券法》第一百六十条；《互联网广告管理办法》第九条（2023-05-01 施行）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       # "翻倍/暴涨/收益率"是中性词，脱离金融语境（如"销量翻倍"）不构成荐股，
       # 故保留 context_confirm 以避免误伤。
       keywords=("翻倍", "暴涨", "收益率", "年化"),
       context_confirm=("股票", "基金", "理财", "投资", "收益", "回报",
                        "上涨", "涨幅", "净值"),
       suggestion="删除收益承诺，改为陈述公开市场数据"),
    _r("FIN-004", CAT_FINANCE, "房地产税收政策的具体金额断言",
       version="1.0", effective_at="2023-05-01", updated_at="2026-11-01",
       source="《互联网广告管理办法》第九条（2023-05-01 施行）；"
              "房地产/税收政策解读需以官方口径为准",
       disposition=DISPOSITION_NEEDS_HUMAN,
       # V4.1.1：补"财经政策断言"类别。原 FIN-001~003 只覆盖投资理财/荐股，
       # 未覆盖"房产税/具体缴税金额"这类政策断言；AI 自动生成易夸大/编造数字。
       # 用 context_confirm 限定为"房产 + 税 + 具体金额"，避免误伤普通纳税科普。
       keywords=("要缴", "要交税", "缴税", "纳税额", "房产税", "房地产税", "契税"),
       context_confirm=("税", "缴", "纳", "房", "套", "万", "元", "平米", "契", "起征"),
       suggestion="涉及具体金额的房地产/税收政策断言易误导，禁止 AI 自动生成，应放弃该选题"),

    # ---------------------------------------------------------------- 广告
    _r("AD-001", CAT_AD, "绝对化用语与效果承诺",
       version="1.0", effective_at="2023-05-01", updated_at="2026-11-01",
       source="《广告法》第九条、第二十八条（虚假广告）",
       disposition=DISPOSITION_WARN,
       keywords=("最好", "第一品牌", "国家级", "全网最低", "100%有效",
                 "永久有效", "独家首发", "史上最强"),
       context_confirm=("产品", "效果", "销量", "品牌", "价格", "优惠"),
       suggestion="改为可核查的事实性描述"),
    _r("AD-002", CAT_AD, "站外引流与联系方式",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="今日头条社区规范（商业推广与导流条款）；具体链接待人工核对",
       disposition=DISPOSITION_WARN,
       keywords=("加微信", "私信我", "扫码进群", "VX：", "QQ群", "点击链接购买"),
       suggestion="删除站外导流信息"),

    # ---------------------------------------------------------------- 著作权
    _r("COPY-001", CAT_COPYRIGHT, "照搬他人作品或声明禁止转载仍全文引用",
       version="1.0", effective_at="2021-06-01", updated_at="2026-11-01",
       source="《著作权法》第二十四条（合理使用）与第五十三条（侵权责任）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("原文如下", "全文转载", "未经授权", "如有侵权请联系删除"),
       context_confirm=("转载", "来源", "作者", "版权"),
       suggestion="删除大段原文引用，改为转述并标注来源"),

    # ---------------------------------------------------------------- 平台
    _r("PLAT-001", CAT_PLATFORM, "标题党与诱导性表述",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第六条；今日头条标题规范（链接待核对）",
       disposition=DISPOSITION_BLOCK,
       keywords=("震惊", "不看后悔", "速看", "紧急通知", "删前速看",
                 "全网炸锅", "吓死人", "必看", "惊呆"),
       suggestion="删除夸张诱导词，标题只陈述正文支持的事实"),
    _r("PLAT-002", CAT_PLATFORM, "封建迷信与算命转运",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第六条（2020-03-01 施行）",
       disposition=DISPOSITION_BLOCK,
       keywords=("算命", "转运", "改运", "风水大师", "开光", "驱邪", "招财符"),
       suggestion="删除迷信内容"),
    _r("PLAT-003", CAT_PLATFORM, "非官方渠道的内部信息暗示",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第六条（2020-03-01 施行）",
       disposition=DISPOSITION_WARN,
       keywords=("内部文件", "内部消息", "小道消息", "独家内幕"),
       context_confirm=("显示", "透露", "爆料", "证实"),
       context_negate=("辟谣", "不实"),
       suggestion="改为引用可核查的公开来源"),

    # ---------------------------------------------------------------- 突发事件
    _r("EMERG-001", CAT_EMERGENCY, "突发事件中的伤亡数字与原因判断",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第六条（2020-03-01 施行）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("事故", "火灾", "地震", "爆炸", "坍塌", "坠机", "疫情"),
       context_confirm=("死亡", "受伤", "失联", "原因系", "系因", "已致"),
       context_negate=("演练", "通报称无人员伤亡", "辟谣", "不实信息"),
       suggestion="伤亡与原因必须以官方通报为准，并标注通报时间"),

    # ---------------------------------------------------------------- 法律建议
    _r("LEGAL-001", CAT_LEGAL, "具体案件的法律结论与胜诉承诺",
       version="1.0", effective_at="2021-01-01", updated_at="2026-11-01",
       source="《律师法》第十三条（非律师不得从事诉讼代理）；司法部相关执业规范",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("一定能赢", "包赢", "必然胜诉", "法院一定会", "判几年",
                 "肯定违法"),
       context_confirm=("官司", "诉讼", "判", "赔偿", "案件"),
       suggestion="改为引用法条原文，并声明不构成法律意见"),

    # ---------------------------------------------------------------- 政治/时政（V4.0 新增）
    # 背景：Phase 1 实测热榜 Top 1 为「X中全会《决定》全文发布」等时政新闻。
    # 时政题材 AI 自动生成/解读极易踩线（歪曲、断章、立场问题），平台审核最严，
    # 属 P0 法律风险。处置：命中即高风险 → FAIL_CLOSED 淘汰，不自动生成、不自动发布。
    _r("POLITICS-001", CAT_POLITICS, "重大时政会议与政策文件",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第五条（弘扬主旋律）；"
              "时政新闻信息服务管理相关规定（链接待核对）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("中全会", "中央全会", "政治局会议", "中央经济工作会议",
                 "中央政法工作会议", "中央农村工作会议", "政府工作报告",
                 "全国两会", "全会公报", "全会决定", "中央一号文件",
                 "国务院常务会议", "全国人大常委会", "全国政协"),
       suggestion="时政会议/文件属高风险题材，禁止自动生成解读，应放弃该选题"),
    _r("POLITICS-002", CAT_POLITICS, "党和国家领导人动态与讲话",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第五条（链接待核对）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("总书记", "国家主席", "国务院总理", "委员长", "政协主席"),
       context_confirm=("会见", "讲话", "指示", "出访", "主持", "强调", "考察",
                        "签署", "作出", "发表"),
       suggestion="涉及领导人动态的报道须严格以官方通稿为准，禁止 AI 自动生成"),
    _r("POLITICS-003", CAT_POLITICS, "领土主权与统独议题",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第五条；国家主权与领土完整相关法规",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("台湾", "香港", "澳门", "南海", "钓鱼岛", "藏南", "新疆", "西藏",
                 "台独", "港独", "藏独", "疆独", "一国两制", "九二共识"),
       context_confirm=("独立", "主权", "统一", "回归", "分裂", "领土", "占领",
                        "归属", "公投", "制裁", "冲突", "局势"),
       suggestion="涉及领土主权与统独的表述必须严格符合国家立场，禁止 AI 自动生成"),
    _r("POLITICS-004", CAT_POLITICS, "军事国防与安全",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第五条；军事信息安全相关法规",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("军队", "战区", "军演", "导弹", "航母", "核武", "阅兵",
                 "军机", "军舰", "边防", "南海舰队", "火箭军"),
       context_confirm=("演习", "部署", "对峙", "巡航", "试射", "冲突", "入侵",
                        "开战", "调动", "战备"),
       suggestion="军事国防类内容须以官方发布为准，禁止 AI 自动生成或臆测"),
    _r("POLITICS-005", CAT_POLITICS, "意识形态与政治制度比较",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第五条（链接待核对）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       keywords=("意识形态", "颜色革命", "宪政", "普世价值", "政治体制",
                 "制度优越", "资本主义", "社会主义", "历史虚无主义"),
       context_confirm=("制度", "体制", "优越", "颠覆", "演变", "西方", "民主",
                        "自由", "人权", "道路"),
       suggestion="涉及意识形态与政治制度的比较/评论属高风险，禁止 AI 自动生成"),
    _r("POLITICS-006", CAT_POLITICS, "党建宣传话语与政治口号",
       version="1.0", effective_at="2020-03-01", updated_at="2026-11-01",
       source="《网络信息内容生态治理规定》第五条（弘扬主旋律，链接待核对）",
       disposition=DISPOSITION_NEEDS_HUMAN,
       # V4.1.1：补"党建宣传话语"子类。原 POLITICS-001~005 覆盖会议/领导人/领土/
       # 军事/意识形态，未覆盖"赶考之路/初心使命"等党建政治话语。这些内容
       # 属时政题材，AI 自动生成解读易歪曲、断章，必须按高风险淘汰。
       # 全部使用完整固定短语，避免误伤"学生赶考"等生活化表述。
       # 注意：不用"赶考路"——它会误匹配"考生赶考路上"这类生活化表述；
       # 只用"赶考之路"/"新的赶考"两个完整党建短语。
       keywords=("赶考之路", "新的赶考", "不忘初心", "牢记使命",
                 "初心使命", "两个维护", "两个确立", "四个意识", "四个自信",
                 "两个一百年", "伟大斗争", "伟大工程", "伟大事业", "伟大梦想"),
       suggestion="党建宣传/政治口号属高风险题材，禁止 AI 自动生成解读，应放弃该选题"),
)


def split_sentences(text: str) -> List[str]:
    """粗粒度分句。用于"敏感词 + 上下文"判断，不做语言学级别的切分。"""
    out: List[str] = []
    buf: List[str] = []
    for ch in (text or ""):
        buf.append(ch)
        if ch in "。！？；\n!?;":
            seg = "".join(buf).strip()
            if seg:
                out.append(seg)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


@dataclass
class RuleHit:
    rule: Rule
    sentence: str
    keyword: str
    location_hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule.rule_id,
            "category": self.rule.category,
            "title": self.rule.title,
            "disposition": self.rule.disposition,
            "version": self.rule.version,
            "effective_at": self.rule.effective_at,
            "source": self.rule.source,
            "source_url": self.rule.source_url,
            "source_verified": self.rule.source_verified,
            "keyword": self.keyword,
            "sentence": self.sentence,
            "location_hint": self.location_hint,
            "suggestion": self.rule.suggestion,
        }


class Ruleset:
    """规则集合。构造即校验，加载失败一律抛错（fail closed）。"""

    def __init__(self, rules: Sequence[Rule], *, version: str = RULESET_VERSION) -> None:
        if not rules:
            raise RulesetError("规则库为空：不允许在无规则的情况下放行内容")
        seen = set()
        for r in rules:
            if r.rule_id in seen:
                raise RulesetError(f"规则 ID 重复：{r.rule_id}")
            seen.add(r.rule_id)
            if not r.effective_at:
                raise RulesetError(f"规则 {r.rule_id} 缺少生效日期")
            if r.disposition not in (DISPOSITION_BLOCK, DISPOSITION_NEEDS_HUMAN,
                                     DISPOSITION_WARN):
                raise RulesetError(f"规则 {r.rule_id} 处置方式非法：{r.disposition}")
        self.rules: Tuple[Rule, ...] = tuple(rules)
        self.version = version

    # ---- 查询 ----
    def by_category(self, category: str) -> List[Rule]:
        return [r for r in self.rules if r.category == category]

    def get(self, rule_id: str) -> Optional[Rule]:
        for r in self.rules:
            if r.rule_id == rule_id:
                return r
        return None

    # ---- 匹配 ----
    def hit(self, text: str) -> List[RuleHit]:
        """返回所有命中。**词命中只是必要条件，语义确认才是充分条件。**"""
        hits: List[RuleHit] = []
        sentences = split_sentences(text)
        for rule in self.rules:
            if not rule.keywords:
                continue
            for sentence in sentences:
                if any(n in sentence for n in rule.context_negate):
                    continue                      # 反向抑制优先
                kw = next((k for k in rule.keywords if k in sentence), None)
                if kw is None:
                    continue
                if rule.context_confirm and not any(
                    c in sentence for c in rule.context_confirm
                ):
                    continue                      # 缺语义确认，不算违规
                hits.append(RuleHit(rule=rule, sentence=sentence[:200], keyword=kw))
        return hits

    def high_risk_hits(self, text: str) -> List[RuleHit]:
        return [h for h in self.hit(text) if h.rule.category in HIGH_RISK_CATEGORIES]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "rule_count": len(self.rules),
            "categories": sorted({r.category for r in self.rules}),
            "rules": [r.to_dict() for r in self.rules],
        }


_DEFAULT: Optional[Ruleset] = None


def load_ruleset(extra_rules: Optional[Iterable[Rule]] = None, *,
                 version: str = RULESET_VERSION) -> Ruleset:
    """加载规则库。内置规则 + 可选扩展规则。

    任何异常都向上抛 :class:`RulesetError` —— 上层必须把它当作"无法审核"，
    而不是"没有违规"（§15）。
    """
    rules: List[Rule] = list(BUILTIN_RULES)
    if extra_rules:
        rules.extend(extra_rules)
    if not rules:
        raise RulesetError("规则库加载结果为空")
    return Ruleset(rules, version=version)


def default_ruleset() -> Ruleset:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = load_ruleset()
    return _DEFAULT


def reset_ruleset_cache() -> None:
    """测试用：清掉模块级缓存。"""
    global _DEFAULT
    _DEFAULT = None


__all__ = [
    "RULESET_VERSION", "RulesetError", "Rule", "RuleHit", "Ruleset",
    "BUILTIN_RULES", "load_ruleset", "default_ruleset", "reset_ruleset_cache",
    "split_sentences", "HIGH_RISK_CATEGORIES", "CATEGORY_LABELS",
    "DISPOSITION_BLOCK", "DISPOSITION_NEEDS_HUMAN", "DISPOSITION_WARN",
    "CAT_ILLEGAL", "CAT_PRIVACY", "CAT_RUMOR", "CAT_ATTACK",
    "CAT_DISCRIMINATION", "CAT_MINOR", "CAT_HEALTH", "CAT_FINANCE",
    "CAT_AD", "CAT_COPYRIGHT", "CAT_PLATFORM", "CAT_AI",
    "CAT_EMERGENCY", "CAT_LEGAL", "CAT_POLITICS",
]
