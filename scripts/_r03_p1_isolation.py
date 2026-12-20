"""V4.1.4-R03 / Phase 1：生产库基线与临时库隔离断言（只读 + 建临时库）。

运行：python scripts/_r03_p1_isolation.py

产出的基线写入 ``reports/_r03_baseline.json``，临时库路径写入
``reports/_r03_env.json`` 供后续 Phase 复用。

本脚本**不写生产库**：所有写操作只发生在临时库上。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入项目模块之前定角色，否则 load_config() 在 import 期读到的是环境默认值
os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ.pop("TTAUTO_DB_ALLOW_PRODUCTION", None)
os.environ.pop("TTAUTO_DB_ALLOW_UNMARKED", None)
os.environ.pop("TTAUTO_DB_PATH", None)

from ttauto import db_guard                       # noqa: E402
from ttauto.queue import TaskQueue                # noqa: E402

REPORTS = ROOT / "reports"
R03_DIR = ROOT / ".workbuddy" / "r03"
TEMP_DB = R03_DIR / "r03-test.db"


def _fail(msg: str) -> None:
    print(f"[FAIL] {msg}")
    raise SystemExit(2)


def _ok(msg: str) -> None:
    print(f"[OK]   {msg}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(path: Path) -> dict:
    """生产库快照：SHA256 + 大小 + 每表 rows/pk/columns（只读）。"""
    return {
        "path": str(path),
        "file_sha256": _sha256(path),
        "size": path.stat().st_size,
        "tables": db_guard.fingerprint(path),
    }


def main() -> int:
    REPORTS.mkdir(exist_ok=True)
    R03_DIR.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------- 1) 生产库基线
    prod = db_guard.PRODUCTION_DB
    if not prod.exists():
        _fail(f"生产库不存在：{prod}")
    print(f"生产库绝对路径：{prod}")
    print(f"存在：{prod.exists()}  大小：{prod.stat().st_size} B")

    base = _snapshot(prod)
    print(f"生产库 SHA256（执行前）：{base['file_sha256']}")

    ident = db_guard.identity(prod)
    if not ident.is_production:
        _fail(f"生产库身份判定异常：{ident.to_dict()}")
    _ok(f"身份判定：role={ident.role}  is_production={ident.is_production}")
    print(f"生产库表：{sorted(base['tables'])}")
    print("生产库行数：" + json.dumps(
        {t: v["rows"] for t, v in base["tables"].items()}, ensure_ascii=False))

    (REPORTS / "_r03_baseline.json").write_text(
        json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    _ok("基线写入 reports/_r03_baseline.json")

    # ---------------------------------------------------------- 2) 临时库
    if TEMP_DB.exists():
        # 上一次运行的残留 —— 删除前先确认它确实不是生产库
        if db_guard.same_file(TEMP_DB, prod):
            _fail("临时库路径与生产库相同，拒绝删除")
        TEMP_DB.unlink()
        print(f"清理上一次残留临时库：{TEMP_DB}")

    marker = db_guard.mark_as_test(TEMP_DB)
    _ok(f"写入测试标记文件：{marker.name}")

    temp_ident = db_guard.identity(TEMP_DB)
    print(f"临时库绝对路径：{temp_ident.path}")
    print(f"临时库角色：{temp_ident.role}")

    # 3) 路径必须不同（规范化比较，不是字符串比较）
    if db_guard.same_file(TEMP_DB, prod):
        _fail("临时库与生产库规范化路径相同 —— 隔离失败，立即停止")
    _ok("临时库路径 ≠ 生产库路径（db_guard.same_file 规范化比较）")

    if temp_ident.role != db_guard.ROLE_TEST:
        _fail(f"临时库角色应为 test，实际 {temp_ident.role}")
    _ok(f"临时库角色 == test（来源：标记文件 {marker.name} 或环境变量）")

    # 生产库角色不能被 test 环境变量污染
    if db_guard.role_of(prod) != db_guard.ROLE_PRODUCTION:
        _fail("生产库角色被 TTAUTO_DB_ROLE=test 污染 —— 生产判定未优先")
    _ok("生产库角色仍为 production（生产判定优先于环境声明）")

    # ---------------------------------------------------------- 4) 守卫拒写生产
    prod_sha_before = base["file_sha256"]
    refused = []
    q_prod = TaskQueue(prod)
    try:
        if not q_prod.read_only:
            _fail("生产库 TaskQueue.read_only 应为 True")
        _ok("生产库 TaskQueue.read_only == True")
        try:
            q_prod.create_task(task_type="hotspot", dedup_key="r03-probe",
                               title="R03 隔离探针（不应写入）")
            _fail("生产库写入竟然成功 —— 隔离开关失效，立即停止")
        except Exception as exc:                   # noqa: BLE001
            refused.append(f"{type(exc).__name__}: {exc}")
            _ok(f"生产库写任务被拒：{type(exc).__name__}")
        try:
            q_prod.save_official_notice({"event_id": "ev-probe",
                                         "adapter_key": "ccdi_notice",
                                         "official_source_url": "https://www.ccdi.gov.cn/probe.html",
                                         "source_url": "https://www.ccdi.gov.cn/probe.html",
                                         "title": "R03 探针"})
            _fail("生产库写通报竟然成功 —— 隔离开关失效，立即停止")
        except Exception as exc:                   # noqa: BLE001
            refused.append(f"{type(exc).__name__}: {exc}")
            _ok(f"生产库写通报被拒：{type(exc).__name__}")
    finally:
        q_prod.close()

    prod_sha_after = _sha256(prod)
    if prod_sha_after != prod_sha_before:
        _fail(f"拒写尝试后生产库 SHA256 变化：{prod_sha_before} → {prod_sha_after}")
    _ok("拒写尝试后生产库 SHA256 未变")

    # ---------------------------------------------------------- 5) 临时库可写
    q_temp = TaskQueue(TEMP_DB).init_db()
    try:
        if q_temp.read_only:
            _fail("临时库应可写，实际 read_only=True")
        _ok("临时库 TaskQueue.read_only == False")
        n = q_temp.conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        print(f"临时库表数量：{n}")
        tables = sorted(r[0] for r in q_temp.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"))
        print(f"临时库表：{tables}")
        for t in ("official_notices", "official_evidence", "tasks", "topic_reviews"):
            if t not in tables:
                _fail(f"临时库缺少表 {t}")
        _ok("临时库结构与生产代码一致（official_notices / official_evidence / tasks / topic_reviews）")
    finally:
        q_temp.close()

    # ---------------------------------------------------------- 6) 落盘环境信息
    env = {
        "production_db": str(prod),
        "production_sha256": base["file_sha256"],
        "production_size": base["size"],
        "temp_db": str(temp_ident.path),
        "temp_db_role": temp_ident.role,
        "temp_marker": str(marker),
        "temp_db_created": True,
        "env_role": os.environ.get("TTAUTO_DB_ROLE", ""),
        "same_file": db_guard.same_file(TEMP_DB, prod),
        "production_write_refused": refused,
        "isolation_ok": True,
    }
    (REPORTS / "_r03_env.json").write_text(
        json.dumps(env, ensure_ascii=False, indent=2), encoding="utf-8")
    _ok("隔离信息写入 reports/_r03_env.json")

    print("\n[PASS] Phase 1：临时库隔离断言全部通过")
    print(f"       生产库 {prod}")
    print(f"       临时库 {temp_ident.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
