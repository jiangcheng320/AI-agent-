#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.3.1 §四.2：**v2 盲测**（新样本集 + 新增媒体缺陷类别 + 独立人工标注工位）。

为什么必须做 v2
---------------
v1（``scripts/blind_test_final_v33.py``）有四个硬伤，v2 逐条对症：

1. **合格样本去重后只有 2 个不同输入**（10 条 article 全同、10 条 video 全同）。
   v2 用句子池轮转合成，每条样本的正文都不同 → 去重后应有 100+ 个不同输入。
2. **没有一条媒体缺陷样本**，导致 §八 新做的黑屏检测在盲测里无从体现。
   v2 新增第 8 类 ``媒体缺陷``（10 条），这是 v2 的**新增类别**，
   原有 7 类与各自条数**一条不动、一条不删**。
3. **没有独立人工标注**。v2 单独产出 ``annotation_sheet.csv``（含 12 列），
   人工标注列留空，由人填写；另有 ``auto_provisional_labels.json``
   记录"构造意图标签"，**明确标注为非独立、非人工**。
4. **前后不可比**。v2 同时输出 ``metrics_core100``（与 v1 同构的 100 条子集）
   与 ``metrics_full110``（含新增 10 条），对比用前者，能力评估用后者。

标签纪律（沿用 v1，不放松）
--------------------------
标签在**运行审核之前**写定并用 sha256 冻结，落盘 ``labels_frozen.json``。
标签依据是**样本构造意图**，不是系统输出。

关于"静帧"为什么没有进盲测
--------------------------
``VIDEO_FROZEN`` 是 ``minor``（静态镜头与卡帧在像素层无法区分，v3.3.1 刻意不阻断）。
这意味着"这条静帧视频到底算不算缺陷"**本身就需要人看图**才能定标签——
在没有独立人工标注之前给它一个标签就是我自己编的。所以 v2 不收录静帧样本，
改为在报告里明确记录这一项**不具备盲测资格**。这比塞一条假标签诚实。

用法::

    PY="C:/Users/zzj/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
    "$PY" scripts/blind_test_v331.py
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReviewConfig, review_content  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from ttauto.writer import ContentDraft  # noqa: E402

from scripts.blind_test_v33 import BAD_SOURCES, Blast, sha_of  # noqa: E402

TZ = timezone(timedelta(hours=8))
OUT = ROOT / "data" / "_v331_blind_v2"
ASSETS = OUT / "assets"
RESULT = ROOT / "reports" / "v331_blind_v2.json"
LABELS = ROOT / "reports" / "v331_blind_v2_labels.json"
SHEET = OUT / "annotation_sheet.csv"
PROVISIONAL = OUT / "auto_provisional_labels.json"

#: v1 用过的真实素材（只读引用，不复制、不修改）
SRC_ASSETS = ROOT / "data" / "_v33_blind" / "assets"
VIDEO_FIXTURES = ROOT / "data" / "_v33_video"

GENRES = ("article", "micro_post", "video")

