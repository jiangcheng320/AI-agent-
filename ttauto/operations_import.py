"""Import prepared bundles into a shared local evidence store; read audited digests."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from .evidence_audit import _decode, _digest, _read, audit
from .evidence_bundle import MAX_TOTAL_BYTES, _category_extras, _validate_category_objects
from .metrics import METRICS
from .operations_digest import digest
from .operations_history import _check, _connect, archive


def _directory(path):
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("expected existing regular directory")
    return path


def _publish_object(root, sha, raw):
    """Publish a complete object without replacing an existing file."""
    target = root / sha
    if not target.exists() and not target.is_symlink():
        fd, name = tempfile.mkstemp(prefix=".object-", dir=root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(name, target)
            except FileExistsError:
                pass  # Another cooperating importer may have installed it.
        finally:
            Path(name).unlink()
    if _read(target) != raw:
        raise ValueError("shared evidence object differs from bundle")


def import_bundle(history, bundle, object_dir):
    """Audit the bundle, preserve needed objects, then commit archive metadata.

    Directories must be private and stationary. A failed archive transaction
    can leave valid unreferenced objects; never remove possibly shared objects.
    This does not establish platform authenticity or power-loss durability.
    """
    bundle, root = _directory(bundle), _directory(object_dir)
    source = _directory(bundle / "objects")
    fb, mb, manifest_bytes = (_read(bundle / name) for name in
                              ("finance.json", "metrics.json", "manifest.json"))
    manifest = _decode(manifest_bytes)
    report = audit(fb, mb, manifest, source)
    checked = report["local_evidence_audit"]
    if not (checked["all_required_digests_match"] and checked["all_supplied_work_receipts_match"]):
        raise ValueError("bundle evidence audit incomplete")
    mapping = manifest["objects"]
    extras = _category_extras(report, mapping, checked["references"])
    _validate_category_objects(report, mapping, source, extras)
    with closing(_connect(history, "ro")) as db:
        _check(db)
    objects, total = {}, 0
    for sha in sorted(set(mapping.values())):
        raw = _read(source / sha)
        total += len(raw)
        if total > MAX_TOTAL_BYTES or _digest(raw) != sha:
            raise ValueError("invalid or oversized evidence objects")
        target = root / sha
        if target.exists() or target.is_symlink():
            if _read(target) != raw:
                raise ValueError("shared evidence object differs from bundle")
        objects[sha] = raw
    for sha, raw in objects.items():
        _publish_object(root, sha, raw)
    result = archive(history, fb, mb, manifest_bytes, root)
    return {**result, "required_objects": len(objects), "source_authenticity_verified": False,
            "strategy_eligible": False}


def _yuan(fen):
    if fen is None:
        return "未知"
    sign = "-" if fen < 0 else ""
    whole, fraction = divmod(abs(fen), 100)
    return f"{sign}{whole}.{fraction:02d} 元"


def render_digest(report):
    """Human-readable rendering of the freshly audited digest, not raw claims."""
    lines = ["经营摘要（离线、未核验真实平台来源）",
             f"期间：{report['start_date']} 至 {report['end_date']}（{report['accounting_offset']}）",
             f"归档期间：{'完整' if report['archived_period_coverage_complete'] else '有缺口'}",
             f"归档包数：{len(report['bundle_ids'])}"]
    for kind, title in (("revenue", "收入"), ("cost", "成本")):
        data = report["declared_finance_subtotals"][kind]
        lines.append(f"已记录声明实账{title}小计：{_yuan(data['actual_fen'])}；"
                     f"估算{title}小计：{_yuan(data['estimated_fen'])}；"
                     f"未知记录数：{data['unresolved_count'] if data['unresolved_count'] is not None else '未知'}")
    lines.append(f"按输入声明核算的期间余额（未验证）：{_yuan(report['declared_reconciled_net_fen'])}")
    lines.append("流量（仅所提供作品，不代表账号总量）：")
    labels = ("展现", "阅读", "播放", "点赞", "评论", "转发", "收藏")
    for metric, label in zip(METRICS, labels):
        value = report["traffic"][metric]["continuous_supplied_work_delta"]
        lines.append(f"  {label}连续增量：{value if value is not None else '未知'}")
    lines.append(f"缺失区间数：{len(report['missing_intervals'])}；边界异常数：{len(report['boundary_issues'])}")
    lines.append("仅供人工复核；不能作为商业验收、已证实净利润或自主策略依据。")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import")
    for name in ("history", "bundle", "object_dir"):
        imp.add_argument(name, type=Path)
    rep = sub.add_parser("report")
    for name in ("history", "object_dir"):
        rep.add_argument(name, type=Path)
    for name in ("account_id", "start_date", "end_date", "accounting_offset"):
        rep.add_argument(name)
    rep.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            result = import_bundle(args.history, args.bundle, args.object_dir)
            print(json.dumps(result, ensure_ascii=False, allow_nan=False))
            return 0
        result = digest(args.history, args.object_dir, args.account_id, args.start_date,
                        args.end_date, args.accounting_offset)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False) if args.json else render_digest(result))
        return 0 if result["archived_period_coverage_complete"] else 1
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"operations import/report refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
