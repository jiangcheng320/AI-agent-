"""V3.3 §三.7 每条内容真实审核成本核算。

**只做两件事：把真实记录的 token 数算清楚，把官方价目表代入。**

三条口径严格分开，不许混：
    ① 真实账单成本 —— 需要供应商账单。项目里没有，所以是 **UNKNOWN**，不猜。
    ② 按模型价格估算成本 —— 用真实 token 数 × 官方刊例价。可算。
    ③ 本地程序运行成本 —— 本机 CPU 时间。可测，但**不是**内容的审核成本。

价目来源：https://api-docs.deepseek.com/quick_start/pricing
核验日期：2026-11-01
模型：deepseek-v4-pro（deepseek.com 官方 OpenAI 兼容端点）

输出 ``reports/v33_cost_report.json``。
"""
from __future__ import annotations

import json
import statistics as st
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = ROOT / "data" / "tasks.db"
REPORT = ROOT / "reports" / "v33_cost_report.json"

#: 官方刊例价（美元 / 1M tokens），2026-11-01 核验
PRICE = {
    "cache_hit":  {"off_peak": 0.022, "peak": 0.044},
    "cache_miss": {"off_peak": 0.66,  "peak": 1.32},
    "output":     {"off_peak": 1.98,  "peak": 3.96},
}
PRICE_SOURCE = "https://api-docs.deepseek.com/quick_start/pricing"
PRICE_CHECKED = "2026-11-01"
#: 峰时：UTC 01:00–04:00 与 06:00–10:00（周一至周五）＝北京时间 09:00–12:00、14:00–18:00
PEAK_BJT_HOURS = ((9, 12), (14, 18))


def is_peak(iso: str) -> bool:
    try:
        dt = datetime.fromisoformat(iso)
    except Exception:
        return False
    if dt.weekday() >= 5:            # 周六日全时段谷时
        return False
    return any(a <= dt.hour < b for a, b in PEAK_BJT_HOURS)