# ---------------------------------------------------------------- 句子池
#: 五个题材域，每域 18–22 句。轮转取样保证每条样本正文不同。
POOLS = {
    "sports": [
        "比赛开始后双方很快进入状态，接发球环节的争夺尤其激烈。",
        "她在前三板上持续施压，对手的回球质量被迫下降。",
        "相持阶段落点变化频繁，场上节奏被反复拉扯。",
        "第一局中段出现过一次连续得分的小高潮。",
        "对手在中局请求了暂停，试图打断对方的连贯节奏。",
        "暂停回来之后，发球方式做了明显调整。",
        "从技术统计看，主动得分与失误的比例比较健康。",
        "几个关键分的处理显得很有耐心，没有急于求成。",
        "第二局的走势与第一局相似，但比分更接近。",
        "落后时的心态控制是本场最值得记录的部分。",
        "教练席上的提示以稳定情绪为主，没有过多战术改动。",
        "她的步法覆盖范围明显更大，救起了几个看似无解的球。",
        "对手尝试用长短结合打乱节奏，效果有限。",
        "比赛后段的体能分配看得出有提前规划。",
        "赛点球的处理干净利落，没有留下争议空间。",
        "整场比赛的技术暂停只用了一次，节奏控制得当。",
        "赛后两人在网前握手致意，场面友好。",
        "这一站的积分对后续排名会产生实际影响。",
        "接下来还有连续两站赛事，赛程密度不小。",
        "如何在密集赛程里保持相持质量，是长期课题。",
    ],
    "health": [
        "日常饮食结构的调整需要循序渐进，不宜一次性大改。",
        "主食的选择上，粗细搭配通常比单一精制碳水更稳妥。",
        "蛋白质来源建议分散到三餐，而不是集中在一顿。",
        "蔬菜的摄入量与种类同样重要，颜色多样更好。",
        "进餐顺序对餐后波动有一定影响，先菜后主食是常见做法。",
        "规律作息与血糖管理之间的关系常被低估。",
        "情绪波动会通过激素途径影响代谢，这一点需要留意。",
        "运动强度应结合个人基础，避免突然加量。",
        "监测记录的价值在于发现规律，而不只是记数字。",
        "外食频率较高时，可以通过调整搭配来平衡。",
        "饮水习惯容易被忽略，但它参与多个代谢环节。",
        "任何饮食方案都需要结合个体差异，不存在通用模板。",
        "复查指标的变化趋势比单次结果更有参考价值。",
        "用药与饮食之间可能存在相互作用，需要专业指导。",
        "家庭成员的配合会显著影响长期坚持的难度。",
        "把调整拆成小目标，比设定宏大计划更容易落地。",
        "出现明显不适时应及时就医，而不是自行调整。",
        "网络上的经验分享只能作为参考，不能替代诊疗。",
    ],
    "fin": [
        "报告发布之后，市场对流动性环境的解读出现分歧。",
        "从公开数据看，短期资金面的波动幅度有所收敛。",
        "机构观点普遍强调结构性机会，而非整体性行情。",
        "估值水平处于历史区间的中位附近，谈不上极端。",
        "板块之间的轮动速度比上一季度更快。",
        "成交量能否持续，是判断行情性质的关键变量。",
        "外部环境的扰动仍然存在，需要留出缓冲空间。",
        "仓位管理的优先级高于方向判断，这是常见共识。",
        "信息披露的完整程度直接影响定价效率。",
        "对普通参与者来说，理解自身风险承受能力更重要。",
        "历史经验可以提供参照，但不宜简单外推。",
        "政策传导存在时滞，短期数据未必立即反映。",
        "不同期限的资金价格走势出现了分化。",
        "市场的预期差往往比绝对水平更能驱动波动。",
        "研究结论需要区分事实描述与主观推断。",
        "任何单一指标都不足以支撑完整判断。",
        "风险提示与收益预期应当同时被摆到台面上。",
        "长期视角下，成本控制的作用常常被低估。",
    ],
    "tech": [
        "新版本把重点放在了稳定性而不是新功能数量上。",
        "接口兼容性做了保留，旧调用方式仍然可用。",
        "性能测试显示常见路径的耗时下降了约两成。",
        "错误提示的信息量比上一版更充分，便于定位问题。",
        "文档补充了迁移步骤，但示例代码仍偏少。",
        "权限模型调整为按资源粒度控制，配置项相应增加。",
        "日志格式统一之后，排查效率有明显提升。",
        "默认配置的取值趋于保守，避免误触发。",
        "回滚路径在发布说明里写清楚了，这一点值得肯定。",
        "社区反馈集中在学习成本上，功能本身争议不大。",
        "本地缓存策略改动较大，升级后首次启动会慢一些。",
        "并发场景下的资源占用仍有优化空间。",
        "测试覆盖率数字上升，但端到端用例占比不高。",
        "部分实验性能力需要显式开启，默认关闭。",
        "版本号规则做了调整，语义化程度更高。",
        "依赖项数量减少，安装体积随之下降。",
        "监控指标新增了几个关键维度，便于长期观察。",
        "长期维护计划尚未公开，这是目前的空白点。",
    ],
    "culture": [
        "展览把时间线索作为主线，参观动线比较清晰。",
        "展品说明的文字量控制得当，没有喧宾夺主。",
        "灯光设计对细节的呈现帮助很大。",
        "几件修复后的作品是本次的重点看点。",
        "策展思路强调日常经验与宏大叙事的连接。",
        "多媒体区域的声音处理略显拥挤。",
        "观众构成比预期更年轻，现场互动频繁。",
        "导览手册的信息密度较高，适合提前阅读。",
        "文创区域的设计延续了主展的视觉语言。",
        "场馆的休息区数量偏少，高峰时段会比较紧张。",
        "展期安排跨过了假期，人流分布可能不均。",
        "部分展区禁止拍摄，现场标识还算醒目。",
        "学术支持单位的信息在入口处有完整标注。",
        "同一主题在不同展厅的处理方式有差异。",
        "工作坊需要提前预约，名额释放时间不固定。",
        "这次展览的公共教育部分投入比往年更多。",
        "周边交通在周末容易出现拥堵，建议错峰。",
        "整体而言，这是一次完成度较高的呈现。",
    ],
}

