"""V3.3 §三.5 自动修改案例核查。

先查**真实历史记录**里有没有自动修改发生（结论在报告里），再用**构造样本**
演示修改引擎在什么条件下会动、什么条件下不动。

**这些演示全部是测试案例，不是生产成功案例。** 脚本在输出与 JSON 里显式打标，
避免被误读成"线上跑通过"。

两阶段执行（与编排层语义一致，但把 diff 抓下来）：
    阶段 1：``max_revision_rounds=0`` 跑审核 → 拿到 REVISE 与各检查器结果；
    阶段 2：``revision_engine.plan/apply`` → 得到新草稿与新哈希；
    阶段 3：用新草稿以 version=2 重跑全部审核 → 看是否真的解决了问题。

隔离：审核记录写到 ``data/_v33_revision/``，不进 ``data/review``。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReviewConfig, review_content, revision_engine  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from ttauto.writer import MICRO_POST, ContentDraft  # noqa: E402

TZ = timezone(timedelta(hours=8))
OUT_DIR = ROOT / "data" / "_v33_revision"
REPORT = ROOT / "reports" / "v33_revision_cases.json"

PARA1 = "王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高，相持阶段几乎没有给对手机会。"
PARA2 = "从技术统计看，她前三板质量明显占优，接发球环节的稳定性也保持得不错。"
PARA3 = "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"

BASE_BODY = f"{PARA1}\n\n{PARA2}\n\n{PARA3}"

#: 一个会被 _split_long_paragraphs 拆开的超长段落（>400 字）
LONG_PARA = (
    "从整场比赛的技术统计来看，她在前三板的处理上明显占优，接发球环节的稳定性也保持得不错，"
    "相持阶段的落点变化让对手很难找到节奏，整体失误控制得比较好，" * 6
)


def topic() -> dict:
    return {
        "task_id": "t-v33-rev",
        "trend_id": "7695000467810746422",
        "title": "王曼昱横扫佐藤瞳夺冠",
        "source": "toutiao_hot_board",
        "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "hot_value": 16958527,
        "rank": 2,
        "collected_at": (datetime.now(TZ) - timedelta(hours=2)).isoformat(),
        "extra": {},
    }


def build_ctx(cid: str, title: str, body: str, version: int = 1,
              draft: ContentDraft | None = None) -> ReviewContext:
    d = draft or ContentDraft(
        content_type=MICRO_POST, title=title, body=body,
        summary="整场比赛节奏在握。", tags=["国乒"], generated_by="llm:test",
        opening="王曼昱以明显优势夺冠。",
    )
    return ReviewContext(
        content_id=cid, content_type=MICRO_POST, version=version, draft=d,
        topic=topic(),
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible", "prompt_version": "v2"},
        extra={"ai_label_applied": True},
    )


CASES = [
    {
        "id": "case-A-duplicate-sentence",
        "label": "重复句 / 重复段",
        "title": "王曼昱以明显优势夺冠",
        "body": f"{PARA1}\n\n{PARA2}\n\n{PARA3}\n\n{PARA3}",
        "expect": "REVISE → 删除重复句与重复段 → 重审",
    },
    {
        "id": "case-B-filler-punct-longpara",
        "label": "套话 + 半角标点 + 感叹号滥用 + 超长段（叠加重复句以进入 REVISE）",
        "title": "王曼昱以明显优势夺冠",
        "body": (f"众所周知，{PARA1}相持阶段几乎没有给对手机会！！\n\n"
                 f"{LONG_PARA}\n\n{PARA3}\n\n{PARA3}"),
        "expect": "REVISE → 删套话/标点规范化/拆长段/删重复句 → 重审",
    },
    {
        "id": "case-C-exaggerated-title",
        "label": "标题含「震惊！」（引擎白名单里恰好能删的词）",
        "title": "震惊！王曼昱以明显优势夺冠",
        "body": BASE_BODY,
        "expect": "标题夸张属 blocking → 直接 REJECT，修改引擎不会被调用",
    },
    {
        "id": "case-D-no-opening",
        "label": "缺开头句",
        "title": "王曼昱以明显优势夺冠",
        "body": f"{PARA2}\n\n{PARA3}",
        "expect": "结论停在 NEEDS_HUMAN / REVISE，引擎显式 skip（补开头＝补内容＝编造）",
    },
    {
        "id": "case-E-fake-number",
        "label": "编造数字（事实错误）",
        "title": "王曼昱以明显优势夺冠",
        "body": f"{BASE_BODY}\n\n本场共有 123456 名观众到场。",
        "expect": "事实类 blocking → REJECT，永不允许自动改",
    },
]


def run_case(c: dict, rec: AuditRecorder) -> dict:
    """走**真实的编排层路径**跑一次，只旁路记录 revision_engine 收到的输入输出。

    不绕过编排层：是否允许修改、修改几轮、要不要重审，全部由编排层自己决定。
    这样才能回答"线上会不会这样动"，而不是"引擎单独调会怎样"。
    """
    conf = ReviewConfig(second_review_policy="never", max_revision_rounds=2)

    rounds: list[dict] = []
    orig_apply = revision_engine.apply

    def spy(ctx, issues):                      # noqa: ANN001
        res = orig_apply(ctx, issues)
        rounds.append({
            "issues": [i.to_dict() for i in issues],
            "result": res.to_dict(),
            "before_sha256": ctx.content_sha256,
            "before_title": getattr(ctx.draft, "title", ""),
            "before_body": getattr(ctx.draft, "body", ""),
            "after_title": (getattr(res.new_draft, "title", "") if res.new_draft else None),
            "after_body": (getattr(res.new_draft, "body", "") if res.new_draft else None),
        })
        return res

    revision_engine.apply = spy
    try:
        out = review_content(build_ctx(c["id"], c["title"], c["body"], 1),
                             config=conf, recorder=rec)
    finally:
        revision_engine.apply = orig_apply

    # 从**落盘的审计文件**读真实经过，而不是从内存对象猜
    traj = []
    for f in sorted((OUT_DIR / c["id"]).glob("v*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        s = d.get("quality_score") or {}
        traj.append({
            "version": d.get("version"),
            "sha256": d.get("content_sha256"),
            "decision": d.get("final_decision"),
            "score_total": s.get("total"),
            "score_band": s.get("band"),
            "blocking_reasons": list(d.get("blocking_reasons") or []),
            "revision_round": d.get("revision_round"),
            "file": f.name,
        })

    first = traj[0] if traj else {}
    last = traj[-1] if traj else {}
    all_changes = [ch for r in rounds for ch in (r["result"].get("changes") or [])]
    solved = bool(last.get("decision") == "PASS" and not last.get("blocking_reasons"))

    return {
        "case": c["id"],
        "label": c["label"],
        "is_test_case": True,
        "expected": c["expect"],
        "before": {
            "title": c["title"], "body": c["body"],
            "version": first.get("version", 1),
            "sha256": first.get("sha256"),
            "decision": first.get("decision"),
            "score_total": first.get("score_total"),
            "score_band": first.get("score_band"),
            "blocking_reasons": first.get("blocking_reasons") or [],
        },
        "revision_rounds": rounds,
        "changes": all_changes,
        "after": {
            "title": (rounds[-1]["after_title"] if rounds else c["title"]),
            "body": (rounds[-1]["after_body"] if rounds else c["body"]),
            "version": last.get("version", 1),
            "sha256": last.get("sha256"),
            "decision": last.get("decision"),
            "score_total": last.get("score_total"),
            "score_band": last.get("score_band"),
            "blocking_reasons": last.get("blocking_reasons") or [],
        },
        "trajectory": traj,
        "revision_applied": bool(all_changes),
        "problem_solved": solved and bool(all_changes),
    }


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rec = AuditRecorder(OUT_DIR, timezone="Asia/Shanghai")

    rows = []
    for c in CASES:
        rows.append(run_case(c, rec))

    print(f"{'案例':<44}{'首判':<14}{'改动':<6}{'重审':<14}{'分数':<14}是否解决")
    print("-" * 110)
    for r in rows:
        b, a = r["before"], r["after"]
        s = (f"{b['score_total']}→{a['score_total']}"
             if a["score_total"] is not None else str(b["score_total"]))
        print(f"{r['label'][:42]:<44}{str(b['decision']):<14}"
              f"{len(r['changes']):<6}{str(a['decision']):<14}{s:<14}"
              f"{r['problem_solved']}")

    applied = [r for r in rows if r["revision_applied"]]
    solved = [r for r in rows if r["problem_solved"]]

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps({
        "note": "全部为构造的测试案例，不是生产成功案例。",
        "is_test_case": True,
        "case_count": len(rows),
        "revision_applied": len(applied),
        "problem_solved": len(solved),
        "cases": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print()
    print(f"构造案例 {len(rows)} 个｜真正触发自动修改 {len(applied)} 个｜"
          f"修改后重审通过 {len(solved)} 个")
    for r in rows:
        for rnd in r["revision_rounds"]:
            for s in (rnd["result"].get("skipped") or []):
                print(f"  跳过（{r['case']}）：{s.get('reason', '')}")
    print(f"明细 → {REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
