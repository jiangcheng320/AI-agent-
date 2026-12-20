"""V3.3 §1 核验：第二模型是否**真实**调用过。

这个脚本的目的不是"证明我们有第二模型"，而是**把"没有"这件事钉成可复核的证据**。
它按顺序回答五个问题，每个问题都给出可验证的输出：

    1. 配置里有没有第二模型？            → 扫 config.yaml 的键
    2. 本机有哪些可用模型？              → 读 models.json（只输出名字，不碰密钥）
    3. 代码里第二模型从哪来？            → 打印 DailyRunner 的接线位置
    4. 就算强行接上会发生什么？          → 用同一个模型当复审者，看是否被拒
    5. 历史审核记录里到底调了几次模型？  → 数 data/review 的 model_calls

**本脚本不发任何网络请求，不打印任何密钥。**

用法：
    python scripts/verify_second_model_v33.py [--json]
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return ""


def check_config_keys() -> dict:
    """1) 配置文件里是否存在第二模型相关键。"""
    cfg = _read(ROOT / "config.yaml")
    # 只匹配"真的会配第二个模型"的键，避免把 second_review_policy 误算进来
    patterns = {
        "reviewer_model": r"^\s*reviewer_model\s*:",
        "second_model": r"^\s*second_model\s*:",
        "second_provider": r"^\s*second_provider\s*:",
        "review_model": r"^\s*review_model\s*:",
        "reviewer_llm": r"^\s*reviewer_llm\s*:",
        "llm_secondary": r"^\s*secondary\s*:",
    }
    found = {}
    for name, pat in patterns.items():
        m = re.search(pat, cfg, re.M)
        found[name] = bool(m)
    # second_review_policy 是"何时需要双审"的开关，不是"用哪个模型"
    policy = re.search(r"^\s*second_review_policy\s*:\s*(\S+)", cfg, re.M)
    return {
        "reviewer_config_keys_found": {k: v for k, v in found.items() if v},
        "reviewer_config_exists": any(found.values()),
        "second_review_policy": policy.group(1) if policy else "(未配置，默认 high_risk)",
        "note": "second_review_policy 只决定'是否需要双审'，不提供模型",
    }


def list_models() -> dict:
    """2) 本机可用模型清单（不读取、不输出密钥）。"""
    p = Path(os.path.expanduser("~/.workbuddy/models.json"))
    if not p.is_file():
        return {"config_exists": False, "count": 0, "models": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"config_exists": True, "error": f"{type(exc).__name__}: {exc}",
                "count": 0, "models": []}
    items = data if isinstance(data, list) else [data]
    models = [{"id": m.get("id"), "vendor": m.get("vendor"),
               "url_host": _host(m.get("url", ""))}
              for m in items if isinstance(m, dict)]
    return {"config_exists": True, "count": len(models), "models": models,
            "distinct_ids": len({m["id"] for m in models})}


def _host(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1) if m else ""


def check_code_path() -> dict:
    """3) 代码里第二模型从哪里注入。"""
    runner = _read(ROOT / "ttauto" / "scheduler" / "runner.py")
    reviewer = _read(ROOT / "content_quality" / "independent_reviewer.py")
    orch = _read(ROOT / "content_quality" / "orchestrator.py")

    hits = []
    for i, line in enumerate(runner.splitlines(), 1):
        if "second_reviewer" in line:
            hits.append({"file": "ttauto/scheduler/runner.py", "line": i,
                         "text": line.strip()[:100]})
    for i, line in enumerate(orch.splitlines(), 1):
        if "second_reviewer is None" in line or "SECOND_REVIEW_UNAVAILABLE" in line:
            hits.append({"file": "content_quality/orchestrator.py", "line": i,
                         "text": line.strip()[:100]})
    avail = []
    for i, line in enumerate(reviewer.splitlines(), 1):
        if "def available" in line or "generator_model" in line and "==" in line:
            avail.append({"file": "content_quality/independent_reviewer.py",
                          "line": i, "text": line.strip()[:100]})
    injected_none = bool(re.search(r"second_reviewer\s*=\s*None", runner))
    return {
        "runner_injects_second_reviewer": hits,
        "runner_passes_none": injected_none,
        "availability_logic": avail,
        "request_path": "content_quality/independent_reviewer.py::SecondReviewer.review",
    }


def probe_same_model_rejected() -> dict:
    """4) 强行把同一个模型当复审者，看系统是否拒绝（这是最关键的一条）。

    如果系统在这种情况下仍然"复审通过"，那说明独立复审是假的。
    """
    from content_quality.independent_reviewer import SecondReviewer

    out = {}
    # a) 完全没有客户端
    rv = SecondReviewer(None, generator_model="deepseek-v4-pro",
                        generator_provider="openai_compatible")
    out["no_client"] = {"available": rv.available,
                        "reason": rv.unavailable_reason()}

    # b) 用一个"模型名与 provider 都与生成侧相同"的替身
    class _Spec:
        model = "deepseek-v4-pro"
        provider = "openai_compatible"

    class _Client:
        spec = _Spec()

        def chat(self, *a, **kw):      # 故意实现，若被调用就说明校验形同虚设
            raise AssertionError("同一模型的复审请求不应该被发出")

    rv2 = SecondReviewer(_Client(), generator_model="deepseek-v4-pro",
                         generator_provider="openai_compatible")
    out["same_model"] = {"available": rv2.available,
                         "reason": rv2.unavailable_reason()}

    # c) 真的调用 review()，确认它返回 ERROR 而不是伪造的"已复审"
    from content_quality.models import ReviewContext
    from ttauto.writer import ContentDraft

    ctx = ReviewContext(
        content_id="v33-probe", content_type="micro_post", version=1,
        draft=ContentDraft(content_type="micro_post", title="探针标题",
                           body="这是一段用于验证复审可用性判定的探针正文。" * 6,
                           opening="探针导语。"))
    res = rv2.review(ctx)
    out["review_result"] = {
        "status": res.status,
        "error": res.error,
        "codes": [f.code for f in res.findings],
        "passed": res.passed,
        "note": "status=ERROR 且 passed=False 表示没有被伪造成通过",
    }
    return out


def check_audit_model_calls() -> dict:
    """5) 历史审核记录里到底调了几次模型。"""
    root = ROOT / "data" / "review"
    files = sorted(root.glob("*/v*.json")) if root.is_dir() else []
    total_calls = 0
    real_calls = 0
    per_record = []
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        calls = d.get("model_calls") or []
        total_calls += len(calls)
        real = [c for c in calls if not c.get("simulated")]
        real_calls += len(real)
        per_record.append({
            "content_id": d.get("content_id"),
            "version": d.get("version"),
            "decision": d.get("final_decision"),
            "model_calls": len(calls),
            "real_model_calls": len(real),
            "reviewer_results": d.get("reviewer_results"),
        })
    return {"records": len(files), "total_model_calls": total_calls,
            "real_model_calls": real_calls, "per_record": per_record}


def main() -> int:
    report = {
        "step1_config": check_config_keys(),
        "step2_models": list_models(),
        "step3_code_path": check_code_path(),
        "step4_same_model_probe": probe_same_model_rejected(),
        "step5_audit_calls": check_audit_model_calls(),
    }

    m = report["step2_models"]
    a = report["step5_audit_calls"]
    verdict = {
        "available_model_count": m.get("distinct_ids", 0),
        "reviewer_configured": report["step1_config"]["reviewer_config_exists"],
        "real_second_model_calls": a["real_model_calls"],
        "meets_requirement_of_3_real_calls": a["real_model_calls"] >= 3,
    }
    report["verdict"] = verdict

    if "--json" in sys.argv:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("=" * 68)
        print("§1 第二模型真实调用核验")
        print("=" * 68)
        print(f"[1] 配置里的第二模型键 : "
              f"{report['step1_config']['reviewer_config_keys_found'] or '无'}")
        print(f"    second_review_policy : {report['step1_config']['second_review_policy']}")
        print(f"[2] 本机可用模型       : {m['count']} 个 → "
              f"{[x['id'] for x in m['models']]}")
        print(f"[3] 运行器注入方式     : second_reviewer=None → "
              f"{report['step3_code_path']['runner_passes_none']}")
        p = report["step4_same_model_probe"]
        print(f"[4] 同模型强行当复审   : available={p['same_model']['available']} "
              f"理由={p['same_model']['reason']}")
        print(f"    真发一次 review()   : status={p['review_result']['status']} "
              f"codes={p['review_result']['codes']} passed={p['review_result']['passed']}")
        print(f"[5] 历史审核记录       : {a['records']} 条，"
              f"模型调用合计 {a['total_model_calls']} 次（真实 {a['real_model_calls']} 次）")
        print("-" * 68)
        print(f"结论：真实第二模型调用 {verdict['real_second_model_calls']} 次，"
              f"满足'至少 3 条'= {verdict['meets_requirement_of_3_real_calls']}")
        print("=" * 68)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