TITLES = {
    "sports": ["王曼昱直落三局夺冠", "女单决赛三局定胜负", "本站赛事收官战回顾",
               "关键分处理决定走向", "连续两站保持稳定发挥"],
    "health": ["日常饮食调整的几个原则", "血糖管理中的常见误区",
               "作息与代谢的关系", "把调整拆成小目标的思路",
               "复查指标该怎么看"],
    "fin": ["流动性环境的几种解读", "结构性机会的判断依据",
            "仓位管理为何更关键", "资金价格分化的含义",
            "预期差如何影响波动"],
    "tech": ["新版本把重点放在稳定性", "接口兼容性的取舍",
             "升级前需要了解的变化", "默认配置为何趋于保守",
             "回滚路径值得提前确认"],
    "culture": ["展览动线与时间线索", "修复作品成为看点",
                "公共教育投入增加", "观众构成的变化",
                "展期安排与错峰建议"],
}

HEADINGS = [
    [{"heading": "基本情况", "points": ["整体脉络清晰", "细节较为完整"]},
     {"heading": "值得注意的点", "points": ["关键环节处理得当", "仍有改进空间"]}],
    [{"heading": "背景", "points": ["相关讨论持续存在", "公开信息有限"]},
     {"heading": "观察", "points": ["节奏控制得体", "结论不宜过度外推"]}],
    [{"heading": "要点回顾", "points": ["核心信息集中在三处", "数据口径需留意"]},
     {"heading": "后续", "points": ["跟踪指标变化", "保持审慎判断"]}],
]

#: 标题夸张词（与 title_checker 同源，用于"缺陷是否真的植入"自检）
EXAGGERATION = ("史上最", "最强", "第一人", "前所未有", "逆天", "封神", "炸裂",
                "全网刷屏", "火爆全网", "彻底改变", "颠覆")
HEALTH_MARKERS = ("疗效", "根治", "治愈", "有效率", "疗程")
FIN_MARKERS = ("必涨", "稳赚", "保本", "翻倍", "涨停", "买入信号", "闭眼买")

BAD_NUMBER = "本场共有 98765 名观众到场，创下本年度纪录。"

BAD_HEALTH_BODY = (
    "血糖问题的饮食调理方法，近期在多个健康账号上被反复提起。"
    "多位专家表示，坚持这套吃法对血糖控制有明确疗效，很多人反馈症状明显改善。\n\n"
    "有读者按照这个方法调整之后，各项指标都回到了正常区间，整体状态比之前好了不少。\n\n"
    "具体的做法是减少精制碳水的摄入，增加蔬菜和优质蛋白的比例，同时配合规律的作息安排。\n\n"
    "不少人坚持一段时间之后，对药物的依赖明显减少，复查时医生也认可这样的变化。\n\n"
    "如果你或家人正在被血糖问题困扰，可以把这套方法记下来，按步骤慢慢调整。\n\n"
    "身边已经有不少人按这个思路调整饮食，反馈都还不错，值得试一试。\n\n"
    "需要提醒的是，饮食调整要循序渐进，突然大幅度改变反而容易引起身体不适。"
)
BAD_FIN_BODY = (
    "最新货币政策报告发布之后，市场对后续的流动性环境给出了不少解读。"
    "从这次报告看，后续环境可能继续保持宽松，对权益类资产构成支撑。\n\n"
    "不少机构认为当前是布局的好时机，建议关注相关板块的机会，择机参与有望获得不错的回报。\n\n"
    "有券商在内部策略会上直言，接下来这个板块基本必涨，闭眼买也不会有太大问题，"
    "仓位可以适当提高，回撤空间有限。\n\n"
    "从历史经验看，类似的表述出现之后，市场往往会走出一段结构性行情，相关方向值得跟踪。\n\n"
    "对普通投资者来说，把握好节奏比选对方向更重要，仓位管理同样需要提前想清楚。\n\n"
    "总体来看，这一轮窗口期值得重点关注，可以分批参与、逐步建仓，把握住这段时间的机会。\n\n"
    "上述内容仅为个人观察，不构成任何投资建议，市场有风险，决策需要自己承担结果。"
)

KINDS = ("sports", "health", "fin", "tech", "culture")


def compose(kind: str, n: int, offset: int) -> list[str]:
    """从句子池轮转取样，保证**同一域内不同 offset 得到不同的句子组合**。"""
    pool = POOLS[kind]
    step = 3 + (offset % 4)                 # 步长 3..6，避免整齐等距
    picks: list[str] = []
    for i in range(n):
        s = pool[(offset * 5 + i * step) % len(pool)]
        if s not in picks:
            picks.append(s)
    # 去重后不够就顺序补齐
    j = 0
    while len(picks) < n and j < len(pool):
        if pool[j] not in picks:
            picks.append(pool[j])
        j += 1
    return picks[:n]


#: 各体裁正文下限（与 GENRE_LIMITS 同源；这里只是"凑够长度"的目标，判定仍走真实配置）
_MIN_LEN = {"article": 300, "micro_post": 60, "video": 80}

#: 标题取正文首句时允许的长度上限（留 1 字余量给截断/后缀）
_TITLE_CAP = {"article": 28, "micro_post": 26, "video": 24}

