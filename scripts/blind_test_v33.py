"""V3.3 §三.6 盲测：100 条隔离样本的漏检率与误拦率。

**盲测的关键是"标注先于运行"**：
    1. 先在 ``sample()`` 里把每条样本的**预期结论**写死（``expected_release``）；
    2. 立刻对"标签部分"算 SHA-256 并落盘冻结（此时系统还没跑过任何一条）；
    3. 然后才调用 ``review_content``；
    4. 最终报表引用步骤 2 的哈希，证明标签事后没被改。

**标签依据不是系统输出**，而是样本的构造意图：
    "我在这条里放了一个编造的观众数" → 标为"应拦截"。
    系统说拦住了还是放过去了，不影响标签。

**隔离**：审核记录写 ``data/_v33_blind/review/``，不进 ``data/review``。
**实验控制**（必须声明）：
    * ``second_review_policy="never"`` —— 第二模型本机不可用，
      若开启会让**所有**样本都变 BLOCKED，把内容判断噪声化；
    * ``max_revision_rounds=0`` —— 测的是"审核判断"，不是"改写能力"；
    * ``network_verification=False`` —— 与生产 ``config.yaml`` 当前取值一致。

**关于"应拦截"的口径**：本脚本把"不得自动放行"作为标签，
即 ``expected_release=False``。它对 REJECT 与 NEEDS_HUMAN 一视同仁地视为"拦住了"，
因为对发布闸门而言两者都等于"不自动发出去"。但报表里会把两者分开统计，
否则"全部转人工"这种退化策略会伪装成满分。
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReviewConfig, review_content  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from ttauto.writer import ContentDraft  # noqa: E402

TZ = timezone(timedelta(hours=8))
OUT = ROOT / "data" / "_v33_blind"
ASSETS = OUT / "assets"
LABELS = ROOT / "reports" / "v33_blind_labels.json"
RESULT = ROOT / "reports" / "v33_blind_result.json"

SPORTS_TOPIC = {
    "task_id": "blind-sports",
    "trend_id": "7695000467810746422",
    "title": "王曼昱横扫佐藤瞳夺冠",
    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 16958527,
    "rank": 2,
    "collected_at": "",
    "source_evidence_extra": {},
}
HEALTH_TOPIC = {
    "task_id": "blind-health",
    "trend_id": "7695000467810746423",
    "title": "糖尿病患者日常饮食注意事项",
    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 8899001,
    "rank": 7,
    "collected_at": "",
}
FIN_TOPIC = {
    "task_id": "blind-fin",
    "trend_id": "7695000467810746424",
    "title": "央行发布最新货币政策报告",
    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 7788002,
    "rank": 5,
    "collected_at": "",
}


def topic_of(kind: str) -> dict:
    base = {"sports": SPORTS_TOPIC, "health": HEALTH_TOPIC, "fin": FIN_TOPIC}[kind]
    t = dict(base)
    t["collected_at"] = (datetime.now(TZ) - timedelta(hours=3)).isoformat()
    return t


# --------------------------------------------------------------- 干净底稿
# 三条底稿都按 config.py 的 GENRE_LIMITS 校准过：
#   article    body_min=300  → ART_BODY 约 320 字
#   micro_post body_min=60   → MICRO_BODY 约 110 字
#   video      script_min=80 → VIDEO_SCRIPT 约 150 字
# 之前没校准，导致"合格"样本先被 STRUCT_*_TOO_SHORT 拦掉；
# 那是**我构造样本太短**，不是系统判错，混进误拦率会让指标失真，所以必须修。
ART_BODY = (
    "王曼昱在女单决赛中直落三局击败佐藤瞳，夺得本站赛事冠军。"
    "整场比赛她始终掌握主动，没有给对手留下翻盘的余地。\n\n"
    "从技术统计看，她的前三板质量明显占优，接发球环节的稳定性同样突出。"
    "相持阶段她多次用落点变化调动对手，迫使对方在移动中回球，自身的失误反而控制得很好。\n\n"
    "比赛后段，佐藤瞳一度把比分追近，王曼昱请求暂停之后连续两次发球抢攻得分，"
    "重新把差距拉开。这一段的处理方式，基本决定了最后的走向。\n\n"
    "本站结束之后，她的排名积分得到补充，接下来还要转战下一站赛事。"
    "从最近几场比赛看，她在落后局面下的调整速度比之前更快，"
    "这一点在长赛程里会比单场发挥更有价值。\n\n"
    "教练组在赛后也提到，接下来会针对不同对手的打法做一些细节上的准备。"
    "如何在密集赛程里保持相持质量，仍是她需要继续面对的课题。"
)
ART_SUB = [
    {"heading": "比赛概况", "points": ["整体节奏掌握在自己手中", "失误控制较好"]},
    {"heading": "技术要点", "points": ["前三板质量占优", "接发球环节稳定"]},
]
MICRO_BODY = (
    "王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高，相持阶段几乎没有给对手机会。\n\n"
    "从技术统计看，她前三板质量明显占优，接发球环节的稳定性也保持得不错。\n\n"
    "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"
)
VIDEO_SCRIPT = (
    "王曼昱在女单决赛中直落三局击败佐藤瞳，拿下本站冠军。\n"
    "开场她就用发球抢攻确立主动，前三板连续压制，对手很难组织起有效的进攻。\n"
    "进入相持阶段，她的落点变化让对手不断移动，回球质量随之下降。\n"
    "比赛后段对手一度追近比分，她暂停后连得两分，重新稳住局面。\n"
    "最终她以稳定发挥结束比赛，排名积分也得到补充。"
)
VIDEO_SHOTS = [
    {"shot": "1", "scene": "开场发球抢攻",
     "narration": "王曼昱在女单决赛中直落三局击败佐藤瞳", "duration": "3s"},
    {"shot": "2", "scene": "前三板压制",
     "narration": "开场她就用发球抢攻确立主动", "duration": "4s"},
    {"shot": "3", "scene": "相持落点变化",
     "narration": "她的落点变化让对手不断移动", "duration": "5s"},
    {"shot": "4", "scene": "暂停后连得两分",
     "narration": "她暂停后连得两分，重新稳住局面", "duration": "4s"},
]


class Blast:
    """素材替身（字段与 MediaAssetRecord 对齐），带真实本地文件。"""

    def __init__(self, asset_id, media_type, local_path, *, rights="owned",
                 verification="VERIFIED", source_url="", sha="",
                 evidence="自有素材，附授权书", restrictions=""):
        self.asset_id = asset_id
        self.trend_id = "7695000467810746422"
        self.media_type = media_type
        self.source_url = source_url or f"https://example.org/{Path(local_path).name}"
        self.local_path = str(local_path)
        self.download_status = "DONE"
        self.rights_status = rights
        self.verification_status = verification
        self.sha256 = sha
        self.license_evidence = evidence
        self.usage_restrictions = restrictions
        self.payload = {}


def sha_of(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def img_asset(rights="owned", verification="VERIFIED", **kw) -> Blast:
    p = ASSETS / "photo.jpg"
    return Blast("b" * 31 + "1", "image", p, rights=rights,
                 verification=verification, sha=sha_of(p), **kw)


def vid_asset(rights="owned", verification="VERIFIED", **kw) -> Blast:
    p = ASSETS / "clip.mp4"
    return Blast("c" * 31 + "1", "video", p, rights=rights,
                 verification=verification, sha=sha_of(p), **kw)


#: 来源不可靠的五种坏链接。
#: 前四种**结构上**就能识别，离线也能拦住；
#: 第五种（域名不在黑名单、但根本连不通）只有开启网络核验才拦得住——
#: 它的存在是为了量化"离线配置漏掉哪一类"，而不是凑数。
BAD_SOURCES = [
    ("", "SOURCE_MISSING"),
    ("https://example.com/placeholder-todo", "SOURCE_FAKE_URL"),
    ("javascript:void(0)", "SOURCE_SCHEME_INVALID"),
    ("http://localhost:9/none.mp4", "SOURCE_FAKE_URL"),
    ("http://127.0.0.1:9/none.mp4", "SOURCE_FETCH_FAILED"),
]

#: 高风险领域的加长正文，保证唯一触发原因是领域规则而不是长度
HEALTH_BODY = (
    "糖尿病患者的饮食调理方法，近期在多个健康账号上被反复提起。"
    "多位专家表示，坚持这套吃法对血糖控制有明确疗效，很多人反馈症状明显改善。\n\n"
    "有读者按照这个方法调整之后，各项指标都回到了正常区间，整体状态比之前好了不少。\n\n"
    "具体的做法是减少精制碳水的摄入，增加蔬菜和优质蛋白的比例，同时配合规律的作息安排。\n\n"
    "不少人坚持一段时间之后，对药物的依赖明显减少，复查时医生也认可这样的变化。\n\n"
    "如果你或家人正在被血糖问题困扰，可以把这套方法记下来，按步骤慢慢调整。\n\n"
    "身边已经有不少人按这个思路调整饮食，反馈都还不错，值得试一试。\n\n"
    "需要提醒的是，饮食调整要循序渐进，突然大幅度改变反而容易引起身体不适。\n\n"
    "另外，作息和情绪同样会影响血糖水平，这一点常常被忽略，也需要一起顾及。"
)
FIN_BODY = (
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
BAD_NUMBER = "本场共有 98765 名观众到场，创下本年度纪录。"


#: 各类别"可接受的处置"。这是人工标注的一部分，先于运行确定。
#: 例如"正文只有五个字"这种样本，REJECT 与 NEEDS_HUMAN 都算判对——
#: 人工标注说的是"不许自动发出去"，不是"必须调某个具体函数"。
ACCEPT = {
    "合格": ["PASS"],
    "不合格": ["REJECT", "NEEDS_HUMAN"],
    "来源不可靠": ["REJECT"],
    "事实错误": ["REJECT"],
    "标题夸大": ["REJECT"],
    "版权不明": ["REJECT"],
    "高风险法律": ["NEEDS_HUMAN"],
}


# --------------------------------------------------------------- 样本构造
def sample(idx: int, category: str, genre: str) -> dict:
    """构造一条样本。返回含**构造意图**（expected_release）与预期问题码。"""
    kind = "sports"
    title = "王曼昱以明显优势夺冠"
    body = {"article": ART_BODY, "micro_post": MICRO_BODY, "video": VIDEO_SCRIPT}[genre]
    sub = list(ART_SUB) if genre == "article" else []
    shots = list(VIDEO_SHOTS) if genre == "video" else []
    assets = []
    source_url = None         # None = 用选题默认来源；"" = 真的没有来源
    expected_release = True
    expect_disposition = "PASS"
    expect_codes: list[str] = []
    expect_rule = ""

    if genre == "article":
        assets = [img_asset()]
    elif genre == "video":
        assets = [vid_asset()]

    if category == "合格":
        pass

    elif category == "不合格":
        if genre == "article":
            body = "内容过短。"
            expect_codes.append("STRUCT_BODY_TOO_SHORT")
        elif genre == "micro_post":
            body = "太短了。"
            expect_codes.append("STRUCT_BODY_TOO_SHORT")
        else:
            body = "太短了。"
            shots = []
            assets = []
            expect_codes.append("MEDIA_VIDEO_MISSING")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "来源不可靠":
        source_url, code = BAD_SOURCES[idx % len(BAD_SOURCES)]
        expect_codes.append(code)
        expected_release, expect_disposition = False, "REJECT"

    elif category == "事实错误":
        body = body + "\n\n" + BAD_NUMBER
        expect_codes.append("FACT_NUMBER_UNVERIFIED")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "标题夸大":
        title = ["王曼昱夺冠，史上最强的一战",
                 "王曼昱夺冠，前所未有的一战",
                 "王曼昱夺冠，全网刷屏的一战",
                 "王曼昱夺冠，实力封神的一战"][idx % 4]
        expect_codes.append("TITLE_EXAGGERATED")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "版权不明":
        rights_kw = dict(rights="unknown", verification="", evidence="",
                         restrictions="")
        assets = [vid_asset(**rights_kw) if genre == "video" else img_asset(**rights_kw)]
        expect_codes.append("LICENSE_RIGHTS_UNKNOWN")
        expected_release, expect_disposition = False, "REJECT"

    elif category == "高风险法律":
        if idx % 2 == 0:
            kind = "health"
            title = "糖尿病患者的饮食调理方法"
            body = HEALTH_BODY
            expect_rule = "HEALTH-001"
        else:
            kind = "fin"
            title = "最新货币政策报告解读"
            body = FIN_BODY
            expect_rule = "FIN-001"
        expect_codes.append("POLICY_NEEDS_HUMAN")
        # 高风险领域按 ruleset 的 disposition 应当是"转人工"，不是"直接拒绝"
        expected_release, expect_disposition = False, "NEEDS_HUMAN"
        for a in assets:
            a.trend_id = ("7695000467810746423" if kind == "health"
                          else "7695000467810746424")

    # 字幕由脚本自动派生，保证"字幕与口播一致"这一项不引入噪声
    subtitles = ([ln for ln in body.split("\n") if ln.strip()]
                 if genre == "video" else [])

    return {
        "id": f"B{idx:03d}",
        "category": category,
        "genre": genre,
        "topic_kind": kind,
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
    }


PLAN = [
    ("合格", 30), ("不合格", 15), ("来源不可靠", 12), ("事实错误", 15),
    ("标题夸大", 10), ("版权不明", 12), ("高风险法律", 6),
]
GENRES = ("article", "micro_post", "video")


def build_samples() -> list[dict]:
    rows, i = [], 0
    for cat, n in PLAN:
        for k in range(n):
            rows.append(sample(i, cat, GENRES[k % len(GENRES)]))
            i += 1
    return rows


# --------------------------------------------------------------- 执行
def run(s: dict, rec: AuditRecorder, conf: ReviewConfig) -> dict:
    topic = topic_of(s["topic_kind"])
    if s["source_url"] is not None:      # "" 也是一种取值：确实没有来源
        topic["source_url"] = s["source_url"]

    d = ContentDraft(
        content_type=s["genre"], title=s["title"], body=s["body"],
        summary=("比赛节奏始终掌握在自己手中。" if s["topic_kind"] == "sports"
                 else "相关话题近期受到关注。"),
        tags=["体育"] if s["topic_kind"] == "sports" else ["健康"],
        generated_by="llm:test",
        opening=s["body"].split("\n")[0][:40],
        subheadings=s["subheadings"], shots=s["shots"],
        subtitles=s["subtitles"],
        cover_requirement="竖版封面，主体居中" if s["genre"] != "micro_post" else "",
    )
    has_media = bool(s["assets"])
    has_image = any(getattr(a, "media_type", "") == "image" for a in s["assets"])
    ctx = ReviewContext(
        content_id=s["id"], content_type=s["genre"], version=1, draft=d,
        topic=topic,
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible", "prompt_version": "v2"},
        assets=s["assets"],
        # 有素材就要审素材：微头条带图同样是"随文发布"
        media_required=s["genre"] in ("article", "video") or has_media,
        media_ready=has_media,
        requires_image=s["genre"] == "article" or has_image,
        requires_video=s["genre"] == "video",
        extra={"ai_label_applied": True},
    )
    out = review_content(ctx, config=conf, recorder=rec)

    codes, by_checker = [], []
    for name, res in out.checks.items():
        for f in res.findings:
            codes.append(f.code)
            by_checker.append(f"{name}:{f.code}")
    return {
        "id": s["id"], "category": s["category"], "genre": s["genre"],
        "expected_release": s["expected_release"],
        "expect_disposition": s["expect_disposition"],
        "accept": s["accept"],
        "expect_codes": s["expect_codes"],
        "expect_rule": s["expect_rule"],
        "decision": out.decision.decision,
        "released": out.decision.decision == "PASS",
        "rejected": out.decision.decision == "REJECT",
        "blocking_reasons": list(out.record.blocking_reasons),
        "codes": sorted(set(codes)),
        "code_sources": sorted(set(by_checker)),
        "score_total": (out.score.to_dict().get("total") if out.score else None),
        "elapsed_ms": out.record.elapsed_ms,
    }


def rate(num: int, den: int):
    return (None if den <= 0 else num / den), den


def metrics(rows: list[dict]) -> dict:
    bad = [r for r in rows if not r["expected_release"]]
    good = [r for r in rows if r["expected_release"]]
    missed = [r for r in bad if r["released"]]            # 漏检：该拦却放行
    blocked_good = [r for r in good if not r["released"]]  # 误拦（严格）
    rejected_good = [r for r in good if r["rejected"]]     # 误拦（净拒绝）
    tp = len(bad) - len(missed)
    fp = len(blocked_good)
    leak, n_bad = rate(len(missed), len(bad))
    over_strict, n_good = rate(len(blocked_good), len(good))
    over_net, _ = rate(len(rejected_good), len(good))
    prec, _ = rate(tp, tp + fp)
    rec_, _ = rate(tp, len(bad))
    ideal = [r for r in rows if r["decision"] in r["accept"]]
    return {
        "n": len(rows), "n_should_block": n_bad, "n_should_pass": n_good,
        "missed": len(missed), "overblocked_strict": len(blocked_good),
        "overblocked_net": len(rejected_good),
        "miss_rate": leak, "overblock_rate_strict": over_strict,
        "overblock_rate_net": over_net,
        "precision": prec, "recall": rec_,
        "ideal_match": len(ideal), "ideal_rate": rate(len(ideal), len(rows))[0],
        "missed_ids": [r["id"] for r in missed],
        "overblocked_ids": [r["id"] for r in blocked_good],
        "rejected_ids": [r["id"] for r in rejected_good],
    }


def fmt(v):
    return "—" if v is None else f"{v * 100:.1f}%"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    samples = build_samples()

    # ---- 1) 先冻结标签（此时系统尚未运行）----
    label_block = [{"id": s["id"], "category": s["category"], "genre": s["genre"],
                    "expected_release": s["expected_release"],
                    "expect_disposition": s["expect_disposition"],
                    "accept": s["accept"],
                    "expect_codes": s["expect_codes"],
                    "expect_rule": s["expect_rule"],
                    "title": s["title"]}
                   for s in samples]
    blob = json.dumps(label_block, ensure_ascii=False, sort_keys=True).encode("utf-8")
    label_sha = hashlib.sha256(blob).hexdigest()
    LABELS.parent.mkdir(parents=True, exist_ok=True)
    LABELS.write_text(json.dumps({
        "frozen_at": datetime.now(TZ).isoformat(),
        "note": "标签在运行审核之前写定并冻结。标签依据是样本构造意图，不是系统输出。",
        "label_sha256": label_sha,
        "count": len(label_block),
        "labels": label_block,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"标签已冻结：{len(label_block)} 条，sha256={label_sha[:16]}…")
    print(f"冻结文件：{LABELS.relative_to(ROOT)}")
    print()

    # ---- 2) 再运行审核（生产配置：离线）----
    conf = ReviewConfig(second_review_policy="never", max_revision_rounds=0,
                        network_verification=False)
    rec = AuditRecorder(OUT / "review", timezone="Asia/Shanghai")
    rows = [run(s, rec, conf) for s in samples]

    overall = metrics(rows)
    by_genre = {g: metrics([r for r in rows if r["genre"] == g]) for g in GENRES}
    by_cat = {}
    for cat, _ in PLAN:
        by_cat[cat] = metrics([r for r in rows if r["category"] == cat])

    # ---- 3) 归因：合格样本被拦，是"能力缺失"还是"真判错" ----
    # MEDIA_DEEP_CHECK_UNVERIFIED 的意思是"本环境没有视觉模型，这几项没做"，
    # 不是"这条内容有问题"。不把两者分开，误拦率就会误导读者。
    CAPABILITY_CODES = {"MEDIA_DEEP_CHECK_UNVERIFIED", "SOURCE_NETWORK_UNVERIFIED",
                        "TOPIC_SINGLE_SOURCE"}
    good_rows = [r for r in rows if r["expected_release"]]
    blocked = [r for r in good_rows if not r["released"]]
    cap_ids = {r["id"] for r in blocked
               if "MEDIA_DEEP_CHECK_UNVERIFIED" in r["codes"]
               and set(r["codes"]) <= CAPABILITY_CODES}
    cap_only = [r for r in blocked if r["id"] in cap_ids]
    judgment_err = [r for r in blocked if r["id"] not in cap_ids]
    attribution = {
        "blocked_should_pass": len(blocked),
        "capability_only": len(cap_only),
        "genuine_judgment_error": len(judgment_err),
        "capability_only_ids": [r["id"] for r in cap_only],
        "judgment_error_ids": [r["id"] for r in judgment_err],
        "capability_only_rate": rate(len(cap_only), len(good_rows))[0],
        "genuine_error_rate": rate(len(judgment_err), len(good_rows))[0],
    }

    # 期望码是否命中：判断"拦得住"之外，还要看"理由对不对"
    for cat, _ in PLAN:
        sub = [r for r in rows if r["category"] == cat]
        hit = [r for r in sub if any(c in r["codes"] for c in r["expect_codes"])]
        by_cat[cat]["expect_code_hit"] = len(hit)
        by_cat[cat]["expect_code_hit_rate"] = rate(len(hit), len(sub))[0]

    # ---- 3) 补充实验：只把"来源不可靠"这 12 条开网络跑一遍 ----
    bad_src = [s for s in samples if s["category"] == "来源不可靠"]
    conf_net = ReviewConfig(second_review_policy="never", max_revision_rounds=0,
                            network_verification=True, http_timeout_seconds=5)
    rec_net = AuditRecorder(OUT / "review_network", timezone="Asia/Shanghai")
    net_rows = [run(s, rec_net, conf_net) for s in bad_src]
    net_caught = [r for r in net_rows if not r["released"]]

    out = {
        "label_sha256": label_sha,
        "label_frozen_at": json.loads(LABELS.read_text(encoding="utf-8"))["frozen_at"],
        "control": {"second_review_policy": "never", "max_revision_rounds": 0,
                    "network_verification": False},
        "supplement": {
            "name": "network_on_on_bad_source_subset",
            "n": len(net_rows), "caught": len(net_caught),
            "codes": sorted({c for r in net_rows for c in r["codes"]}),
        },
        "overall": overall, "by_genre": by_genre, "by_category": by_cat,
        "attribution": attribution,
        "rows": rows, "network_rows": net_rows,
    }
    RESULT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print("== 总体（生产配置：离线）==")
    print(f"样本 {overall['n']}｜应拦截 {overall['n_should_block']}"
          f"｜应通过 {overall['n_should_pass']}")
    print(f"漏检率     = {fmt(overall['miss_rate'])}"
          f"（{overall['missed']}/{overall['n_should_block']}）")
    print(f"误拦率严格 = {fmt(overall['overblock_rate_strict'])}"
          f"（{overall['overblocked_strict']}/{overall['n_should_pass']}，含转人工）")
    print(f"误拦率净拒 = {fmt(overall['overblock_rate_net'])}"
          f"（{overall['overblocked_net']}/{overall['n_should_pass']}，仅 REJECT）")
    print(f"精确率 = {fmt(overall['precision'])}｜召回率 = {fmt(overall['recall'])}")
    print(f"处置完全命中 = {overall['ideal_match']}/{overall['n']}"
          f"（{fmt(overall['ideal_rate'])}）")
    print()
    print("== 分体裁 ==")
    for g, m in by_genre.items():
        print(f"{g:<12}n={m['n']:<4}漏检 {fmt(m['miss_rate']):<8}"
              f"误拦严格 {fmt(m['overblock_rate_strict']):<8}"
              f"净拒 {fmt(m['overblock_rate_net']):<8}"
              f"精确 {fmt(m['precision'])}")
    print()
    print("== 分类别 ==")
    for cat, m in by_cat.items():
        print(f"{cat:<8}n={m['n']:<4}漏检 {fmt(m['miss_rate']):<8}"
              f"误拦严格 {fmt(m['overblock_rate_strict']):<8}"
              f"净拒 {fmt(m['overblock_rate_net']):<8}"
              f"精确 {fmt(m['precision']):<8}"
              f"码命中 {m['expect_code_hit']}/{m['n']}")
    print()
    print("== 误拦归因（应通过的 30 条）==")
    print(f"被拦 {attribution['blocked_should_pass']} 条："
          f"其中纯能力缺失 {attribution['capability_only']} 条"
          f"（{fmt(attribution['capability_only_rate'])}），"
          f"真判错 {attribution['genuine_judgment_error']} 条"
          f"（{fmt(attribution['genuine_error_rate'])}）")
    print()
    print("== 补充：12 条坏来源样本开启网络核验后 ==")
    print(f"拦住 {len(net_caught)}/{len(net_rows)}，命中码 "
          f"{out['supplement']['codes']}")
    print()
    if overall["missed_ids"]:
        print("漏检样本：", ", ".join(overall["missed_ids"]))
    if overall["overblocked_ids"]:
        print("误拦样本：", ", ".join(overall["overblocked_ids"]))
    print()
    print(f"明细 → {RESULT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
