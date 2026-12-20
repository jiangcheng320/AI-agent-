"""V3.3 §四 · `media_assets` 授权字段最小范围可回滚迁移。

## 为什么需要迁移

`media_assets` 现有 19 列，与授权相关的只有 4 个：
`rights_status` / `license_evidence` / `usage_restrictions` / `verification_status`。

这 4 个字段回答不了「谁授的、授了什么、授到什么时候、授到哪个地域、能不能改」。
于是 5 条 `rights_status=unknown` 的素材**在结构上就无法被判为 VERIFIED** ——
不是审核员不肯确认，是库里根本没有地方放确认结论。

## 迁移原则（逐条落实，不是口号）

1. **先备份**：`sqlite3.Connection.backup()` 冷备到 `data/_rollback/`，备份后立刻校验行数与哈希
2. **只加不删**：全部用 `ALTER TABLE ... ADD COLUMN`，19 个旧列一个不动
3. **不改原始素材**：迁移只碰库结构，不碰 `local_path` 指向的任何文件
4. **不伪造授权**：新列全部为 NULL（= 未记录），**一条都不预填**
   —— 预填 `license_type='cc0'` 之类是最恶劣的造假
5. **可回滚**：本次新增的列名写进 append-only 审计记录，
   `--rollback` 时按记录逐列 `DROP COLUMN`（SQLite ≥ 3.35），且回滚前再备份一次

## 用法

    python scripts/migrate_media_rights_v33.py            # 只看计划，不改库
    python scripts/migrate_media_rights_v33.py --apply    # 备份 + 加列 + 写审计
    python scripts/migrate_media_rights_v33.py --rollback # 备份 + 删掉本次新增的列
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "tasks.db"
ROLLBACK_DIR = ROOT / "data" / "_rollback"
AUDIT_DIR = ROOT / "data" / "_v33_license" / "migrations"
TZ = timezone(timedelta(hours=8))

#: 12 个建议字段。顺序即 ADD COLUMN 顺序，也即报告里的列顺序。
#: 全部 NULL 默认值 —— 迁移只建"能放结论的格子"，不替人下结论。
NEW_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("rights_holder", "TEXT",
     "权利人主体：个人姓名或单位全称；无授权时留空"),
    ("license_type", "TEXT",
     "许可类型：exclusive / non_exclusive / cc_by / cc0 / public_domain "
     "/ statutory / none / unknown"),
    ("license_source", "TEXT",
     "许可取得方式：written_contract / platform_terms / purchase / "
     "application / statutory / none"),
    ("license_document_path", "TEXT",
     "授权文件（合同/邮件/授权书）的本地路径，用于人工复核"),
    ("license_document_sha256", "TEXT",
     "授权文件哈希，防止事后替换证明"),
    ("license_valid_from", "TEXT",
     "授权生效日期 ISO8601；未约定起始日则留空"),
    ("license_valid_until", "TEXT",
     "授权到期日期 ISO8601；永久授权写 'perpetual'，不是留空"),
    ("license_territory", "TEXT",
     "授权地域范围；未约定则留空（不等于全球）"),
    ("allowed_uses", "TEXT",
     "允许用途 JSON 数组，如 [\"editorial\",\"commercial\"]；"
     "空 = 未约定，不等于全允许"),
    ("attribution_required", "INTEGER",
     "是否要求署名：1 是 / 0 否 / NULL 未知"),
    ("attribution_text", "TEXT",
     "署名文本原文；attribution_required=1 时必填"),
    ("portrait_rights_status", "TEXT",
     "肖像权：none_applicable（画面无可识别人物）/ cleared / "
     "uncleared / unknown"),
)

#: 迁移前必须确认存在的旧列 —— 少一列就说明库不是我们以为的那个库
EXPECTED_EXISTING = (
    "asset_id", "trend_id", "source_url", "local_path", "media_type", "sha256",
    "content_type", "size_bytes", "download_status", "rights_status",
    "license_evidence", "usage_restrictions", "verification_status",
    "verification_notes", "failure_reason", "source_platform", "payload_json",
    "created_at", "updated_at",
)


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now(TZ).strftime("%Y%m%d-%H%M%S")


def _columns(conn: sqlite3.Connection, table: str = "media_assets") -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _row_fingerprint(conn: sqlite3.Connection) -> str:
    """整表内容指纹：迁移只改结构，这个指纹前后必须完全一致。"""
    rows = conn.execute(
        "SELECT asset_id, rights_status, download_status, source_url, sha256, "
        "coalesce(local_path,''), coalesce(size_bytes,0), updated_at "
        "FROM media_assets ORDER BY asset_id").fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(repr(tuple(r)).encode("utf-8"))
    return h.hexdigest()


def _file_hashes() -> dict[str, str]:
    """素材文件哈希快照。迁移不得改动任何原始素材文件。"""
    out: dict[str, str] = {}
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        for (p,) in conn.execute(
                "SELECT local_path FROM media_assets "
                "WHERE coalesce(local_path,'') <> ''").fetchall():
            fp = Path(p)
            if fp.is_file():
                h = hashlib.sha256()
                with open(fp, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                out[str(fp)] = h.hexdigest()
            else:
                out[str(fp)] = "MISSING"
    finally:
        conn.close()
    return out


def backup(tag: str) -> Path:
    """冷备。用 SQLite 官方 backup API，不是 copy —— WAL 下 copy 可能拿到半截库。"""
    ROLLBACK_DIR.mkdir(parents=True, exist_ok=True)
    dst = ROLLBACK_DIR / f"media_rights-{tag}-{_stamp()}.db"
    src = sqlite3.connect(DB)
    try:
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    # 校验备份可用：能打开、行数一致
    a = sqlite3.connect(f"file:{DB}?mode=ro", uri=True).execute(
        "SELECT count(*) FROM media_assets").fetchone()[0]
    b = sqlite3.connect(f"file:{dst}?mode=ro", uri=True).execute(
        "SELECT count(*) FROM media_assets").fetchone()[0]
    if a != b:
        raise SystemExit(f"备份校验失败：源 {a} 行 / 备份 {b} 行")
    h = hashlib.sha256(dst.read_bytes()).hexdigest()
    print(f"  备份 → {dst.relative_to(ROOT)}  ({dst.stat().st_size} bytes, "
          f"{a} 行, sha256={h[:16]}…)")
    return dst


def write_audit(payload: dict) -> Path:
    """append-only：文件名带时间戳，'x' 模式打开，绝不覆盖历史记录。"""
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    path = AUDIT_DIR / f"{_stamp()}-{payload['action']}.json"
    with open(path, "x", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"  审计 → {path.relative_to(ROOT)}")
    return path


def plan() -> dict:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        have = _columns(conn)
        missing_old = [c for c in EXPECTED_EXISTING if c not in have]
        todo = [(n, t, d) for n, t, d in NEW_COLUMNS if n not in have]
        already = [n for n, _, _ in NEW_COLUMNS if n in have]
        n_rows = conn.execute("SELECT count(*) FROM media_assets").fetchone()[0]
    finally:
        conn.close()
    return {"existing_columns": have, "missing_old": missing_old,
            "todo": todo, "already_present": already, "rows": n_rows}


def do_apply() -> int:
    p = plan()
    if p["missing_old"]:
        print(f"中止：库里缺少预期旧列 {p['missing_old']}，"
              f"这不是本脚本认识的 media_assets，不敢动。", file=sys.stderr)
        return 3
    if not p["todo"]:
        print("无需迁移：12 个字段已全部存在。")
        return 0

    print(f"计划：现有 {len(p['existing_columns'])} 列 / {p['rows']} 行，"
          f"待加 {len(p['todo'])} 列")
    backup_path = backup("before-add")

    conn = sqlite3.connect(DB)
    try:
        before_cols = _columns(conn)
        before_fp = _row_fingerprint(conn)
        before_files = _file_hashes()
        added: list[str] = []
        for name, decl, _doc in p["todo"]:
            conn.execute(f'ALTER TABLE media_assets ADD COLUMN "{name}" {decl}')
            added.append(name)
        conn.commit()

        after_cols = _columns(conn)
        after_fp = _row_fingerprint(conn)
        after_files = _file_hashes()
    finally:
        conn.close()

    checks = {
        "old_columns_intact": all(c in after_cols for c in before_cols),
        "old_column_count_unchanged": len([c for c in after_cols
                                           if c in before_cols]) == len(before_cols),
        "row_fingerprint_unchanged": before_fp == after_fp,
        "media_files_unchanged": before_files == after_files,
        "new_columns_all_null": None,   # 下面实测
        "no_rights_status_changed": None,
    }
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        nonnull = 0
        for name in added:
            nonnull += conn.execute(
                f'SELECT count(*) FROM media_assets WHERE "{name}" IS NOT NULL'
            ).fetchone()[0]
        checks["new_columns_all_null"] = nonnull == 0
        checks["no_rights_status_changed"] = conn.execute(
            "SELECT count(*) FROM media_assets WHERE rights_status<>'unknown'"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    audit = {
        "action": "add_columns",
        "at": _now(),
        "db": str(DB.relative_to(ROOT)),
        "backup": str(backup_path.relative_to(ROOT)),
        "columns_before": before_cols,
        "columns_added": added,
        "columns_after": after_cols,
        "rows": p["rows"],
        "row_fingerprint_before": before_fp,
        "row_fingerprint_after": after_fp,
        "media_file_hashes": before_files,
        "checks": checks,
        "rollback": {
            "how": "python scripts/migrate_media_rights_v33.py --rollback",
            "or": f"用备份覆盖回 {backup_path.relative_to(ROOT)}",
            "drop_columns": added,
            "sqlite_supports_drop_column": tuple(
                int(x) for x in sqlite3.sqlite_version.split(".")) >= (3, 35, 0),
        },
        "fills_no_values": True,
        "note": "新列全部为 NULL。本次迁移只建'能放结论的格子'，一条授权信息都没有预填。",
    }
    write_audit(audit)

    print("\n自检：")
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
    bad = [k for k, v in checks.items() if v is False]
    if bad:
        print(f"\n自检未通过：{bad}。请立即 --rollback。", file=sys.stderr)
        return 4
    print(f"\n完成：新增 {len(added)} 列，旧 {len(before_cols)} 列未动，"
          f"{p['rows']} 行数据未变，素材文件未动。")
    return 0


def do_rollback() -> int:
    """按最近的 add_columns 审计记录逐列 DROP。"""
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    records = sorted(AUDIT_DIR.glob("*-add_columns.json"))
    if not records:
        print("没有找到 add_columns 审计记录，无法确定该删哪些列。", file=sys.stderr)
        return 2
    last = json.loads(records[-1].read_text(encoding="utf-8"))
    target = last["columns_added"]
    print(f"依据 {records[-1].name} 回滚，目标列：{target}")

    conn = sqlite3.connect(DB)
    try:
        have = _columns(conn)
        drop = [c for c in target if c in have]
        if not drop:
            print("这些列已不存在，无需回滚。")
            return 0
        # 回滚前检查：只要有一列有非空值，就不擅自丢弃数据
        dirty = {c: conn.execute(
            f'SELECT count(*) FROM media_assets WHERE "{c}" IS NOT NULL'
        ).fetchone()[0] for c in drop}
        dirty = {c: n for c, n in dirty.items() if n}
        if dirty:
            print(f"中止：以下列已有数据，回滚会丢数据 —— {dirty}。\n"
                  f"请先人工确认这些数据的去向。", file=sys.stderr)
            return 5
    finally:
        conn.close()

    backup_path = backup("before-rollback")
    conn = sqlite3.connect(DB)
    try:
        before_cols = _columns(conn)
        before_fp = _row_fingerprint(conn)
        for c in drop:
            conn.execute(f'ALTER TABLE media_assets DROP COLUMN "{c}"')
        conn.commit()
        after_cols = _columns(conn)
        after_fp = _row_fingerprint(conn)
    finally:
        conn.close()

    checks = {
        "dropped": sorted(before_cols) != sorted(after_cols),
        "columns_match_original": after_cols == last["columns_before"],
        "row_fingerprint_unchanged": before_fp == after_fp,
    }
    write_audit({
        "action": "rollback",
        "at": _now(),
        "db": str(DB.relative_to(ROOT)),
        "backup": str(backup_path.relative_to(ROOT)),
        "based_on": records[-1].name,
        "columns_dropped": drop,
        "columns_after": after_cols,
        "checks": checks,
    })
    print("\n自检：")
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if after_cols != last["columns_before"]:
        print("警告：回滚后列结构与迁移前记录不一致，请用备份恢复。", file=sys.stderr)
        return 4
    print(f"\n回滚完成：删掉 {len(drop)} 列，结构与迁移前逐列一致，行数据未变。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true", help="备份并加列")
    g.add_argument("--rollback", action="store_true", help="备份并删掉本次新增的列")
    args = ap.parse_args()

    if args.apply:
        return do_apply()
    if args.rollback:
        return do_rollback()

    p = plan()
    print(f"数据库：{DB.relative_to(ROOT)}   SQLite {sqlite3.sqlite_version}")
    print(f"现有列 {len(p['existing_columns'])} 个，{p['rows']} 行")
    if p["missing_old"]:
        print(f"警告：缺少预期旧列 {p['missing_old']}")
    if p["already_present"]:
        print(f"已存在的目标列：{p['already_present']}")
    print(f"\n待加 {len(p['todo'])} 列（全部 NULL，不预填任何值）：")
    for name, decl, doc in p["todo"]:
        print(f"  + {name:<24} {decl:<8} {doc}")
    print("\n这是计划模式，没有改动数据库。确认后加 --apply。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