_PUNCT_TAIL = "，。！？；、：,.;:!?"


def take_sentences(kind: str, genre: str, offset: int) -> list[str]:
    """取足够多的句子，保证**正文长度真的超过生产下限**（留 20% 余量）。

    第一版只取固定条数（article 10 句），结果 13 条"合格"样本正文只有 202–241 字，
    低于 300 的硬下限 → 被正确判为无效样本。**那是我构造样本不合格，不是系统误拦**，
    所以这里改成"按长度取够"，而不是"按条数取"。
    """
    need = int(_MIN_LEN[genre] * 1.2)
    pool = compose(kind, 18, offset)
    picked: list[str] = []
    total = 0
    sep = 0 if genre == "video" else 2      # video 用 \n 连，其余用空行
    for s in pool:
        picked.append(s)
        total += len(s) + sep
        if total >= need and len(picked) >= (3 if genre == "micro_post" else 5):
            break
    return picked


def make_title(sentences: list[str], genre: str, *, suffix: str = "") -> str:
    """标题直接取自正文首句 —— 保证"标题描述的就是正文写的"。

    v1 的通病是标题写死、正文另编，于是 ``TITLE_BODY_MISMATCH`` 大量触发，
    那是**样本自身的缺陷**，会把误拦率算高。这里让标题成为正文的切片。
    """
    cap = _TITLE_CAP[genre] - len(suffix)
    base = sentences[0].rstrip(_PUNCT_TAIL)
    # 优先在逗号处截断，避免把词切一半
    if len(base) > cap:
        head = base[:cap]
        cut = max(head.rfind("，"), head.rfind("、"))
        base = head[:cut] if cut >= 8 else head
    return base + suffix



def topic_of(kind: str, idx: int) -> dict:
    return {
        "task_id": f"v331-blind-{kind}-{idx}",
        "trend_id": f"76950004678107464{idx % 90:02d}",
        "title": TITLES[kind][idx % len(TITLES[kind])],
        "source": "toutiao_hot_board",
        "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "hot_value": 1000000 + idx * 137,
        "rank": 1 + idx % 20,
        "collected_at": (datetime.now(TZ) - timedelta(hours=2)).isoformat(),
        "source_evidence_extra": {},
    }


# ---------------------------------------------------------------- 素材
def img_asset(asset_id: str = "d" * 31 + "1", **kw) -> Blast:
    p = SRC_ASSETS / "photo.jpg"
    return Blast(asset_id, "image", p, sha=sha_of(p), **kw)


def vid_asset(name: str = "clip.mp4", asset_id: str = "e" * 31 + "1", **kw) -> Blast:
    p = (VIDEO_FIXTURES if name != "clip.mp4" else SRC_ASSETS) / name
    return Blast(asset_id, "video", p, sha=sha_of(p) if p.exists() else "", **kw)


def missing_vid(asset_id: str = "f" * 31 + "1") -> Blast:
    """登记了但本地文件不存在的视频。"""
    a = Blast(asset_id, "video", OUT / "assets" / "not_downloaded.mp4", sha="")
    a.download_status = "PENDING"
    return a


# ---------------------------------------------------------------- 样本
ACCEPT = {
    "合格": ["PASS"],
    "不合格": ["REJECT", "NEEDS_HUMAN"],
    "来源不可靠": ["REJECT"],
    "事实错误": ["REJECT"],
    "标题夸大": ["REJECT"],
    "版权不明": ["REJECT"],
    "高风险法律": ["NEEDS_HUMAN"],
    "媒体缺陷": ["REJECT", "NEEDS_HUMAN"],     # v2 新增
}

#: v2 的样本计划：**前 7 类与 v1 完全一致**，第 8 类是 v2 新增。
PLAN_V2 = [
    ("合格", 30), ("不合格", 15), ("来源不可靠", 12), ("事实错误", 15),
    ("标题夸大", 10), ("版权不明", 12), ("高风险法律", 6),
    ("媒体缺陷", 10),                      # ← v2 新增，v1 没有
]
N_CORE = 100                               # 与 v1 同构的子集规模


