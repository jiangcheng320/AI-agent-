#!/usr/bin/env python
"""V3.3.1 §三 B-027：新旧实现对照演示。

目的很明确：**证明这个缺陷是真的**。

只跑新测试不够——测试全绿也可能是因为它测了个空气。
这里把同一个攻击场景分别喂给"旧发布器的调用方式"和"新实现"：

    场景：任务在库里是 BLOCKED，payload 里写着 status=READY。
          （内容本身是合格的、审核记录是有效 PASS —— 唯一不合法的只有任务状态）

    旧实现：``task_status = payload.get("status") or "READY"`` → 闸门看到 "READY"
            → 十项全过 → 返回 ok=True → **发布器会去打开发布通道**。
    新实现：闸门自己 ``get_task()`` → 读到 BLOCKED → task_ready 不过 → 拒绝。

两边都跑一遍，把结果并排列出来。跑不出差异，就说明修复没生效或测试没测到点上。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReleaseGate, ReviewConfig, review_content  # noqa: E402
from content_quality.models import ReviewContext, compute_content_hash  # noqa: E402
from ttauto.publisher import PublishBlockedError, ToutiaoPublisher  # noqa: E402
from ttauto.writer import MICRO_POST, ContentDraft  # noqa: E402

TOPIC = {
    "task_id": "demo-task", "trend_id": "7695", "title": "王曼昱横扫佐藤瞳夺冠",
    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 16958527, "rank": 2,
    "collected_at": "2026-11-01T09:00:00+08:00", "extra": {},
}
BODY = (
    "王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高，相持阶段几乎没有给对手机会。\n\n"
    "从技术统计看，她前三板质量明显占优，接发球环节的稳定性也保持得不错。\n\n"
    "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"
)


def draft() -> ContentDraft:
    return ContentDraft(content_type=MICRO_POST, title="王曼昱以明显优势夺冠",
                        body=BODY, summary="整场比赛节奏在握。", tags=["国乒"],
                        generated_by="llm:demo", opening="王曼昱以明显优势夺冠。")


def content() -> dict:
    d = draft()
    return {"content_type": d.content_type, "title": d.title, "body": d.body,
            "summary": d.summary, "opening": d.opening, "video_caption": "",
            "tags": list(d.tags), "subheadings": [], "facts": [], "shots": [],
            "subtitles": [], "material_requirements": [], "cover_requirement": ""}


class Queue:
    def __init__(self, task):
        self.task = task

    def get_task(self, task_id):
        return self.task if task_id == self.task.task_id else None


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        rec = AuditRecorder(Path(td) / "review", timezone="Asia/Shanghai")
        conf = ReviewConfig(second_review_policy="never")
        ctx = ReviewContext(
            content_id="demo-task", content_type=MICRO_POST, version=1, draft=draft(),
            topic=dict(TOPIC),
            generation={"is_ai": True, "model": "deepseek-v4-pro",
                        "provider": "openai_compatible", "prompt_version": "v2"},
            assets=(), media_required=False, mode="dry_run",
            extra={"ai_label_applied": True})
        out = review_content(ctx, config=conf, recorder=rec)
        assert out.decision.decision == "PASS", out.decision.reasons

        # 库里是 BLOCKED；payload 里写 READY
        task = SimpleNamespace(task_id="demo-task", status="BLOCKED",
                               content_type=MICRO_POST, trend_id=None,
                               payload={"content": content()})
        payload = {"task_id": "demo-task", "status": "READY", "content": content()}
        queue = Queue(task)

        print("=" * 76)
        print("场景：任务在队列中 status=BLOCKED；payload 声称 status=READY")
        print(f"      内容哈希 {out.sha256[:16]}…；审核判定 PASS（内容本身没问题）")
        print("=" * 76)

        # ---------- 旧实现 ----------
        old_gate = ReleaseGate(rec, timezone="Asia/Shanghai")
        old_status = str(payload.get("status") or "READY")      # ← 缺陷所在
        old_res = old_gate.check(
            content_id=payload["task_id"],
            content_sha256=compute_content_hash(draft()),
            task_status=old_status,
            requires_media=False, media_ok=False, license_ok=False,
        )
        print("\n【旧实现】task_status 取自 payload（缺省 READY）")
        print(f"  task_status 实际传入 → {old_status!r}")
        print(f"  闸门结果 → ok={old_res.ok}  trusted={old_res.trusted}")
        print(f"  未通过项 → {[c.name for c in old_res.checks if not c.ok] or '无'}")
        print("  ⇒ 结论：" + ("**闸门放行** —— 发布器会继续去打开发布通道（缺陷成立）"
                              if old_res.ok else "闸门已拒绝"))

        # ---------- 新实现 ----------
        new_gate = ReleaseGate(rec, timezone="Asia/Shanghai", task_queue=queue)
        new_res = new_gate.check_by_task_id("demo-task")
        print("\n【新实现】闸门自己 get_task() 读状态")
        print(f"  存储中的 status → {task.status!r}")
        print(f"  闸门结果 → ok={new_res.ok}  trusted={new_res.trusted}")
        print(f"  未通过项 → {[c.name for c in new_res.checks if not c.ok]}")

        pub = ToutiaoPublisher(enabled=True, gate=new_gate, task_queue=queue)
        try:
            pub.publish(MICRO_POST, payload)
            print("  ⇒ 结论：**竟然发布了** —— 修复没生效")
            verdict = "FIX_NOT_EFFECTIVE"
        except PublishBlockedError as exc:
            print(f"  ⇒ 结论：发布器拒绝 —— {str(exc)[:70]}…")
            verdict = "FIX_EFFECTIVE"

        print("\n" + "=" * 76)
        print(f"对照结果：旧实现 ok={old_res.ok} / 新实现 ok={new_res.ok} → {verdict}")
        if old_res.ok and not new_res.ok:
            print("通过：同一输入，旧实现放行、新实现拒绝。缺陷真实存在且已被修复。")
            return 0
        print("未通过：两边结论相同，无法证明修复有效。")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
