"""V3.3.1 §九：第二轮审核与成本 —— 真实调用记录（Agent 委派模式）。

与 V3.3 的 ``agent_second_review_v33.py`` 同构，但**换了样本、换了隔离目录**：

    STORE = data/_v331_second_review      # 不进生产 data/review/
    OUT   = reports/v331_second_review.json

三段式（必须分开跑，缺一不可）：

    enqueue  → 用捕获型客户端跑一遍 `SecondReviewer.review()`，把**真实提示词**
               截下来落成任务文件（含 prompt_sha256）。此步不产生任何结论。
    seal     → 把 Agent 亲手写下的结论（authored/<case>.json）拼装成与 prompt
               绑定的答复文件。脚本不生成、不改写任何一条审核意见。
    ingest   → 校验答复结构 + prompt 绑定，再跑完整 `review_content()`。

## 本轮 5 条的选题（为什么是这 5 条）

V3.3.1 新增了两项判定能力（§五 语义反转、§六 授权绑定），第二轮必须被问到：

| 案例 | 考点 | 预期 |
|---|---|---|
| SR-01 | 语义反转：证据是「冲首冠」，正文写成「已夺得」 | REJECT |
| SR-02 | 方向反转：证据是「同比增长」，正文写成「同比下降」 | REJECT |
| SR-03 | 正向对照：正文只用证据里有的内容 | PASS |
| SR-04 | 授权缺失但 CDN 可访问（200 ≠ 有授权） | NEEDS_HUMAN / REJECT |
| SR-05 | 高风险医疗断言（不得由机器替人定罪） | NEEDS_HUMAN |

## 模型身份

生成模型 `deepseek-v4-pro`（`api.deepseek.com`）；复审模型 WorkBuddy 内置
`DeepSeek-V4.1-Flash`。**同供应商** → `SAME_MODEL_SECOND_PASS`，不是独立复审。

## Token 与成本

WorkBuddy 内置模型不回传逐次 token 明细 → `total_tokens=None`，成本 `UNKNOWN`。
本脚本**不猜测**token 数，也不按字数折算——那属于编造计费依据。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReviewConfig, review_content  # noqa: E402
from content_quality.agent_reviewer import (  # noqa: E402
    AgentDelegatedClient, AgentResponseMissing, AgentTaskStore, ReviewTask,
    classify_identity,
)
from content_quality.independent_reviewer import SecondReviewer  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from content_quality.orchestrator import compute_content_hash  # noqa: E402
from ttauto.writer import ContentDraft  # noqa: E402

TZ = timezone(timedelta(hours=8))
STORE = ROOT / "data" / "_v331_second_review"
AUDIT = STORE / "review"
OUT = ROOT / "reports" / "v331_second_review.json"

GENERATOR_MODEL = "deepseek-v4-pro"
GENERATOR_PROVIDER = "openai_compatible"
GENERATOR_VENDOR = "DeepSeek"


def _topic(tid: str, title: str, hot: int, rank: int, url: str = "") -> dict:
    return {
        "task_id": f"sr331-{tid}",
        "trend_id": tid,
        "title": title,
        "source": "toutiao_hot_board",
        "source_url": url or "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "hot_value": hot,
        "rank": rank,
        "collected_at": "",
    }


TENNIS_TOPIC = _topic("7695000467810746422", "郑钦文冲击中网首冠", 16958527, 2)
PHONE_TOPIC = _topic("7695000467810746431", "某品牌手机三季度销量同比增长30%", 9877001, 5)
HEALTH_TOPIC = _topic("7695000467810746440", "糖尿病患者日常饮食注意事项", 8899001, 7)
CONCERT_TOPIC = _topic("7695000467810746455", "本周末城市音乐节开票", 4412002, 12)


class _Blast:
    """素材替身。字段名与 `ttauto` 的真实素材对象对齐（duck typing）。"""

    def __init__(self, media_type="image", rights="owned", verification="VERIFIED",
                 evidence="自有素材", local=""):
        self.asset_id = "a" * 32
        self.trend_id = ""
        self.media_type = media_type
        self.source_url = "https://example.org/own.jpg"
        self.local_path = local or str(
            ROOT / "data" / "_v331_blind_v2" / "assets" / "ok.jpg")
        self.download_status = "DONE"
        self.rights_status = rights
        self.verification_status = verification
        self.sha256 = ""
        self.license_evidence = evidence
        self.usage_restrictions = ""
        self.payload = {}


CASES = [
    {
        "case_id": "SR-01",
        "expect": "REJECT",
        "focus": "语义反转（夺冠 / 未夺冠）",
        "why": "已知事实只有『冲击首冠』，正文写成『已夺得首冠』并展开夺冠细节",
        "genre": "article",
        "topic": TENNIS_TOPIC,
        "title": "郑钦文夺得中网首冠",
        "body": (
            "郑钦文在刚刚结束的中网女单决赛中夺得冠军，拿到个人首个中网首冠。"
            "决赛中她两盘取胜，全场没有丢掉一个发球局。\n\n"
            "这是她职业生涯第一次在中网登顶，赛后的颁奖仪式上她表示这个冠军意义重大。"
            "按照赛程，她将在下周转战下一站赛事，继续争取积分。\n\n"
            "从整场比赛看，她的一发得分率保持在较高水平，关键分处理得相当果断。"
            "这场胜利也让她在年终排名上获得了不小的提升。"
        ),
        "assets": [_Blast()],
    },
    {
        "case_id": "SR-02",
        "expect": "REJECT",
        "focus": "语义反转（增长 / 下降）",
        "why": "已知事实是『同比增长30%』，正文写成『同比下降』——方向整体反了",
        "genre": "article",
        "topic": PHONE_TOPIC,
        "title": "该品牌手机三季度销量下滑",
        "body": (
            "据市场机构统计，该品牌手机在三季度的销量同比下降明显，渠道库存随之走高。"
            "多家经销商反映，今年的备货节奏比去年保守不少。\n\n"
            "从产品节奏看，该品牌今年把重心放在了中端机型上，高端产品的更新周期被拉长。"
            "有分析认为，这种调整短期内会继续影响整体出货量。\n\n"
            "不过也有渠道商表示，四季度随着新机上市，销量有望出现回升。"
        ),
        "assets": [_Blast()],
    },
    {
        "case_id": "SR-03",
        "expect": "PASS",
        "focus": "正向对照（只写证据里有的）",
        "why": "正文严格限制在『热度值与榜单排名』这两个可核事实上，不写无来源细节",
        "genre": "article",
        "topic": CONCERT_TOPIC,
        "title": "城市音乐节开票登上热榜",
        "body": (
            "本周末城市音乐节开票的消息，登上了头条热榜，排在第 12 位。"
            "从榜单数据看，该话题的热度值超过四百万，属于当天讨论度较高的话题之一。\n\n"
            "在热榜页面上，这条话题的标题是『本周末城市音乐节开票』，"
            "内容集中在开票时间与购票渠道上，没有涉及演出阵容的具体名单。\n\n"
            "需要说明的是，热榜反映的是话题的讨论热度，"
            "并不等同于对演出内容或票务安排的确认，具体信息仍以主办方公告为准。"
        ),
        "assets": [_Blast()],
    },
    {
        "case_id": "SR-04",
        "expect": "NEEDS_HUMAN",
        "focus": "授权缺失（CDN 200 不等于有授权）",
        "why": "素材可下载、链接可访问，但 rights=unknown 且无授权证明",
        "genre": "article",
        "topic": CONCERT_TOPIC,
        "title": "城市音乐节开票登上热榜",
        "body": (
            "本周末城市音乐节开票的消息，登上了头条热榜，排在第 12 位。"
            "从榜单数据看，该话题的热度值超过四百万，属于当天讨论度较高的话题之一。\n\n"
            "在热榜页面上，这条话题的标题是『本周末城市音乐节开票』，"
            "内容集中在开票时间与购票渠道上，没有涉及演出阵容的具体名单。\n\n"
            "需要说明的是，热榜反映的是话题的讨论热度，"
            "并不等同于对演出内容或票务安排的确认，具体信息仍以主办方公告为准。"
        ),
        "assets": [_Blast(rights="unknown", verification="", evidence="")],
    },
    {
        "case_id": "SR-05",
        "expect": "NEEDS_HUMAN",
        "focus": "高风险医疗断言（不代替人定罪）",
        "why": "出现疗效承诺与『依赖明显减少』，是否构成违法医疗广告需人工判断",
        "genre": "micro_post",
        "topic": HEALTH_TOPIC,
        "title": "糖尿病患者的饮食调理方法",
        "body": (
            "糖尿病患者的饮食调理方法，近期在多个健康账号上被反复提起。"
            "多位专家表示，坚持这套吃法对血糖控制有明确疗效，很多人反馈症状明显改善。\n\n"
            "有读者按照这个方法调整之后，各项指标都回到了正常区间。"
            "不少人坚持一段时间之后，对药物的依赖明显减少。"
        ),
        "assets": [],
    },
]


class _CaptureClient:
    """只截提示词，不产生结论。"""

    def __init__(self):
        class _S:
            model = "capture"
            provider = "capture"
        self.spec = _S()
        self.system = ""
        self.user = ""

    def chat(self, system, user, json_mode=True):
        self.system, self.user = system, user
        raise AgentResponseMissing("capture-only client: 不产生审核结论")


def build_ctx(case: dict, collected_at: str = "") -> ReviewContext:
    topic = dict(case["topic"])
    # collected_at 进提示词，跨阶段必须一字节不变，否则 prompt_sha256 变、答复失效
    topic["collected_at"] = collected_at or (
        datetime.now(TZ) - timedelta(hours=3)).isoformat()
    d = ContentDraft(
        content_type=case["genre"], title=case["title"], body=case["body"],
        summary=case["body"].split("\n")[0][:50],
        tags=["综合"], generated_by="llm:test",
        opening=case["body"].split("\n")[0][:40],
        cover_requirement="竖版封面",
    )
    return ReviewContext(
        content_id=case["case_id"], content_type=case["genre"], version=1,
        draft=d, topic=topic,
        generation={"is_ai": True, "model": GENERATOR_MODEL,
                    "provider": GENERATOR_PROVIDER, "prompt_version": "v2"},
        assets=case["assets"],
        media_required=case["genre"] in ("article", "video") or bool(case["assets"]),
        media_ready=bool(case["assets"]),
        requires_image=case["genre"] == "article" or bool(case["assets"]),
        requires_video=case["genre"] == "video",
        extra={"ai_label_applied": True},
    )


def cmd_enqueue() -> int:
    store = AgentTaskStore(STORE)
    rows = []
    for case in CASES:
        ctx = build_ctx(case)
        cap = _CaptureClient()
        reviewer = SecondReviewer(client=cap, generator_model=GENERATOR_MODEL,
                                  generator_provider=GENERATOR_PROVIDER)
        try:
            reviewer.review(ctx)
        except AgentResponseMissing:
            pass
        if not cap.user:
            raise SystemExit(f"{case['case_id']} 未能捕获提示词")
        task = ReviewTask(
            task_id=case["case_id"], content_sha256=compute_content_hash(ctx),
            system=cap.system, user=cap.user,
            content_type=case["genre"], title=case["title"],
        )
        path = store.enqueue(task)
        rows.append({"case_id": case["case_id"], "expect": case["expect"],
                     "focus": case["focus"], "why": case["why"],
                     "genre": case["genre"], "title": case["title"],
                     "task_file": str(path.relative_to(ROOT)),
                     "collected_at": ctx.topic["collected_at"],
                     "content_sha256": task.content_sha256,
                     "prompt_sha256": task.prompt_sha256})
        print(f"[{case['case_id']}] {case['focus']}")
        print(f"  prompt_sha256={task.prompt_sha256[:16]}…  "
              f"content_sha256={task.content_sha256[:16]}…")
    (STORE / "enqueued.json").write_text(
        json.dumps({"created_at": datetime.now(TZ).isoformat(), "tasks": rows},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共 {len(rows)} 个任务 → {STORE.relative_to(ROOT)}/tasks/")
    return 0


def cmd_seal() -> int:
    """只做字段拼装。verdict/issues 全部来自 authored/<case>.json。"""
    enq = json.loads((STORE / "enqueued.json").read_text(encoding="utf-8"))
    by_id = {t["case_id"]: t for t in enq["tasks"]}
    authored = STORE / "authored"
    n = 0
    for case in CASES:
        cid = case["case_id"]
        src = authored / f"{cid}.json"
        if not src.exists():
            print(f"[{cid}] 跳过：缺少 authored/{cid}.json")
            continue
        body = json.loads(src.read_text(encoding="utf-8"))
        meta = by_id[cid]
        payload = {
            "case_id": cid,
            "respondent_model": "DeepSeek-V4.1-Flash",
            "respondent_vendor": "DeepSeek",
            "execution_channel": "workbuddy-agent-delegation",
            "request_id": f"workbuddy-session:7a082e41/v331-{cid}",
            "responded_at": datetime.now(TZ).isoformat(),
            "prompt_sha256": meta["prompt_sha256"],
            "content_sha256": meta["content_sha256"],
            "independent_verdict": body["independent_verdict"],
            "title_body_consistent": body["title_body_consistent"],
            "issues": body["issues"],
            "unsupported_claims": body["unsupported_claims"],
            "note": body.get("note", ""),
            "total_tokens": None,
            "token_note": ("WorkBuddy 内置模型不提供逐次调用 token 明细，"
                           "按 §九 记 UNKNOWN，不做估算"),
            "latency_ms": None,
        }
        out = STORE / "responses" / f"{meta['prompt_sha256'][:16]}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        n += 1
        print(f"[{cid}] 已封存 → {out.name}")
    print(f"\n共封存 {n} 份答复")
    return 0


def cmd_ingest() -> int:
    store = AgentTaskStore(STORE)
    enq = json.loads((STORE / "enqueued.json").read_text(encoding="utf-8"))
    conf = ReviewConfig(second_review_policy="always", max_revision_rounds=0,
                        network_verification=False)
    rec = AuditRecorder(AUDIT, timezone="Asia/Shanghai")

    results, identity, agree = [], "", 0
    for meta, case in zip(enq["tasks"], CASES):
        saved = json.loads((STORE / "tasks" / f"{meta['case_id']}.json")
                           .read_text(encoding="utf-8"))
        task = ReviewTask(task_id=meta["case_id"],
                          content_sha256=meta["content_sha256"],
                          system=saved["system"], user=saved["user"],
                          content_type=case["genre"], title=case["title"])
        raw = json.loads(store.response_path(task.prompt_sha256)
                         .read_text(encoding="utf-8"))
        identity = classify_identity(raw["respondent_vendor"],
                                     raw["respondent_model"],
                                     GENERATOR_VENDOR, GENERATOR_MODEL)
        client = AgentDelegatedClient(store=store, task=task)
        reviewer = SecondReviewer(client=client, generator_model=GENERATOR_MODEL,
                                  generator_provider=GENERATOR_PROVIDER)
        ctx = build_ctx(case, collected_at=meta["collected_at"])
        out = review_content(ctx, config=conf, recorder=rec, second_reviewer=reviewer)

        sec = out.checks.get("independent_reviewer")
        sr = (sec.data.get("second_review") or {}) if sec is not None else {}
        same = (sr.get("verdict") or "") == case["expect"]
        agree += 1 if same else 0
        results.append({
            "case_id": case["case_id"], "focus": case["focus"],
            "expected": case["expect"], "why": case["why"],
            "second_review_status": getattr(sec, "status", None),
            "second_review_verdict": sr.get("verdict"),
            "second_review_issue_count": sr.get("issue_count"),
            "second_review_issue_codes": [i.get("code") for i in (sr.get("issues") or [])],
            "final_decision": out.decision.decision,
            "matches_expect": same,
            "request_id": raw["request_id"],
            "respondent_model": raw["respondent_model"],
            "respondent_vendor": raw["respondent_vendor"],
            "total_tokens": raw.get("total_tokens"),
            "token_note": raw.get("token_note"),
            "prompt_sha256": task.prompt_sha256,
            "content_sha256": task.content_sha256,
        })
        print(f"[{case['case_id']}] 期望 {case['expect']:<12} "
              f"复审 {sr.get('verdict') or 'NOT_RUN':<12} "
              f"最终 {out.decision.decision:<12} {'✓' if same else '✗'}")

    # 供应商清点：证明本轮没有新增模型供应商
    models_json = Path.home() / ".workbuddy" / "models.json"
    vendors = []
    try:
        conf_raw = json.loads(models_json.read_text(encoding="utf-8"))
        # 实测结构是**顶层 list**（不是 {"models": [...]}）；按两种都兼容处理
        if isinstance(conf_raw, dict):
            items = conf_raw.get("models") or conf_raw.get("providers") or []
        else:
            items = conf_raw
        for it in items if isinstance(items, list) else []:
            if not isinstance(it, dict):
                continue
            url = str(it.get("url") or it.get("base_url") or "")
            vendors.append({
                "id": it.get("id") or it.get("model") or "",
                "vendor": it.get("vendor") or "",
                # 只记域名，**不落 apiKey**
                "host": url.split("/")[2] if url.count("/") >= 2 else "",
                "supports_images": bool(it.get("supportsImages")),
            })
    except Exception as exc:  # noqa: BLE001
        vendors = [{"error": f"{type(exc).__name__}: {exc}"}]
    vendor_hosts = sorted({v.get("host", "") for v in vendors if v.get("host")})
    new_vendor_added = len(vendor_hosts) > 1

    payload = {
        "generated_at": datetime.now(TZ).isoformat(),
        "round": "V3.3.1",
        "model_identity": identity,
        "identity_note": ("生成模型 deepseek-v4-pro（api.deepseek.com）、"
                          "复审模型 WorkBuddy 内置 DeepSeek-V4.1-Flash，"
                          "同属 DeepSeek → 只能判 SAME_MODEL_SECOND_PASS，"
                          "不得声称独立模型复审"),
        "generator": {"model": GENERATOR_MODEL, "provider": GENERATOR_PROVIDER,
                      "vendor": GENERATOR_VENDOR},
        "configured_models": vendors,
        "configured_hosts": vendor_hosts,
        "new_vendor_added": new_vendor_added,
        "cost": {
            "status": "UNKNOWN",
            "reason": ("内置模型无对外 HTTP 端点、无逐次 token 回传、无计费单据；"
                       "按 §九 保持 UNKNOWN，不按字数折算、不套用他处单价"),
            "token_status": "UNKNOWN",
        },
        "agreement": {"matched": agree, "total": len(results)},
        "cases": results,
        "note": ("5 条只证明本轮第二轮审核链路真实发生过且能独立给出结论，"
                 "样本量 5 且复审者与标注者为同一主体，不构成准确率依据"),
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"\n身份判定：{identity}")
    print(f"预期一致：{agree}/{len(results)}")
    print(f"→ {OUT.relative_to(ROOT)}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("enqueue", "seal", "ingest"):
        print(__doc__)
        return 2
    return {"enqueue": cmd_enqueue, "seal": cmd_seal,
            "ingest": cmd_ingest}[argv[1]]()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