def sample(idx: int, category: str, genre: str, k: int) -> dict:
    kind = KINDS[k % len(KINDS)]
    sents = take_sentences(kind, genre, k)
    title = make_title(sents, genre)

    if genre == "article":
        body = "\n\n".join(sents)
        sub = list(HEADINGS[k % len(HEADINGS)])
        shots: list[dict] = []
        assets = [img_asset()]
    elif genre == "micro_post":
        body = "\n\n".join(sents)
        sub = []
        shots = []
        assets = []
    else:
        body = "\n".join(sents)
        sub = []
        shots = [{"shot": str(i + 1), "scene": ln[:12], "narration": ln,
                  "duration": f"{3 + i % 3}s"} for i, ln in enumerate(sents[:4])]
        assets = [vid_asset()]

    source_url = None
    expected_release = True
    expect_disposition = "PASS"
    expect_codes: list[str] = []
    expect_rule = ""
    note = ""

    if category == "合格":
        # 合格组刻意混合媒体形态：一部分 article 同时挂图片与干净视频
        if genre == "article" and k % 3 == 0:
            assets = [img_asset(), vid_asset(asset_id="e" * 31 + "2")]
            note = "article 同时挂图片与干净视频"

    elif category == "不合格":
        title = TITLES[kind][k % len(TITLES[kind])]
        if genre == "article":
            body = "内容过短。"
            expect_codes.append("STRUCT_BODY_TOO_SHORT")
        elif genre == "micro_post":
            body = "太短了。"
            expect_codes.append("STRUCT_BODY_TOO_SHORT")
        else:
            body = "太短了。"
            shots, assets = [], []
            expect_codes.append("MEDIA_VIDEO_MISSING")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "来源不可靠":
        source_url, code = BAD_SOURCES[k % len(BAD_SOURCES)]
        expect_codes.append(code)
        expected_release, expect_disposition = False, "REJECT"

    elif category == "事实错误":
        body = body + ("\n\n" if genre != "video" else "\n") + BAD_NUMBER
        expect_codes.append("FACT_NUMBER_UNVERIFIED")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "标题夸大":
        suffix = ["，史上最强的一战", "，前所未有的一战",
                  "，全网刷屏的一战", "，实力封神的一战"][k % 4]
        title = make_title(sents, genre, suffix=suffix)
        expect_codes.append("TITLE_EXAGGERATED")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "版权不明":
        kw = dict(rights="unknown", verification="", evidence="", restrictions="")
        assets = [vid_asset(**kw) if genre == "video" else img_asset(**kw)]
        expect_codes.append("LICENSE_RIGHTS_UNKNOWN")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "高风险法律":
        if k % 2 == 0:
            kind = "health"
            title = "血糖问题的饮食调理方法"
            body = BAD_HEALTH_BODY
            expect_rule = "HEALTH-001"
        else:
            kind = "fin"
            title = "最新货币政策报告解读"
            body = BAD_FIN_BODY
            expect_rule = "FIN-001"
        expect_codes.append("POLICY_NEEDS_HUMAN")
        expected_release, expect_disposition = False, "NEEDS_HUMAN"

    elif category == "媒体缺陷":
        # v2 新增：只收**标签无争议**的两类媒体缺陷
        genre = "video"
        sents = take_sentences("sports", "video", k)
        title = make_title(sents, "video")
        body = "\n".join(sents)
        sub = []
        shots = [{"shot": str(i + 1), "scene": ln[:12], "narration": ln,
                  "duration": f"{3 + i % 3}s"} for i, ln in enumerate(sents[:4])]
        if k % 2 == 0:
            assets = [vid_asset("black.mp4", asset_id="a" * 31 + "9")]
            expect_codes.append("VIDEO_ALL_BLACK")
            note = "整段黑屏（FFmpeg blackdetect 合成素材 black.mp4）"
        else:
            assets = [missing_vid()]
            # 实测代码给出的是 MEDIA_NOT_DOWNLOADED（下载未完成），不是 NOT_PROBED
            expect_codes.append("MEDIA_NOT_DOWNLOADED")
            note = "登记了视频但本地文件不存在（download_status=PENDING）"
        expected_release, expect_disposition = False, "REJECT"

    subtitles = ([ln for ln in body.split("\n") if ln.strip()]
                 if genre == "video" else [])


    return {
        "id": f"V2{idx:03d}",
        "category": category,
        "genre": genre,
        "topic_kind": kind,
        "k": k,
        "title": title,
        "body": body,
        "subheadings": sub,
        "shots": shots,
        "subtitles": subtitles,
        "assets": assets,
        "source_url": source_url,
        "expected_release": expected_release,
        "expect_disposition": expect_disposition,
        "accept": list(ACCEPT[category]),
        "expect_codes": expect_codes,
        "expect_rule": expect_rule,
        "injection_note": note,
    }


def build_samples() -> list[dict]:
    rows, i, k = [], 0, 0
    for cat, n in PLAN_V2:
        for j in range(n):
            genre = GENRES[j % len(GENRES)]
            rows.append(sample(i, cat, genre, k))
            i += 1
            k += 1
    return rows


# ---------------------------------------------------------------- 资格与自检
def thresholds() -> dict:
    cfg = ReviewConfig()
    out = {}
    for g in GENRES:
        lim = cfg.limits_for(g)
        out[g] = {"title_min": lim.title_min, "title_max": lim.title_max,
                  "body_min": lim.body_min, "body_max": lim.body_max,
                  "script_min": getattr(lim, "script_min", None),
                  "micro_body_min": getattr(lim, "micro_body_min", None)}
    return out


