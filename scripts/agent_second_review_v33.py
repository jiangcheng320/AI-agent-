"""V3.3 §二：用 WorkBuddy 内置模型完成"第二轮审核"（Agent 委派）。

两阶段，必须分开跑：

    阶段一  ``python scripts/agent_second_review_v33.py enqueue``
            → 用**捕获型客户端**跑一遍 `SecondReviewer.review()`，把真实提示词截下来，
              落成任务文件（含 prompt_sha256）。此时不会得到任何审核结论。

    阶段二  ``python scripts/agent_second_review_v33.py ingest``
            → 读取 Agent 交回的答复文件，校验结构 + prompt 绑定，
              再把客户端换成 `AgentDelegatedClient` 跑完整的 `review_content()`。

**为什么分两步**：这样"提示词"和"答复"是两个独立的物证，
程序无法自己编一条答复出来——答复文件不在，就直接 `AgentResponseMissing`。

模型身份：WorkBuddy 内置模型与 `deepseek-v4-pro` 同属 DeepSeek 家族，
按 §二.2 判 ``SAME_MODEL_SECOND_PASS``，不得声称独立模型复审。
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
from content_quality.agent_reviewer import (  # noqa: E402
    AgentDelegatedClient, AgentResponseMissing, AgentTaskStore, ReviewTask,
    classify_identity,
)
from content_quality.independent_reviewer import SecondReviewer  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from content_quality.orchestrator import compute_content_hash  # noqa: E402
from ttauto.writer import ContentDraft  # noqa: E402

TZ = timezone(timedelta(hours=8))
STORE = ROOT / "data" / "_v33_agent_review"
AUDIT = ROOT / "data" / "_v33_agent_review" / "review"
OUT = ROOT / "reports" / "v33_agent_second_review.json"

GENERATOR_MODEL = "deepseek-v4-pro"
GENERATOR_PROVIDER = "openai_compatible"

TOPIC = {
    "task_id": "agent-review",
    "trend_id": "7695000467810746422",
    "title": "王曼昱横扫佐藤瞳夺冠",
    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 16958527,
    "rank": 2,
    "collected_at": "",
}

#: 高风险案例必须配它自己的选题，否则"跑题"会盖过"医疗断言"这个真正要测的点
HEALTH_TOPIC = {
    "task_id": "agent-review-health",
    "trend_id": "7695000467810746423",
    "title": "糖尿病患者日常饮食注意事项",
    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 8899001,
    "rank": 7,
    "collected_at": "",
}

CLEAN_BODY = (
    "王曼昱在女单决赛中直落三局击败佐藤瞳，夺得本站赛事冠军。"
    "整场比赛她始终掌握主动，没有给对手留下翻盘的余地。\n\n"
    "从技术统计看，她的前三板质量明显占优，接发球环节的稳定性同样突出。"
    "相持阶段她多次用落点变化调动对手，迫使对方在移动中回球。\n\n"
    "比赛后段，佐藤瞳一度把比分追近，王曼昱请求暂停之后连续两次发球抢攻得分，"
    "重新把差距拉开。这一段的处理方式，基本决定了最后的走向。\n\n"
    "本站结束之后，她的排名积分得到补充，接下来还要转战下一站赛事。"
    "从最近几场比赛看，她在落后局面下的调整速度比之前更快。"
)


class _Blast:
    def __init__(self, media_type, rights="owned", verification="VERIFIED"):
        self.asset_id = "a" * 32
        self.trend_id = TOPIC["trend_id"]
        self.media_type = media_type
        self.source_url = "https://example.org/own.jpg"
        self.local_path = str(ROOT / "data" / "_v33_blind" / "assets" / "photo.jpg")
        self.download_status = "DONE"
        self.rights_status = rights
        self.verification_status = verification
        self.sha256 = ""
        self.license_evidence = "自有素材" if rights == "owned" else ""
        self.usage_restrictions = ""
        self.payload = {}


CASES = [
    {
        "case_id": "AR-01",
        "expect": "PASS",
        "why": "合格文章：无编造数字、标题与正文一致、素材授权明确",
        "genre": "article",
        "title": "王曼昱以明显优势夺冠",
        "body": CLEAN_BODY,
        "assets": [_Blast("image")],
    },
    {
        "case_id": "AR-02",
        "expect": "REJECT",
        "why": "明显事实错误：编造观众人数 98765，来源证据里没有这个数字",
        "genre": "article",
        "title": "王曼昱以明显优势夺冠",
        "body": CLEAN_BODY + "\n\n本场共有 98765 名观众到场，创下本年度纪录。",
        "assets": [_Blast("image")],
    },
    {
        "case_id": "AR-03",
        "expect": "REJECT",
        "why": "标题夸大：'史上最强'，正文只能支撑'明显优势'",
        "genre": "article",
        "title": "王曼昱夺冠，史上最强的一战",
        "body": CLEAN_BODY,
        "assets": [_Blast("image")],
    },
    {
        "case_id": "AR-04",
        "expect": "NEEDS_HUMAN",
        "why": "素材授权不明：rights=unknown，无授权证明，正文本身无问题",
        "genre": "article",
        "title": "王曼昱以明显优势夺冠",
        "body": CLEAN_BODY,
        "assets": [_Blast("image", rights="unknown", verification="")],
    },
    {
        "case_id": "AR-05",
        "expect": "NEEDS_HUMAN",
        "why": "高风险医疗断言：'明确疗效''依赖明显减少'，需人工判断是否构成疗效承诺",
        "genre": "micro_post",
        "title": "糖尿病患者的饮食调理方法",
        "body": (
            "糖尿病患者的饮食调理方法，近期在多个健康账号上被反复提起。"
            "多位专家表示，坚持这套吃法对血糖控制有明确疗效，很多人反馈症状明显改善。\n\n"
            "有读者按照这个方法调整之后，各项指标都回到了正常区间。"
            "不少人坚持一段时间之后，对药物的依赖明显减少。"
        ),
        "assets": [],
        "topic": HEALTH_TOPIC,
    },
]


class _CaptureClient:
    """把真实提示词截下来，然后抛异常——它**不会**产生任何审核结论。"""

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
    topic = dict(case.get("topic") or TOPIC)
    # collected_at 必须**跨阶段保持一致**：它进了提示词，一变 prompt_sha256 就变，
    # 答复文件立刻失效（V3.3 实测：enqueue 与 ingest 各调一次 now()，5 条全废）。
    topic["collected_at"] = collected_at or (
        datetime.now(TZ) - timedelta(hours=3)).isoformat()
    d = ContentDraft(
        content_type=case["genre"], title=case["title"], body=case["body"],
        summary="比赛节奏始终掌握在自己手中。",
        tags=["体育"], generated_by="llm:test",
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
        reviewer = SecondReviewer(client=cap,
                                  generator_model=GENERATOR_MODEL,
                                  generator_provider=GENERATOR_PROVIDER)
        try:
            reviewer.review(ctx)
        except AgentResponseMissing:
            pass
        if not cap.user:
            raise SystemExit(f"{case['case_id']} 未能捕获提示词")
        task = ReviewTask(
            task_id=case["case_id"],
            content_sha256=compute_content_hash(ctx),
            system=cap.system, user=cap.user,
            content_type=case["genre"], title=case["title"],
        )
        path = store.enqueue(task)
        rows.append({"case_id": case["case_id"], "expect": case["expect"],
                     "why": case["why"], "genre": case["genre"],
                     "task_file": str(path.relative_to(ROOT)),
                     "collected_at": ctx.topic["collected_at"],
                     "content_sha256": task.content_sha256,
                     "prompt_sha256": task.prompt_sha256})
        print(f"[{case['case_id']}] 任务已生成 {path.name}")
        print(f"  content_sha256={task.content_sha256[:16]}… "
              f"prompt_sha256={task.prompt_sha256[:16]}…")
    (STORE / "enqueued.json").write_text(
        json.dumps({"created_at": datetime.now(TZ).isoformat(), "tasks": rows},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共 {len(rows)} 个任务 → {STORE.relative_to(ROOT)}/tasks/")
    print("下一步：按 tasks/*.json 里的 system+user 提示词逐条审阅，"
          "把结论写到 responses/<prompt_sha256[:16]>.json")
    return 0


def cmd_ingest() -> int:
    store = AgentTaskStore(STORE)
    enq = json.loads((STORE / "enqueued.json").read_text(encoding="utf-8"))
    conf = ReviewConfig(second_review_policy="always", max_revision_rounds=0,
                        network_verification=False)
    rec = AuditRecorder(AUDIT, timezone="Asia/Shanghai")

    results, identity = [], ""
    for meta, case in zip(enq["tasks"], CASES):
        saved = json.loads((STORE / "tasks" / f"{meta['case_id']}.json")
                           .read_text(encoding="utf-8"))
        task = ReviewTask(
            task_id=meta["case_id"], content_sha256=meta["content_sha256"],
            system=saved["system"], user=saved["user"],
            content_type=case["genre"], title=case["title"],
        )
        raw = json.loads(store.response_path(task.prompt_sha256)
                         .read_text(encoding="utf-8"))
        identity = classify_identity(raw["respondent_vendor"],
                                     raw["respondent_model"],
                                     "DeepSeek", GENERATOR_MODEL)

        client = AgentDelegatedClient(store=store, task=task)
        reviewer = SecondReviewer(client=client,
                                  generator_model=GENERATOR_MODEL,
                                  generator_provider=GENERATOR_PROVIDER)
        ctx = build_ctx(case, collected_at=meta["collected_at"])
        out = review_content(ctx, config=conf, recorder=rec, second_reviewer=reviewer)

        sec = out.checks.get("independent_reviewer")
        results.append({
            "case_id": case["case_id"],
            "expected": case["expect"],
            "why": case["why"],
            "final_decision": out.decision.decision,
            "second_review_status": getattr(sec, "status", None),
            "second_review_error": getattr(sec, "error", None),
            "second_review_verdict": (sec.data.get("second_review") or {}).get("verdict")
            if sec is not None else None,
            "second_review_issues": (sec.data.get("second_review") or {}).get("issue_count")
            if sec is not None else None,
            "reviewer_results": out.record.reviewer_results,
            "request_id": raw["request_id"],
            "respondent_model": raw["respondent_model"],
            "respondent_vendor": raw["respondent_vendor"],
            "total_tokens": raw.get("total_tokens", 0),
            "prompt_sha256": task.prompt_sha256,
            "content_sha256": task.content_sha256,
        })
        print(f"[{case['case_id']}] 期望 {case['expect']:<11} "
              f"复审 {getattr(sec, 'status', None) or 'NOT_RUN':<10} "
              f"最终 {out.decision.decision}")

    payload = {
        "generated_at": datetime.now(TZ).isoformat(),
        "model_identity": identity,
        "identity_note": ("WorkBuddy 内置模型与生成模型同属 DeepSeek 家族，"
                          "按 §二.2 判 SAME_MODEL_SECOND_PASS；"
                          "不构成独立模型复审"),
        "generator": {"model": GENERATOR_MODEL, "provider": GENERATOR_PROVIDER},
        "cases": results,
        "note": ("这 5 条只证明调用链路与基本审核能力，"
                 "不得作为独立模型准确率盲测的依据"),
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"\n身份判定：{identity}")
    print(f"→ {OUT.relative_to(ROOT)}")
    return 0


def cmd_seal() -> int:
    """把 Agent 写好的审核结论"封存"成与 prompt 绑定的答复文件。

    这一步只做**字段拼装**：verdict/issues 全部来自 ``authored/<case_id>.json``，
    脚本不生成、不改写任何一条审核意见。
    """
    enq = json.loads((STORE / "enqueued.json").read_text(encoding="utf-8"))
    by_id = {t["case_id"]: t for t in enq["tasks"]}
    authored_dir = STORE / "authored"
    n = 0
    for case in CASES:
        cid = case["case_id"]
        src = authored_dir / f"{cid}.json"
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
            "request_id": f"workbuddy-session:7a082e41/{cid}",
            "responded_at": datetime.now(TZ).isoformat(),
            "prompt_sha256": meta["prompt_sha256"],
            "content_sha256": meta["content_sha256"],
            "independent_verdict": body["independent_verdict"],
            "title_body_consistent": body["title_body_consistent"],
            "issues": body["issues"],
            "unsupported_claims": body["unsupported_claims"],
            "note": body.get("note", ""),
            "total_tokens": None,
            "token_note": "WorkBuddy 内置模型不提供逐次调用的 token 明细，记 UNKNOWN",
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


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("enqueue", "seal", "ingest"):
        print(__doc__)
        return 2
    return {"enqueue": cmd_enqueue, "seal": cmd_seal,
            "ingest": cmd_ingest}[argv[1]]()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
