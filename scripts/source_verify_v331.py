#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.3.1 §五：事实来源核验升级 + 六类语义反转，跑在 **20 条真实任务**上。

复用而非重写
------------
抓取、编码探测、TLS 降级、覆盖率判定全部沿用 ``scripts/source_verify_final_v33.py``
（那一版已经踩完了 6 个真缺陷：定长切块假阴性、CA 包缺失、JS 渲染页、
编码猜错、疑问式标题、证书主机名不匹配）。本轮**只加一层**：

    §五 要求"不得只依赖字符覆盖率" → 在覆盖率判定之后再加一道语义反转判定。

两种判定并列记录，谁覆盖谁写清楚
--------------------------------
``coverage_verdict``   只看字符覆盖率得到的结论（V3.3 的做法）
``reversal_excerpt``   主张 vs **证据摘录**（覆盖率挑出的那句）的六类语义判定
``reversal_full``      主张 vs **整页文本**的六类语义判定
``final_verdict``      两者的合并结果
``coverage_overridden`` 覆盖率结论被语义层推翻时为 true —— **这就是"只看覆盖率"会犯的错**

合并规则（写死，便于核对）
--------------------------
1. 摘录级 REVERSAL  → ``CONTRADICTED``（意思真的反了，最高优先级）
2. 整页级 REVERSAL  → ``SEMANTIC_REVIEW``（长文里正负极都出现，不敢直接判死，转人工）
3. 摘录级 AMBIGUOUS → ``SEMANTIC_REVIEW``
4. 其余             → 沿用覆盖率结论

为什么摘录优先于整页：整页 4 万字里"夺冠"和"无缘冠军"很可能同时出现（不同段落讲
不同场次），拿整页做极性判定必然退化成"极性不明"。摘录是覆盖率挑出的、与主张
重合度最高的那句，才是"对应到具体主张"的证据。

证据摘录由 ``judge()`` 产出，本脚本**不改**它的挑句逻辑——那是 V3.3 已验证过的部分。

用法::

    PY="C:/Users/zzj/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
    "$PY" scripts/source_verify_v331.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import semantic_reversal as sr  # noqa: E402

from scripts.source_verify_final_v33 import (  # noqa: E402
    CANDIDATES, COV_PARTIAL, COV_SUPPORTED, SSL_SOURCE, claim_core, extract_claims,
    fetch, host_kind, judge, load_tasks,
)

TZ = timezone(timedelta(hours=8))
OUT = ROOT / "reports" / "v331_source_verification.json"

#: 覆盖率结论的"五分类"（§五 要求判断的五种结果）。
#: 把 V3.3 的 6 个取值映射到 5 类，映射表本身就写进报告，避免读者对不上号。
FIVE_CLASS = {
    "SUPPORTED": "1_SUPPORTED",
    "PARTIALLY_SUPPORTED": "2_PARTIALLY_SUPPORTED",
    "UNSUPPORTED": "3_UNSUPPORTED",
    "CONTRADICTED": "4_CONTRADICTED",
    "SOURCE_UNAVAILABLE": "5_SOURCE_UNAVAILABLE",
    "SOURCE_UNRENDERABLE": "5_SOURCE_UNAVAILABLE",   # 够不着证据，归入同一类
    "NO_FACTUAL_CLAIM": "0_NOT_APPLICABLE",          # 无事实主张，不参与统计
    "SEMANTIC_REVIEW": "4_CONTRADICTED",             # 语义层发现极性冲突，按矛盾处理
}


def accessibility(page: dict) -> str:
    """可达性三态。**不把"没抓成"说成"页面没有证据"。**"""
    if page["error"]:
        return "FETCH_FAILED"
    if page["http_status"] >= 400 or page["http_status"] == 0:
        return "HTTP_ERROR"
    if len(page["text"].strip()) < 200:
        return "NOT_RENDERABLE"
    return "ACCESSIBLE"


def compare_with_human(human: str, final: str) -> tuple[bool, str, str]:
    """把系统的最终结论与已有的人工结论对齐，并**说明是哪一种不一致**。

    不做"模糊匹配凑一致"。五种情形分开记：

    ``AGREE``                 结论相同（含 SUPPORTED_WITH_QUALIFICATION 视为 SUPPORTED）
    ``SYSTEM_MORE_CONSERVATIVE`` 系统比人更严（人工说 SUPPORTED，系统指出语义/覆盖率问题）
    ``SYSTEM_MORE_LENIENT``   系统比人更松（这是**真正需要警惕**的方向）
    ``SYSTEM_CANNOT_ACCESS``  系统够不着证据（渲染/抓取问题），既不算对也不算错
    ``CRITERION_DIFFERS``     评判口径不同，无法直接比
    """
    if not human:
        return False, "", ""
    if human == final:
        return True, "AGREE", "结论相同"
    if human == "SUPPORTED_WITH_QUALIFICATION" and final in ("SUPPORTED",
                                                             "PARTIALLY_SUPPORTED"):
        return True, "AGREE", "人工的『有条件支持』与系统结论一致"
    if final in ("SOURCE_UNAVAILABLE", "SOURCE_UNRENDERABLE"):
        return False, "SYSTEM_CANNOT_ACCESS", "系统未取到可读正文，属『够不着』而非判错"
    if human.startswith("SUPPORTED") and final in (
            "CONTRADICTED", "SEMANTIC_REVIEW", "PARTIALLY_SUPPORTED",
            "UNSUPPORTED"):
        return False, "SYSTEM_MORE_CONSERVATIVE", "系统比人工更严格"
    if human == "PARTIALLY_SUPPORTED" and final == "SUPPORTED":
        return False, "SYSTEM_MORE_LENIENT", "系统比人工更宽松（需要警惕的方向）"
    return False, "CRITERION_DIFFERS", f"人工={human}，系统={final}"