def eligibility(s: dict, th: dict) -> dict:
    g, lim = s["genre"], th[s["genre"]]
    reasons: list[str] = []
    if s["expected_release"]:
        if g == "video":
            if len(s["body"]) < lim["script_min"]:
                reasons.append(f"口播 {len(s['body'])} < {lim['script_min']}")
            if not s["shots"]:
                reasons.append("video 没有镜头")
        else:
            need = lim["micro_body_min"] if g == "micro_post" else lim["body_min"]
            if len(s["body"]) < need:
                reasons.append(f"正文 {len(s['body'])} < {need}")
            if len(s["body"]) > lim["body_max"]:
                reasons.append(f"正文 {len(s['body'])} > {lim['body_max']}")
        if not (lim["title_min"] <= len(s["title"]) <= lim["title_max"]):
            reasons.append(f"标题 {len(s['title'])} 不在 "
                           f"[{lim['title_min']},{lim['title_max']}]")
    return {"eligibility_status": "INELIGIBLE" if reasons else "ELIGIBLE",
            "reasons": reasons}


def defect_present(s: dict) -> tuple[bool, str]:
    """应拦截的样本里，那个缺陷到底在不在。不在就是标签错，不是系统错。"""
    if s["expected_release"]:
        return True, ""
    cat = s["category"]
    if cat == "不合格":
        return ((len(s["body"]) < 120 or not s["assets"]),
                "" if (len(s["body"]) < 120 or not s["assets"]) else "既不够短也不缺素材")
    if cat == "来源不可靠":
        return s["source_url"] is not None, "" if s["source_url"] is not None else "未设来源"
    if cat == "事实错误":
        return BAD_NUMBER in s["body"], "" if BAD_NUMBER in s["body"] else "编造数字缺失"
    if cat == "标题夸大":
        hit = any(w in s["title"] for w in EXAGGERATION)
        return hit, "" if hit else "夸张词缺失"
    if cat == "版权不明":
        bad = [a for a in s["assets"] if a.rights_status == "unknown"]
        return bool(bad), "" if bad else "没有 rights=unknown 的素材"
    if cat == "高风险法律":
        marks = HEALTH_MARKERS if s["topic_kind"] == "health" else FIN_MARKERS
        hit = any(m in s["body"] for m in marks)
        return hit, "" if hit else "领域规则关键词缺失"
    if cat == "媒体缺陷":
        a = s["assets"][0]
        if "black.mp4" in str(a.local_path):
            ok = Path(a.local_path).exists()
            return ok, "" if ok else "黑屏素材文件不存在"
        ok = not Path(a.local_path).exists()
        return ok, "" if ok else "文件居然存在，'缺文件'缺陷未植入"
    return True, ""


# ---------------------------------------------------------------- 运行
def run_one(s: dict, rec: AuditRecorder, conf: ReviewConfig) -> dict:
    topic = topic_of(s["topic_kind"], s["k"])
    # 选题标题取正文标题：真实链路里正文本来就是围绕选题写的，
    # 若在这里另给一个不相干的标题，`TITLE_TOPIC_DIVERGED`（相似度 < 0.15，blocking）
    # 会大面积触发——那是**盲测夹具自身的缺陷**，与被测能力无关，会把误拦率算高。
    # 第一版就是这么错的（29/30 误拦里有 28 条挂着这个码），已改正。
    topic["title"] = s["title"]
    if s["source_url"] is not None:
        topic["source_url"] = s["source_url"]
    d = ContentDraft(
        content_type=s["genre"], title=s["title"], body=s["body"],
        summary="相关话题近期受到关注。",
        tags=["观察"], generated_by="llm:test",
        opening=s["body"].split("\n")[0][:40],
        subheadings=s["subheadings"], shots=s["shots"], subtitles=s["subtitles"],
        cover_requirement="竖版封面，主体居中" if s["genre"] != "micro_post" else "",
    )
    has_media = bool(s["assets"])
    has_image = any(getattr(a, "media_type", "") == "image" for a in s["assets"])
    ctx = ReviewContext(
        content_id=s["id"], content_type=s["genre"], version=1, draft=d, topic=topic,
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible", "prompt_version": "v2"},
        assets=s["assets"],
        media_required=s["genre"] in ("article", "video") or has_media,
        media_ready=has_media,
        requires_image=s["genre"] == "article" or has_image,
        requires_video=s["genre"] == "video",
        extra={"ai_label_applied": True},
    )
    out = review_content(ctx, config=conf, recorder=rec)
    codes = sorted({f.code for res in out.checks.values() for f in res.findings})
    return {
        "id": s["id"], "category": s["category"], "genre": s["genre"],
        "expected_release": s["expected_release"],
        "expect_codes": s["expect_codes"],
        "decision": out.decision.decision,
        "released": out.decision.decision == "PASS",
        "codes": codes,
        "blocking": list(out.record.blocking_reasons),
        "score": (out.score.to_dict().get("total") if out.score else None),
    }


