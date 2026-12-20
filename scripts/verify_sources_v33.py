"""V3.3 §2 核验：抽查 20 条内容来源，**真实访问**并分层判定。

为什么必须是"分层"而不是一个通过/失败：

    链接能打开  ≠  页面真实存在  ≠  来源身份可信  ≠  来源内容支持该事实

    一条 3 周前的热点，URL 永远返回 200（榜单接口本身是活的），
    但它已经不在这份榜单里了 —— 这时"可访问"成立、"支持事实"不成立。
    把四层压成一个布尔值，就会把这种情况报成"来源核验通过"。

输出四层判定：
    L1 url_reachable        TCP/TLS/HTTP 能拿到响应
    L2 page_exists          返回的是真实内容（状态 200 且 body 非空/结构化）
    L3 source_trustworthy   来源是平台官方接口而非第三方转载站
    L4 supports_claim       当前来源内容仍能支撑该条目的具体事实主张

用法：
    python scripts/verify_sources_v33.py [--limit 20] [--json] [--write]

**只读**：不写数据库、不改任务状态、不下载任何素材文件。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TZ = timezone.utc
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

ENDPOINT_TOUTIAO = "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"
ENDPOINT_DOUYIN = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"

#: 认定为"平台官方接口"的域名白名单（L3）
TRUSTED_HOSTS = ("toutiao.com", "iesdouyin.com", "douyin.com", "bytedance.com")


# --------------------------------------------------------------------- 采集
def _now() -> str:
    return datetime.now(TZ).astimezone().isoformat(timespec="seconds")


def fetch(url: str, *, timeout: int = 15) -> Dict[str, Any]:
    """发一次 GET，返回结构化结果。异常不抛，如实记录。"""
    import requests

    rec: Dict[str, Any] = {
        "url": url, "accessed_at": _now(), "http_status": None,
        "final_url": "", "elapsed_ms": 0, "body_len": 0,
        "content_type": "", "error": "", "text": "",
    }
    t0 = time.time()
    try:
        r = requests.get(url, headers={"User-Agent": UA,
                                       "Accept": "application/json,text/html,*/*"},
                         timeout=timeout, allow_redirects=True)
        rec["http_status"] = r.status_code
        rec["final_url"] = r.url
        rec["body_len"] = len(r.content or b"")
        rec["content_type"] = r.headers.get("Content-Type", "")
        rec["text"] = r.text if len(r.content or b"") < 3_000_000 else ""
    except Exception as exc:                      # 网络层失败也要留证据
        rec["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
    rec["elapsed_ms"] = int((time.time() - t0) * 1000)
    return rec


def host_of(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return (m.group(1) if m else "").lower()


def extract_title(html: str) -> str:
    if not html:
        return ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1)).strip()[:200]


def extract_published(html: str) -> str:
    """尽力抽取发布时间。抽不到就返回空串 —— **不猜**。"""
    if not html:
        return ""
    pats = [
        r'"publish_time"\s*:\s*"([^"]{8,40})"',
        r'"publishTime"\s*:\s*"([^"]{8,40})"',
        r'property="article:published_time"\s+content="([^"]{8,40})"',
        r'"create_time"\s*:\s*"([^"]{8,40})"',
    ]
    for p in pats:
        m = re.search(p, html)
        if m:
            return m.group(1)
    return ""


# --------------------------------------------------------------------- 待查样本
def pick_tasks(limit: int = 20) -> List[Dict[str, Any]]:
    db = ROOT / "data" / "tasks.db"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=8)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT task_id, source, source_url, trend_id, title, content_type,"
            " status, payload_json FROM tasks"
            " WHERE source_url <> '' ORDER BY created_at DESC").fetchall()
    finally:
        con.close()

    picked: List[Dict[str, Any]] = []
    seen = set()
    # 先按来源轮转取样，保证两个来源都覆盖到
    by_source: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        d = dict(r)
        p = {}
        try:
            p = json.loads(d.get("payload_json") or "{}")
        except ValueError:
            p = {}
        d["payload"] = p
        d["hot_value"] = p.get("hot_value")
        d["rank"] = p.get("rank")
        d["collected_at"] = p.get("collected_at") or ""
        d["cluster_id"] = (p.get("extra") or {}).get("cluster_id") or d.get("trend_id")
        by_source.setdefault(d.get("source") or "unknown", []).append(d)

    sources = sorted(by_source)
    i = 0
    while len(picked) < limit and any(by_source[s] for s in sources):
        s = sources[i % len(sources)]
        if by_source[s]:
            item = by_source[s].pop(0)
            key = (s, item.get("trend_id") or item.get("title"))
            if key not in seen:
                seen.add(key)
                picked.append(item)
        i += 1
    return picked


# --------------------------------------------------------------------- 核验
def verify_one(task: Dict[str, Any], boards: Dict[str, Any]) -> Dict[str, Any]:
    source = task.get("source") or ""
    claim_title = task.get("title") or ""
    trend_id = str(task.get("trend_id") or "")
    cluster_id = str(task.get("cluster_id") or "")
    claim_hot = task.get("hot_value")

    rec: Dict[str, Any] = {
        "task_id": task.get("task_id"),
        "content_type": task.get("content_type"),
        "task_status": task.get("status"),
        "collected_at": task.get("collected_at"),
        "source": source,
        "original_url": task.get("source_url") or "",
        "claim": {
            "title": claim_title,
            "hot_value": claim_hot,
            "rank": task.get("rank"),
            "trend_id": trend_id,
        },
        "L1_url_reachable": False,
        "L2_page_exists": False,
        "L3_source_trustworthy": False,
        "L4_supports_claim": False,
        "http_status": None,
        "final_url": "",
        "page_title": "",
        "page_published_at": "",
        "evidence_text": "",
        "matched_item": None,
        "failure_reason": "",
    }

    # ---- L1 / L2：来源接口本身是否可达且返回真实结构化内容
    board = boards.get(source) or {}
    rec["http_status"] = board.get("http_status")
    rec["final_url"] = board.get("final_url") or ""
    rec["L1_url_reachable"] = bool(board.get("http_status") == 200)
    items = board.get("items") or []
    rec["L2_page_exists"] = bool(rec["L1_url_reachable"] and items)
    if not rec["L1_url_reachable"]:
        rec["failure_reason"] = f"来源接口不可达：{board.get('error') or 'HTTP 非 200'}"
        return rec
    if not items:
        rec["failure_reason"] = "来源接口可达但返回内容为空/结构不符"
        return rec

    # ---- L3：来源身份是否可信（官方接口域名）
    rec["L3_source_trustworthy"] = host_of(rec["final_url"] or rec["original_url"]).endswith(
        TRUSTED_HOSTS)

    # ---- L4：当前榜单里还能不能找到这条，且标题/热度对得上
    hit = None
    for it in items:
        if source == "toutiao_hot_board":
            if cluster_id and str(it.get("id")) == cluster_id:
                hit = it
                break
        else:
            if claim_title and str(it.get("word") or "") == claim_title:
                hit = it
                break
    if hit is None:
        rec["failure_reason"] = ("当前榜单中已找不到该条目（热点已下榜，"
                                 "无法再为该条目的具体事实提供支撑）")
        return rec

    rec["matched_item"] = hit
    rec["evidence_text"] = str(hit.get("title") or hit.get("word") or "")
    rec["L4_supports_claim"] = bool(
        rec["evidence_text"] and claim_title
        and (rec["evidence_text"] == claim_title
             or claim_title in rec["evidence_text"]
             or rec["evidence_text"] in claim_title))

    # 榜单热度是否仍一致（不一致不一定算错，热度本来会变，但必须记下来）
    live_hot = hit.get("hot_value")
    if claim_hot is not None and live_hot is not None:
        rec["hot_value_claim"] = claim_hot
        rec["hot_value_live"] = live_hot
        rec["hot_value_changed"] = str(claim_hot) != str(live_hot)

    # ---- 详情页：取最终跳转、页面标题、发布时间
    detail = hit.get("url") or ""
    if detail:
        page = fetch(detail)
        rec["detail"] = {
            "url": detail, "http_status": page["http_status"],
            "final_url": page["final_url"], "elapsed_ms": page["elapsed_ms"],
            "error": page["error"],
        }
        rec["page_title"] = extract_title(page.get("text") or "")
        rec["page_published_at"] = extract_published(page.get("text") or "")
        if page["http_status"] != 200:
            rec["failure_reason"] = (rec["failure_reason"] + "；" if rec["failure_reason"]
                                     else "") + f"详情页 HTTP {page['http_status']}"

    if not rec["L4_supports_claim"] and not rec["failure_reason"]:
        rec["failure_reason"] = "找到条目但标题与记录不一致"
    return rec


def load_board(source: str) -> Dict[str, Any]:
    url = ENDPOINT_TOUTIAO if source == "toutiao_hot_board" else ENDPOINT_DOUYIN
    page = fetch(url)
    out: Dict[str, Any] = {
        "endpoint": url, "http_status": page["http_status"],
        "final_url": page["final_url"], "error": page["error"],
        "elapsed_ms": page["elapsed_ms"], "items": [],
    }
    if page["http_status"] == 200 and page.get("text"):
        try:
            data = json.loads(page["text"])
        except ValueError as exc:
            out["error"] = f"JSON 解析失败：{exc}"
            return out
        if source == "toutiao_hot_board":
            for it in data.get("data") or []:
                out["items"].append({
                    "id": it.get("ClusterId"), "title": it.get("Title"),
                    "hot_value": it.get("HotValue"), "url": it.get("Url"),
                })
        else:
            for it in data.get("word_list") or []:
                out["items"].append({
                    "id": it.get("word"), "word": it.get("word"),
                    "hot_value": it.get("hot_value"), "url": "",
                })
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--control", type=int, default=0,
                    help="正向对照：把当前榜单前 N 条当作'刚采集的任务'来核验，"
                         "用于证明 L4 判定逻辑本身没有坏（否则 0/20 无法解释）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()

    boards = {}
    if args.control:
        # 正向对照：所有条目都取自当前榜单，理应 100% 命中。
        tasks = []
        for s in ("toutiao_hot_board", "douyin_billboard_word"):
            boards[s] = load_board(s)
            time.sleep(0.6)
            items = (boards[s].get("items") or [])[: args.control]
            for it in items:
                tasks.append({
                    "task_id": f"control-{s}-{it.get('id')}",
                    "source": s, "source_url": boards[s]["endpoint"],
                    "trend_id": str(it.get("id") or ""),
                    "cluster_id": str(it.get("id") or ""),
                    "title": it.get("title") or it.get("word"),
                    "hot_value": it.get("hot_value"),
                    "rank": None, "collected_at": _now(),
                    "content_type": "control", "status": "CONTROL",
                })
        print(f"[正向对照] 取当前榜单前 {args.control} 条 × 2 个来源，"
              f"共 {len(tasks)} 条，预期 L4 全部命中")
    else:
        tasks = pick_tasks(args.limit)
        for s in {t.get("source") for t in tasks}:
            if s:
                boards[s] = load_board(s)
                time.sleep(0.6)

    results = []
    for t in tasks:
        results.append(verify_one(t, boards))
        time.sleep(0.4)          # 对平台客气一点，不并发轰

    layers = {
        "L1_url_reachable": sum(1 for r in results if r["L1_url_reachable"]),
        "L2_page_exists": sum(1 for r in results if r["L2_page_exists"]),
        "L3_source_trustworthy": sum(1 for r in results if r["L3_source_trustworthy"]),
        "L4_supports_claim": sum(1 for r in results if r["L4_supports_claim"]),
    }
    report = {
        "generated_at": _now(),
        "sample_size": len(results),
        "boards": {k: {kk: vv for kk, vv in v.items() if kk != "items"}
                   for k, v in boards.items()},
        "board_item_counts": {k: len(v.get("items") or []) for k, v in boards.items()},
        "layers": layers,
        "results": results,
    }

    if args.write:
        out = ROOT / "reports" / "v33_source_verification.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {out}")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print("=" * 78)
    print(f"§2 来源真实核验（样本 {len(results)} 条，{report['generated_at']}）")
    print("=" * 78)
    for k, v in boards.items():
        print(f"  接口 {k}: HTTP {v['http_status']} | 条目 {len(v.get('items') or [])} "
              f"| {v['final_url'][:60]} {('| ' + v['error']) if v['error'] else ''}")
    print("-" * 78)
    print(f"{'#':>2} {'来源':<20} {'L1':>3}{'L2':>4}{'L3':>4}{'L4':>4}  说明")
    for i, r in enumerate(results, 1):
        f = lambda b: "✓" if b else "✗"
        print(f"{i:>2} {(r['source'] or '')[:20]:<20} "
              f"{f(r['L1_url_reachable']):>3}{f(r['L2_page_exists']):>4}"
              f"{f(r['L3_source_trustworthy']):>4}{f(r['L4_supports_claim']):>4}  "
              f"{(r['claim']['title'] or '')[:22]} | {r['failure_reason'][:34]}")
    print("-" * 78)
    print(f"L1 链接可访问 {layers['L1_url_reachable']}/{len(results)} | "
          f"L2 页面存在 {layers['L2_page_exists']}/{len(results)} | "
          f"L3 来源可信 {layers['L3_source_trustworthy']}/{len(results)} | "
          f"L4 支持事实 {layers['L4_supports_claim']}/{len(results)}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