def merge(coverage_verdict: str, rev_excerpt: dict, rev_full: dict) -> tuple[str, str]:
    """按模块 docstring 的四条规则合并，返回 (final_verdict, 依据说明)。"""
    if rev_excerpt.get("verdict") == sr.VERDICT_REVERSAL:
        return "CONTRADICTED", "摘录级语义反转（优先级最高）"
    if rev_full.get("verdict") == sr.VERDICT_REVERSAL:
        return "SEMANTIC_REVIEW", "整页级语义反转，长文极性冲突，转人工"
    if rev_excerpt.get("verdict") == sr.VERDICT_AMBIGUOUS:
        return "SEMANTIC_REVIEW", "摘录级极性不明，转人工"
    return coverage_verdict, "沿用覆盖率结论（语义层未推翻）"


def main() -> int:
    if not CANDIDATES.exists():
        print(f"缺少候选来源清单：{CANDIDATES}", file=sys.stderr)
        return 2
    cand = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    by_task = {c["task_id"]: c for c in cand.get("tasks", [])}

    if SSL_SOURCE == "UNVERIFIED":
        print("警告：CA 包不可用，本次抓取未校验 TLS\n", file=sys.stderr)

    tasks = load_tasks(20)
    records = []
    for t in tasks:
        claim = extract_claims(t["title"])[0]
        item = {
            "task_id": t["task_id"], "title": t["title"],
            "discovery_source": {"kind": "A_discovery", "source": t["source"],
                                 "url": t["source_url"]},
            "claim": {"claim_id": claim["claim_id"], "claim_text": claim["claim_text"],
                      "claim_core": claim["claim_core"],
                      "claim_type": claim["claim_type"],
                      "key_numbers": claim["key_numbers"],
                      "location": "title"},
        }

        if claim["claim_type"] == "non_factual":
            item.update({"final_verdict": "NO_FACTUAL_CLAIM", "five_class": "0_NOT_APPLICABLE",
                         "coverage_verdict": "NO_FACTUAL_CLAIM",
                         "reversal_excerpt": {}, "reversal_full": {},
                         "coverage_overridden": False,
                         "reason": "标题是情绪/生活方式短语，没有可核验的事实主张"})
            records.append(item)
            print(f"[{t['title'][:20]:<22}] NO_FACTUAL_CLAIM")
            continue

        c = by_task.get(t["task_id"])
        if not c or not c.get("fact_source_url"):
            item.update({"final_verdict": "SOURCE_UNAVAILABLE",
                         "five_class": "5_SOURCE_UNAVAILABLE",
                         "coverage_verdict": "SOURCE_UNAVAILABLE",
                         "reversal_excerpt": {}, "reversal_full": {},
                         "coverage_overridden": False,
                         "accessibility": "NO_CANDIDATE",
                         "reason": (c or {}).get("note") or "本轮未检索到可信事实来源"})
            records.append(item)
            print(f"[{t['title'][:20]:<22}] SOURCE_UNAVAILABLE  无候选来源")
            continue

        url = c["fact_source_url"]
        page = fetch(url)
        cov_verdict, excerpt, cov_reason, cov, spans = judge(claim, page)
        acc = accessibility(page)

        # ---- §五 新增的一层：语义反转 ----
        # 用**完整标题**而不是 claim_core：claim_core 会剥掉"冲冠/冲刺冠军"这类
        # 被当作"疑问尾巴"的片段，而语义极性恰恰藏在这些词里。
        # （实例：「郑钦文中网冲冠」剥完只剩"郑钦文中网"，极性词没了 → 检测不到）
        scope = claim["claim_text"]
        rev_ex = sr.summarize(sr.detect(scope, excerpt)) if excerpt else {
            "verdict": sr.VERDICT_NONE, "groups_checked": list(sr.GROUP_ORDER),
            "groups_with_markers": [], "reversals": [], "ambiguous": [],
            "unsupported": [], "supported": []}
        rev_full = sr.summarize(sr.detect(scope, page.get("text", ""))) if page.get("text") else {
            "verdict": sr.VERDICT_NONE, "groups_checked": list(sr.GROUP_ORDER),
            "groups_with_markers": [], "reversals": [], "ambiguous": [],
            "unsupported": [], "supported": []}

        final, basis = merge(cov_verdict, rev_ex, rev_full)
        overridden = final != cov_verdict

        item.update({
            "final_verdict": final,
            "five_class": FIVE_CLASS.get(final, "3_UNSUPPORTED"),
            "coverage_verdict": cov_verdict,
            "coverage": round(cov, 4),
            "match_spans": spans,
            "reversal_excerpt": rev_ex,
            "reversal_full_verdict": rev_full.get("verdict"),
            "reversal_full_reversals": rev_full.get("reversals"),
            "coverage_overridden": overridden,
            "merge_basis": basis,
            "accessibility": acc,
            "fact_source": {
                "kind": host_kind(url), "url": url,
                "final_url": page["final_url"], "page_title": page["title"],
                "publisher": c.get("publisher", ""),
                "published_at": c.get("published_at", ""),
                "accessed_at": page["requested_at"],
                "http_status": page["http_status"],
                "encoding_used": page["encoding_used"],
                "tls_verified": page["tls_verified"],
                "tls_fallback_reason": page["tls_fallback_reason"],
                "evidence_excerpt": excerpt,
                "error": page["error"],
            },
            "reason": (rev_ex["reversals"][0]["reason"]
                       if rev_ex.get("reversals") else cov_reason),
            "human_note": c.get("note", ""),
        })
        if c.get("human_verdict"):
            agree, kind, note = compare_with_human(c["human_verdict"], final)
            item["human_verdict"] = c["human_verdict"]
            item["human_verdict_reason"] = c.get("human_verdict_reason", "")
            item["auto_agrees_with_human"] = agree
            item["agreement_kind"] = kind
            item["agreement_note"] = note

        records.append(item)
        flag = "  ⟵覆盖率被推翻" if overridden else ""
        print(f"[{t['title'][:20]:<22}] cov={cov_verdict:<20} sem={rev_ex['verdict']:<12}"
              f" final={final:<20} cov={cov:.0%}{flag}")

    def n(pred):
        return sum(1 for r in records if pred(r))

    summary = {
        "tasks": len(records),
        "fact_sources_distinct": len({r["fact_source"]["url"]
                                      for r in records if r.get("fact_source")}),
        "accessible": n(lambda r: r.get("accessibility") == "ACCESSIBLE"),
        "fetch_failed": n(lambda r: r.get("accessibility") == "FETCH_FAILED"),
        "http_error": n(lambda r: r.get("accessibility") == "HTTP_ERROR"),
        "not_renderable": n(lambda r: r.get("accessibility") == "NOT_RENDERABLE"),
        "five_class": {
            k: n(lambda r, k=k: r["five_class"] == k)
            for k in ("0_NOT_APPLICABLE", "1_SUPPORTED", "2_PARTIALLY_SUPPORTED",
                      "3_UNSUPPORTED", "4_CONTRADICTED", "5_SOURCE_UNAVAILABLE")
        },
        "coverage_overridden": n(lambda r: r.get("coverage_overridden")),
        "coverage_overridden_ids": [r["task_id"] for r in records
                                    if r.get("coverage_overridden")],
        "semantic_groups_checked": list(sr.GROUP_ORDER),
        "semantic_reversal_found": n(
            lambda r: bool((r.get("reversal_excerpt") or {}).get("reversals"))),
        "human_reviewed": n(lambda r: bool(r.get("human_verdict"))),
        "auto_agrees_with_human": n(lambda r: r.get("auto_agrees_with_human") is True),
        "auto_disagrees_with_human": n(
            lambda r: r.get("auto_agrees_with_human") is False),
        "agreement_kinds": {
            k: n(lambda r, k=k: r.get("agreement_kind") == k)
            for k in ("AGREE", "SYSTEM_MORE_CONSERVATIVE", "SYSTEM_MORE_LENIENT",
                      "SYSTEM_CANNOT_ACCESS", "CRITERION_DIFFERS")
        },
        "system_more_lenient_ids": [
            r["task_id"] for r in records
            if r.get("agreement_kind") == "SYSTEM_MORE_LENIENT"],
        "thresholds": {"supported": COV_SUPPORTED, "partial": COV_PARTIAL},
        "tls_verified": SSL_SOURCE != "UNVERIFIED",
    }
    payload = {
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "candidates_file": str(CANDIDATES.relative_to(ROOT)),
        "method": ("覆盖率判定（沿用 V3.3 source_verify_final_v33）+ 六类语义反转"
                   "（本轮新增）。两者并列记录，合并规则见脚本 docstring。"),
        "five_class_map": FIVE_CLASS,
        "semantic_table": {k: {"label": v["label"],
                               "pos": list(v["pos"]), "neg": list(v["neg"]),
                               "strong": list(v["strong"])}
                           for k, v in sr.TABLE.items()},
        "semantic_context_rules": {
            "CHAMPION": {"neg": [{"prefix": p, "suffix": s, "window": w, "label": lb}
                                 for p, s, w, lb in v["neg"]]}
            for k, v in sr._CONTEXT.items()},
        "summary": summary,
        "records": records,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print()
    print(f"汇总：{json.dumps(summary, ensure_ascii=False)}")
    print(f"→ {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