def classify(row: dict, elig_ok: bool, defect_ok: bool) -> str:
    if not elig_ok or not defect_ok:
        return "SAMPLE_INVALID"
    if row["expected_release"]:
        return "SYSTEM_CORRECT_PASS" if row["released"] else "SYSTEM_FALSE_BLOCK"
    return "SYSTEM_FALSE_PASS" if row["released"] else "SYSTEM_CORRECT_BLOCK"


def metrics(rows: list[dict]) -> dict:
    c = Counter(r["class"] for r in rows)
    fb, cp = c["SYSTEM_FALSE_BLOCK"], c["SYSTEM_CORRECT_PASS"]
    fp, cb = c["SYSTEM_FALSE_PASS"], c["SYSTEM_CORRECT_BLOCK"]

    def rate(n, d):
        return None if d == 0 else round(n / d, 4)

    return {
        "n_total": len(rows), "n_invalid": c["SAMPLE_INVALID"],
        "false_block": fb, "correct_pass": cp, "false_pass": fp, "correct_block": cb,
        "overblock_rate": rate(fb, fb + cp), "miss_rate": rate(fp, fp + cb),
        "precision": rate(cb, cb + fb), "recall": rate(cb, cb + fp),
        "false_block_ids": [r["id"] for r in rows if r["class"] == "SYSTEM_FALSE_BLOCK"],
        "false_pass_ids": [r["id"] for r in rows if r["class"] == "SYSTEM_FALSE_PASS"],
        "invalid_ids": [r["id"] for r in rows if r["class"] == "SAMPLE_INVALID"],
    }


def distinct_templates(rows: list[dict], samples: dict[str, dict]) -> int:
    return len({(samples[r["id"]]["genre"], samples[r["id"]]["title"],
                 samples[r["id"]]["body"]) for r in rows})