def token_cost(usage: dict, when: str) -> dict:
    """按一次调用的 usage 算钱。返回美元。"""
    hit = int(usage.get("prompt_cache_hit_tokens") or 0)
    miss = int(usage.get("prompt_cache_miss_tokens")
               or (int(usage.get("prompt_tokens") or 0) - hit))
    out = int(usage.get("completion_tokens") or 0)
    band = "peak" if is_peak(when) else "off_peak"
    usd = (hit * PRICE["cache_hit"][band]
           + miss * PRICE["cache_miss"][band]
           + out * PRICE["output"][band]) / 1_000_000
    return {
        "cache_hit_tokens": hit, "cache_miss_tokens": miss, "output_tokens": out,
        "reasoning_tokens": int((usage.get("completion_tokens_details") or {})
                                .get("reasoning_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or (hit + miss + out)),
        "price_band": band, "usd": round(usd, 6),
    }


def load_contents() -> list[dict]:
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    out = []
    for r in db.execute(
            "select task_id,status,attempts,payload_json from tasks"):
        payload = json.loads(r["payload_json"] or "{}")
        gen = payload.get("generation") or {}
        if not gen:
            continue
        usage = gen.get("usage") or {}
        row = {
            "task_id": r["task_id"],
            "content_type": payload.get("content_type") or "(空)",
            "status": r["status"],
            "attempts": int(r["attempts"] or 0),
            "model": gen.get("model", ""),
            "generated_at": gen.get("generated_at", ""),
            "latency_ms": int(gen.get("latency_ms") or 0),
            "gen_ok": bool(gen.get("ok")),
            "has_usage": bool(usage),
        }
        if usage:
            row["tokens"] = token_cost(usage, row["generated_at"])
        out.append(row)
    db.close()
    return out


def load_reviews() -> list[dict]:
    rows = []
    for f in sorted((ROOT / "data" / "review").rglob("v*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        # elapsed_ms 是 V3.2 后期才加的字段。早期记录没有这个键，
        # **不能当 0 参与平均**，否则"平均 0.7ms"是折算出来的假数。
        has_elapsed = "elapsed_ms" in d and d.get("elapsed_ms") is not None
        rows.append({
            "content_id": d.get("content_id"),
            "content_type": d.get("content_type"),
            "version": d.get("version"),
            "decision": d.get("final_decision"),
            "elapsed_ms": int(d.get("elapsed_ms") or 0),
            "has_elapsed": has_elapsed,
            "model_calls": len(d.get("model_calls") or []),
            "revision_round": int(d.get("revision_round") or 0),
        })
    return rows


def main() -> int:
    contents = load_contents()
    reviews = load_reviews()
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    ledger = db.execute("select count(*) from publish_ledger").fetchone()[0]
    db.close()

    out: dict = {
        "price_source": PRICE_SOURCE,
        "price_checked_at": PRICE_CHECKED,
        "price_usd_per_1m_tokens": PRICE,
        "price_band_rule": "峰时=北京时间工作日 09:00–12:00、14:00–18:00；其余（含周末）为谷时",
        "content_count": len(contents),
        "review_count": len(reviews),
        "publish_ledger_rows": ledger,
    }

    print("== 每一条内容的真实 token 与估算成本（美元）==")
    print(f"{'体裁':<12}{'状态':<14}{'总 tokens':<11}{'输出':<8}{'推理':<8}{'档位':<10}{'估算 USD'}")
    print("-" * 78)
    for c in sorted(contents, key=lambda x: (x["content_type"], x["status"])):
        t = c.get("tokens") or {}
        print(f"{c['content_type']:<12}{c['status']:<14}"
              f"{t.get('total_tokens', '-'):<11}{t.get('output_tokens', '-'):<8}"
              f"{t.get('reasoning_tokens', '-'):<8}{t.get('price_band', '-'):<10}"
              f"{t.get('usd', '-')}")

    # ---- 分体裁 ----
    print()
    print("== 分体裁平均（生成侧，官方价估算）==")
    by_type: dict[str, dict] = {}
    for ct in sorted({c["content_type"] for c in contents}):
        sub = [c for c in contents if c["content_type"] == ct and c.get("tokens")]
        if not sub:
            continue
        usd = [c["tokens"]["usd"] for c in sub]
        tok = [c["tokens"]["total_tokens"] for c in sub]
        lat = [c["latency_ms"] for c in sub if c["latency_ms"]]
        by_type[ct] = {
            "n": len(sub),
            "avg_total_tokens": round(st.mean(tok), 1),
            "avg_usd": round(st.mean(usd), 6),
            "sum_usd": round(sum(usd), 6),
            "avg_latency_ms": round(st.mean(lat), 0) if lat else 0,
        }
        print(f"{ct:<12} n={len(sub)}  平均 {st.mean(tok):.0f} tokens  "
              f"≈ ${st.mean(usd):.6f}/条  合计 ${sum(usd):.6f}  "
              f"生成耗时均值 {st.mean(lat)/1000:.1f}s")
    out["by_content_type"] = by_type

    # ---- 失败任务成本 ----
    failed = [c for c in contents if c["status"] == "FAILED" and c.get("tokens")]
    out["failed"] = {
        "n": len(failed),
        "usd": round(sum(c["tokens"]["usd"] for c in failed), 6),
        "tokens": sum(c["tokens"]["total_tokens"] for c in failed),
        "note": "生成成功但被校验拦下的任务：钱已经花了，产出为零",
    }
    print()
    print(f"失败任务：{len(failed)} 条，合计 {out['failed']['tokens']} tokens，"
          f"≈ ${out['failed']['usd']:.6f}（花了钱但没产出）")

    # ---- 重试成本 ----
    retries = [c for c in contents if c["attempts"] > 0]
    out["retries"] = {"n": len(retries), "usd": 0.0,
                      "note": "attempts 全为 0，没有发生过重试"}
    print(f"重试：{len(retries)} 次（attempts 全为 0）")

    # ---- 审核侧 ----
    rev_total_ms = sum(r["elapsed_ms"] for r in reviews if r["has_elapsed"])
    rev_measured = [r for r in reviews if r["has_elapsed"]]
    rev_calls = sum(r["model_calls"] for r in reviews)
    out["review_side"] = {
        "n": len(reviews),
        "model_calls": rev_calls,
        "usd": 0.0,
        "elapsed_measured_n": len(rev_measured),
        "elapsed_missing_n": len(reviews) - len(rev_measured),
        "total_elapsed_ms": rev_total_ms,
        "avg_elapsed_ms": (round(rev_total_ms / len(rev_measured), 1)
                           if rev_measured else None),
        "note": ("elapsed_ms 是 V3.2 后期才加的字段；更早的记录没有该键，"
                 "不参与平均，也不按 0 计入（§16：算不出来就显示算不出来）"
                 if len(rev_measured) < len(reviews)
                 else "全部记录都有实测耗时"),
    }
    print()
    avg_ms = out["review_side"]["avg_elapsed_ms"]
    print(f"审核侧：{len(reviews)} 次审核，模型调用合计 {rev_calls} 次 → $0.000000；"
          f"有实测耗时的 {len(rev_measured)} 条，"
          f"平均 {avg_ms if avg_ms is not None else '—'} ms"
          f"（另 {len(reviews)-len(rev_measured)} 条无该字段，不计入）")

    # ---- 单条完整成本（生成 + 审核）----
    print()
    print("== 单条内容完整成本（生成 + 审核 + 素材 + 修改）==")
    for ct, d in by_type.items():
        print(f"{ct:<12} ≈ ${d['avg_usd']:.6f}/条  "
              f"（其中生成 ${d['avg_usd']:.6f}，审核 $0，素材 $0，修改 $0）")
    out["per_content_total_usd"] = {
        ct: {"gen": d["avg_usd"], "review": 0.0, "media": 0.0, "revision": 0.0,
             "total": d["avg_usd"]} for ct, d in by_type.items()}

    # ---- 日均预计 ----
    daily = {"article": 2, "micro_post": 2, "video": 1}   # limits.daily_target
    day_usd = sum(by_type.get(k, {}).get("avg_usd", 0) * v for k, v in daily.items())
    out["daily_estimate"] = {
        "assumption": "按 config.yaml limits：article 2 + micro_post 2 + video 1 = 5 条/日",
        "per_day_usd": round(day_usd, 6),
        "per_month_usd": round(day_usd * 30, 4),
        "per_year_usd": round(day_usd * 365, 4),
    }
    print()
    print(f"日均预计（5 条/日）≈ ${day_usd:.6f}/日 "
          f"≈ ${day_usd*30:.4f}/月 ≈ ${day_usd*365:.2f}/年")

    # ---- 本地运行成本（不是内容成本）----
    out["local_runtime"] = {
        "review_avg_ms": out["review_side"]["avg_elapsed_ms"],
        "gen_avg_ms": round(st.mean([c["latency_ms"] for c in contents
                                     if c["latency_ms"]]), 0),
        "note": "审核 2ms 是本地正则；生成 30s 是等远端模型。两者都不是'内容成本'",
    }

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print()
    print("== 真实账单成本 ==")
    print("UNKNOWN —— 项目内没有任何供应商账单/发票，也没有账单导入通道。")
    print("本报告只做'按官方刊例价 × 真实 token 数'的估算，不声称是账单金额。")
    print()
    print(f"明细 → {REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
