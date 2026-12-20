"""Convert authorized, normalized Chinese CSVs to a local work review. No network."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, time, timedelta
from io import StringIO
import json
from pathlib import Path
import re
import sys
import sqlite3

from .evidence_audit import _read, _digest, _decode
from .finance import _date, _text
from .metrics import _instant
from .operations import _offset
from .operations_work_review import review_works

COUNTERS = dict(zip(("展现量", "阅读量", "播放量", "点赞量", "评论量", "转发量", "收藏量"),
                    ("impressions", "reads", "plays", "likes", "comments", "shares", "favorites")))
TRAFFIC = ("账号ID", "作品ID", "体裁", "采样时间")
LEDGER = ("账号ID", "作品ID", "日期", "来源", "流水号", "类别", "状态", "金额元")
TYPES = {"文章": "article", "微头条": "micro_post", "视频": "video"}
STATES = {"实账": "actual", "估算": "estimated", "未知": "unknown"}
KINDS = {"收入": "revenue", "成本": "cost"}
LINK_FIELDS = ("账号ID", "任务ID", "稿件版本ID", "草稿SHA256", "作品ID", "体裁",
               "发布状态", "发布时间", "回执证据")
LINK_STATES = {"已发布": "PUBLISHED", "审核中": "PENDING", "未知": "UNKNOWN", "未发布": "NOT_PUBLISHED"}


def _rows(raw, required, optional=()):
    reader = csv.reader(StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    header = next(reader, [])
    if (len(header) != len(set(header)) or not set(required) <= set(header)
            or set(header) - set(required) - set(optional)):
        raise ValueError("表头缺失、重复或含未定义列")
    count = 0
    for cells in reader:
        if not cells:
            continue
        if len(cells) != len(header) or any(v != v.strip() or not v.isprintable() for v in cells):
            raise ValueError(f"第 {reader.line_num} 行列数或字符异常")
        count += 1
        yield reader.line_num, dict(zip(header, cells))
    if not count:
        raise ValueError("空表无法用于经营复盘")


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w][\w.:-]{0,127}", value) or re.fullmatch(
            r"[0-9]+(?:\.[0-9]+)?[eE][+-]?[0-9]+|[0-9]+\.[0-9]+", value):
        raise ValueError("ID 或流水号无效，请按文本保留原值")
    return value


def _amount(value, state):
    if state == "unknown" and not value:
        return None
    if state == "unknown" or not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,2})?", value):
        raise ValueError("金额应为非负元，最多两位小数，未知时留空")
    whole, _, fraction = value.partition(".")
    return int(whole) * 100 + int(fraction.ljust(2, "0"))


def _hash_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("草稿哈希无效")
    return value


def _manual_links(manifest_path, raw, account, stop):
    """Join operator observations to a completed local batch, not platform verification."""
    path = Path(manifest_path)
    manifest_bytes = _read(path)
    manifest = _decode(manifest_bytes)
    if (not isinstance(manifest, dict) or manifest.get("schema") != "draft-export-v1"
            or manifest.get("real_publish_executed") is not False
            or not isinstance(manifest.get("items"), list)
            or type(manifest.get("count")) is not int
            or manifest["count"] != len(manifest["items"]) or not manifest["count"]):
        raise ValueError("草稿版本清单无效")
    items = {}
    for item in manifest["items"]:
        if not isinstance(item, dict):
            raise ValueError("草稿清单条目无效")
        tid = _id(item.get("task_id", ""))
        revision = _id(item.get("revision_id", ""))
        sha = _hash_id(item.get("draft_sha256"))
        _hash_id(item.get("snapshot_sha256"))
        kind = item.get("content_type")
        if kind not in TYPES.values() or tid in items:
            raise ValueError("草稿清单任务重复或体裁无效")
        expected_name = f"{kind}-{_digest(tid.encode())[:24]}.md"
        if item.get("file_name") != expected_name or _digest(_read(path.parent / expected_name)) != sha:
            raise ValueError("草稿文件缺失或字节与导出清单不符")
        items[tid] = (revision, sha, kind, _instant(item.get("exported_at")), item["snapshot_sha256"])
    links, works = {}, set()
    for n, row in _rows(raw, LINK_FIELDS):
        try:
            if row["账号ID"] != account:
                raise ValueError("账号不一致")
            tid, state = _id(row["任务ID"]), LINK_STATES[row["发布状态"]]
            revision, sha, kind = _id(row["稿件版本ID"]), _hash_id(row["草稿SHA256"]), TYPES[row["体裁"]]
            if tid in links or tid not in items or items[tid][:3] != (revision, sha, kind):
                raise ValueError("任务重复或版本、草稿、体裁未匹配")
            work = _id(row["作品ID"]) if row["作品ID"] else None
            if work is not None and work in works:
                raise ValueError("同一作品ID重复关联")
            if state == "PUBLISHED":
                published = _instant(row["发布时间"])
                if work is None or not items[tid][3] <= published < stop:
                    raise ValueError("已发布声明须有作品ID，时间不得早于导出且须早于核算截止")
            elif row["发布时间"]:
                raise ValueError("未确认发布时不得填写发布时间")
            ref = _text(row["回执证据"], "回执证据")
            if work is not None:
                works.add(work)
            links[tid] = {"task_id": tid, "revision_id": revision, "draft_sha256": sha,
                          "snapshot_sha256": items[tid][4],
                          "work_id": work, "content_type": kind, "declared_status": state,
                          "published_at": row["发布时间"] or None, "receipt_evidence_ref": ref,
                          "platform_identity_verified": False, "action_authorized": False}
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"作品关联第 {n} 行：{exc}") from exc
    return {"manifest_sha256": _digest(manifest_bytes), "work_links_sha256": _digest(raw),
            "links": links}


def convert(traffic, ledger, *, account, start, end, revenue_evidence=None, cost_evidence=None,
            draft_manifest=None, work_links=None,
            spend_db=None, spend_queue=None, spend_objects=None, spend_envelope=None):
    """Input bytes remain untouched. Coverage and work links remain operator declarations."""
    _id(account)
    zone = _offset("+08:00")
    begin = datetime.combine(_date(start), time.min, tzinfo=zone)
    stop = datetime.combine(_date(end) + timedelta(days=1), time.min, tzinfo=zone)
    if (draft_manifest is None) != (work_links is None):
        raise ValueError("草稿版本清单与作品关联表须同时提供")
    linkage = _manual_links(draft_manifest, work_links, account, stop) if draft_manifest is not None else None
    links = linkage["links"] if linkage else {}
    confirmed = {r["work_id"]: r for r in links.values() if r["declared_status"] == "PUBLISHED"}
    attribution = []
    coverage = {}
    for kind, ref in (("revenue", revenue_evidence), ("cost", cost_evidence)):
        coverage[kind] = {"complete": ref is not None}
        if ref is not None:
            coverage[kind]["evidence_ref"] = _text(ref, "coverage evidence")
    money = dict(schema="finance-v1", account_id=account, currency="CNY", start=start, end=end,
                 accounting_offset="+08:00", records=[], coverage=coverage)
    stats = dict(schema="metrics-v1", account_id=account, source="local-csv",
                 start=begin.isoformat(), end=stop.isoformat(), snapshots=[])
    for raw, fields, optional in ((traffic, TRAFFIC, COUNTERS), (ledger, LEDGER, ("任务ID",))):
        ref = "sha256:" + _digest(raw)
        for n, row in _rows(raw, fields, optional):
            try:
                if row["账号ID"] != account:
                    raise ValueError("账号不一致")
                if fields == TRAFFIC:
                    counts = {}
                    for key, name in COUNTERS.items():
                        value = row.get(key)
                        if value:
                            if not re.fullmatch(r"[0-9]{1,20}", value):
                                raise ValueError("累计值无效")
                            counts[name] = int(value)
                    if not counts:
                        raise ValueError("缺少累计指标")
                    stamp = row["采样时间"]
                    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+08:00", stamp):
                        raise ValueError("需要明确的东八区采样时间")
                    observed = _instant(stamp)
                    work = _id(row["作品ID"])
                    ctype = TYPES[row["体裁"]]
                    if work in confirmed and confirmed[work]["content_type"] != ctype:
                        raise ValueError("流量体裁与作品关联不一致")
                    if (work in confirmed and any(counts.values())
                            and observed < _instant(confirmed[work]["published_at"])):
                        raise ValueError("作品发布时间之前已有非零流量，需核对作品ID和时间")
                    stats["snapshots"].append(dict(account_id=account, source=stats["source"],
                        work_id=work, content_type=ctype,
                        observed_at=stamp, cumulative=counts, evidence_ref=ref))
                else:
                    state = STATES[row["状态"]]
                    kind = KINDS[row["类别"]]
                    work = _id(row["作品ID"]) if row["作品ID"] else None
                    tid = _id(row["任务ID"]) if row.get("任务ID") else None
                    if kind == "revenue" and work in confirmed:
                        published = _instant(confirmed[work]["published_at"]).astimezone(zone)
                        if _date(row["日期"]) < published.date():
                            raise ValueError("收入日期早于作品发布日，需核对作品ID和时间")
                    record = dict(account_id=account, source=_text(row["来源"], "来源"),
                        work_id=work, date=row["日期"], record_id=_id(row["流水号"]), kind=kind,
                        state=state, amount_fen=_amount(row["金额元"], state), evidence_ref=ref)
                    if tid is not None:
                        if kind != "cost":
                            raise ValueError("任务ID仅用于成本归属")
                        link = links.get(tid)
                        target = link["work_id"] if link and link["declared_status"] == "PUBLISHED" else None
                        if work is not None and work != target:
                            raise ValueError("成本作品ID与任务关联冲突或未确认")
                        record.update(work_id=target, task_id=tid)
                        attribution.append({"task_id": tid, "work_id": target, "record_id": record["record_id"],
                                            "source": record["source"], "state": state,
                                            "amount_fen": record["amount_fen"],
                                            "evidence_ref": ref,
                                            "status": "declared_link" if target else "unallocated"})
                    money["records"].append(record)
            except (ValueError, KeyError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else "体裁、类别或状态无效"
                label = "流量" if fields == TRAFFIC else "账单"
                raise ValueError(f"{label}第 {n} 行，{reason}") from exc
    spend_inputs = (spend_db, spend_queue, spend_objects, spend_envelope)
    spend_report = None
    if any(v is not None for v in spend_inputs):
        if not all(v is not None for v in spend_inputs):
            raise ValueError("费用归集需要同时提供预算库、队列库、账单证据目录和预算编号")
        from .spend_costs import period_costs
        costs, spend_report = period_costs(spend_db, spend_queue, spend_objects,
            account=account, envelope=spend_envelope, start=start, end=end, links=links)
        # Reconciliation rejects duplicate provider/bill IDs across both sources.
        money["records"].extend(costs)
        if spend_report["unresolved_count"]:
            # An undated or unresolved charge could belong anywhere in the
            # requested period. Never let a coverage claim hide it.
            coverage["cost"]["complete"] = False
        for r in costs:
            if "task_id" in r:
                attribution.append({"task_id": r["task_id"], "work_id": r["work_id"],
                    "record_id": r["record_id"], "source": r["source"], "state": r["state"],
                    "amount_fen": r["amount_fen"], "evidence_ref": r["evidence_ref"],
                    "status": "declared_link" if r["work_id"] else "unallocated"})
    for kind, declaration in coverage.items():
        if declaration["complete"] and not any(r["kind"] == kind for r in money["records"]):
            raise ValueError("不能用缺少该类别的账单声明完整覆盖")
    review = review_works(money, stats)
    if spend_report is not None:
        review["local_spend_costs"] = spend_report
    if linkage is not None or attribution:
        for row in review["works"]:
            row["manual_work_link"] = confirmed.get(row["work_id"])
        review["local_task_attribution"] = {
            "manifest_sha256": linkage["manifest_sha256"] if linkage else None,
            "work_links_sha256": linkage["work_links_sha256"] if linkage else None,
            "links": list(links.values()), "cost_rows": attribution,
            "linked_cost_rows": sum(r["status"] == "declared_link" for r in attribution),
            "unallocated_task_cost_rows": sum(r["status"] == "unallocated" for r in attribution),
            "platform_identity_verified": False, "receipt_authenticity_verified": False,
            "action_authorized": False,
        }
    return {"schema": "local-csv-review-v1", "finance": money, "metrics": stats, "review": review}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traffic", type=Path)
    parser.add_argument("ledger", type=Path)
    for name in ("account", "start", "end"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--revenue-evidence")
    parser.add_argument("--cost-evidence")
    parser.add_argument("--draft-manifest", type=Path, help="本地导出的 draft-manifest.json")
    parser.add_argument("--work-links", type=Path, help="人工核对的作品关联 CSV，不代表平台认证")
    parser.add_argument("--spend-db", type=Path, help="已授权的离线预算库副本")
    parser.add_argument("--spend-queue", type=Path, help="同一批任务的队列库副本")
    parser.add_argument("--spend-objects", type=Path, help="本地账单证据目录")
    parser.add_argument("--spend-envelope", help="预算编号")
    parser.add_argument("--include-inputs", action="store_true", help="同时输出标准化账单和流量快照")
    args = vars(parser.parse_args(argv))
    full = args.pop("include_inputs")
    try:
        if args["work_links"] is not None:
            args["work_links"] = _read(args["work_links"])
        result = convert(_read(args.pop("traffic")), _read(args.pop("ledger")), **args)
        print(json.dumps(result if full else result["review"], ensure_ascii=False, indent=2, allow_nan=False))
        return 0 if result["review"]["account_declared_reconciled_net_fen"] is not None else 1
    except (ValueError, OSError, TypeError, OverflowError, RecursionError, csv.Error, sqlite3.Error) as exc:
        print(f"无法导入，{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