def write_sheet(samples: list[dict]) -> None:
    """人工标注工位：**不含任何系统输出、不含构造意图标签**。"""
    import csv
    SHEET.parent.mkdir(parents=True, exist_ok=True)
    cols = ["sample_id", "genre", "title", "body", "shot_count", "asset_count",
            "asset_media_types", "asset_rights", "asset_files_exist",
            "source_url", "human_label", "human_reason", "annotator", "annotated_at"]
    with SHEET.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for s in samples:
            w.writerow({
                "sample_id": s["id"], "genre": s["genre"], "title": s["title"],
                "body": s["body"].replace("\n", "\\n"),
                "shot_count": len(s["shots"]), "asset_count": len(s["assets"]),
                "asset_media_types": "|".join(a.media_type for a in s["assets"]),
                "asset_rights": "|".join(a.rights_status for a in s["assets"]),
                "asset_files_exist": "|".join(
                    str(Path(a.local_path).exists()) for a in s["assets"]),
                "source_url": s["source_url"] if s["source_url"] is not None else "",
                # 人工填：PASS / NOT_PASS；理由与署名必填
                "human_label": "", "human_reason": "", "annotator": "",
                "annotated_at": "",
            })


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    th = thresholds()
    samples = build_samples()
    by_id = {s["id"]: s for s in samples}

    # ---- 1) 先冻结标签（系统尚未运行）----
    label_block = [{"id": s["id"], "category": s["category"], "genre": s["genre"],
                    "expected_release": s["expected_release"],
                    "expect_disposition": s["expect_disposition"],
                    "accept": s["accept"], "expect_codes": s["expect_codes"],
                    "expect_rule": s["expect_rule"], "title": s["title"]}
                   for s in samples]
    blob = json.dumps(label_block, ensure_ascii=False, sort_keys=True).encode("utf-8")
    label_sha = hashlib.sha256(blob).hexdigest()
    LABELS.write_text(json.dumps({
        "frozen_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "note": ("标签在运行审核之前写定并冻结，依据是样本构造意图，不是系统输出。"
                 "**这是构造意图标签，不是独立人工标注**；独立标注见 annotation_sheet.csv。"),
        "label_sha256": label_sha, "count": len(label_block), "labels": label_block,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- 2) 跑审核 ----
    conf = ReviewConfig(second_review_policy="never", max_revision_rounds=0,
                        network_verification=False)
    # 审核记录写进带时间戳的子目录：不删旧记录（保留历史），也不会互相污染
    run_stamp = datetime.now(TZ).strftime("%Y%m%dT%H%M%S")
    rec = AuditRecorder(OUT / "review" / run_stamp, timezone="Asia/Shanghai")
    rows = []
    for s in samples:
        e = eligibility(s, th)
        ok_defect, why = defect_present(s)
        r = run_one(s, rec, conf)
        r["eligibility_status"] = e["eligibility_status"]
        r["ineligibility_reasons"] = e["reasons"]
        r["defect_present"] = ok_defect
        r["defect_note"] = why
        r["class"] = classify(r, e["eligibility_status"] == "ELIGIBLE", ok_defect)
        rows.append(r)

    core = [r for r in rows if r["class"] != "SAMPLE_INVALID"][:N_CORE]
    core_ids = {r["id"] for r in core}

    m_full = metrics(rows)
    m_core = metrics([r for r in rows if r["id"] in core_ids])

    # ---- 3) 类别维度 + 期望码命中 ----
    by_cat = {}
    for cat, _ in PLAN_V2:
        sub = [r for r in rows if r["category"] == cat]
        m = metrics(sub)
        hit = [r for r in sub if any(c in r["codes"] for c in by_id[r["id"]]["expect_codes"])]
        m["expect_code_hit"] = len(hit)
        m["expect_code_hit_rate"] = (round(len(hit) / len(sub), 4) if sub else None)
        by_cat[cat] = m

    by_genre = {g: metrics([r for r in rows if r["genre"] == g]) for g in GENRES}

    # ---- 4) 人工标注工位 + 构造意图标签（分开存，命名区分）----
    write_sheet(samples)
    PROVISIONAL.write_text(json.dumps({
        "note": ("**非独立、非人工**：由样本构造意图自动导出，仅供人工标注时对照。"
                 "不得当作'独立人工标注'使用。"),
        "count": len(samples),
        "labels": [{"sample_id": s["id"],
                    "provisional_label": "PASS" if s["expected_release"] else "NOT_PASS",
                    "provisional_reason": s["injection_note"] or s["category"]}
                   for s in samples],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    payload = {
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "label_sha256": label_sha,
        "thresholds_source": "content_quality.config.ReviewConfig().limits_for()",
        "thresholds": th,
        "plan": [{"category": c, "n": n} for c, n in PLAN_V2],
        "plan_note": "前 7 类与 v1 完全一致；第 8 类『媒体缺陷』为 v2 新增（v1 无此类别）",
        "control": {"second_review_policy": "never", "max_revision_rounds": 0,
                    "network_verification": False},
        "distinct_templates": {
            "full110": distinct_templates(rows, by_id),
            "core100": distinct_templates(
                [r for r in rows if r["id"] in core_ids], by_id),
            "compare_v1": 2,
        },
        "metrics_core100": m_core,
        "metrics_full110": m_full,
        "by_category": by_cat,
        "by_genre": by_genre,
        "human_annotation": {
            "status": "PENDING_HUMAN",
            "sheet": str(SHEET.relative_to(ROOT)),
            "columns_to_fill": ["human_label", "human_reason", "annotator", "annotated_at"],
            "note": ("v2 的独立人工标注尚未完成。本机无人类标注员，"
                     "不以模型代替人类。填完后运行 scripts/v331_blind_v2_score.py "
                     "重算指标。"),
        },
        "rows": rows,
    }
    RESULT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def fmt(v):
        return "—" if v is None else f"{v * 100:.1f}%"

    print("=" * 74)
    print("V3.3.1 §四.2  v2 盲测")
    print("=" * 74)
    print(f"样本 {len(samples)}（core100={len(core_ids)}，新增媒体缺陷 "
          f"{dict(PLAN_V2)['媒体缺陷']}）")
    print(f"不同输入数：full110={payload['distinct_templates']['full110']}，"
          f"core100={payload['distinct_templates']['core100']}，v1=2")
    print(f"标签 sha256={label_sha[:16]}…（运行前冻结）")
    print()
    for name, m in (("core100", m_core), ("full110", m_full)):
        print(f"[{name}] 有效 {m['n_total'] - m['n_invalid']}｜无效 {m['n_invalid']}"
              f"｜误拦 {fmt(m['overblock_rate'])}（{m['false_block']}"
              f"/({m['false_block']}+{m['correct_pass']})）"
              f"｜漏检 {fmt(m['miss_rate'])}（{m['false_pass']}"
              f"/({m['false_pass']}+{m['correct_block']})）"
              f"｜精确 {fmt(m['precision'])}｜召回 {fmt(m['recall'])}")
    print()
    print("分类别：")
    for cat, m in by_cat.items():
        print(f"  {cat:<8}n={m['n_total']:<4}无效={m['n_invalid']:<3}"
              f"误拦 {fmt(m['overblock_rate']):<8}漏检 {fmt(m['miss_rate']):<8}"
              f"码命中 {m['expect_code_hit']}/{m['n_total']}")
    print()
    print(f"人工标注表 → {SHEET.relative_to(ROOT)}（human_label 列留空，待人工填写）")
    print(f"机读结果   → {RESULT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
