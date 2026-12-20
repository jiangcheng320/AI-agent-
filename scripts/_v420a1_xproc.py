"""V4.2-A.1：DPAPI 密钥的跨进程 / 跨重启验证（ACL 收紧之后）。

分两阶段，**两次独立调用 = 两棵独立进程树**，模拟"完全退出再重新启动"：

    python scripts/_v420a1_xproc.py --phase write   --work reports/v420a1_work
    python scripts/_v420a1_xproc.py --phase verify  --work reports/v420a1_work

``write``：在**测试库**里写入一条带长期封签的官方证据记录，然后退出。
``verify``：一个全新进程只读打开同一个库，重新计算指纹并验证封签。

同时验证三条边界：

1. 同一个密钥目录 → 新进程能验通过（跨进程可用性）；
2. 换一个密钥目录（等价于"别的环境"）→ 新进程验不过（不通用）；
3. 密钥目录里放一个损坏的密钥文件 → 拒绝，而不是"跳过验签"。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
CASE_A = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"
NOTICE_GUO = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
EXCERPT = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协原"
           "党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")
NOTICE_ROW_KEY = "evidence"


def _paths(work: Path) -> Dict[str, Path]:
    return {
        "db": work / "xproc.db",
        "marker": work / "xproc.db.ttauto-test",
        "manifest": work / "xproc-manifest.json",
        "result": work / "xproc-result.json",
    }


def phase_write(work: Path) -> Dict[str, Any]:
    from datetime import datetime, timedelta, timezone

    from ttauto import db_guard
    from ttauto.queue import status as st
    from ttauto.queue import topic_review
    from ttauto.queue.store import TaskQueue

    from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL
    from _seed_helpers import seed_official_notice

    work.mkdir(parents=True, exist_ok=True)
    files = _paths(work)
    if files["db"].exists():
        files["db"].unlink()

    role = db_guard.role_of(files["db"])
    if role != "test":
        db_guard.mark_as_test(files["db"])
    queue = TaskQueue(files["db"], busy_timeout_ms=3000)
    queue.init_db()
    try:
        notice = seed_official_notice(
            queue, title=NOTICE_GUO, entity="郭永航", role="副主席",
            url=GUO_URL, published_at="2026-11-02T14:30:00+08:00", excerpt=EXCERPT)
        now = datetime.now(timezone(timedelta(hours=8)))
        payload = {
            "title": CASE_A, "source": TRUSTED_SOURCE,
            "adapter_key": TRUSTED_ADAPTER, "source_url": TRUSTED_URL,
            "trend_id": "tr-xproc", "hot_value": 100000, "rank": 1,
            "collected_at": now.isoformat(), "extra": {},
        }
        task, _ = queue.create_task(
            task_type="hotspot", dedup_key="xproc-1", title=CASE_A,
            source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-xproc",
            payload=payload, status=st.COLLECTED)
        record = topic_review.ensure(queue, task)
        rows = queue.list_official_evidence(task_id=task.task_id) \
            if hasattr(queue, "list_official_evidence") else []
        detail = (rows[0].get("detail") if rows else {}) or {}
        manifest = {
            "db": str(files["db"]),
            "db_role": db_guard.role_of(files["db"]),
            "task_id": task.task_id,
            "event_id": notice.get("event_id"),
            "review_status": record.get("status"),
            "evidence_verified": record.get("evidence_verified"),
            "notice_fingerprint_in_detail": detail.get("notice_fingerprint", ""),
            "notice_attestation_in_detail": detail.get("notice_attestation", ""),
            "seal_kid": detail.get("seal_kid", ""),
            "attestation_error": detail.get("attestation_error", ""),
            "write_pid": os.getpid(),
        }
    finally:
        queue.close()
    files["manifest"].write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def phase_verify(work: Path) -> Dict[str, Any]:
    import tempfile

    from content_quality import evidence_linkage as el
    from content_quality import official_trust as trust
    from content_quality import seal_key
    from ttauto.queue.store import TaskQueue

    files = _paths(work)
    manifest = json.loads(files["manifest"].read_text(encoding="utf-8"))
    kid_now = seal_key.status()
    db_sha_before = hashlib.sha256(files["db"].read_bytes()).hexdigest()

    # ---- 0) 用**生产同一条读取路径**把记录读回来（不是从 manifest 读）
    #   `_SEALED_FIELDS` 里包含 official_source_url / evidence_excerpt / claim_code /
    #   involved_entity / fingerprint，自己按列名拼会漏字段导致 MAC 对不上；
    #   这里直接调 `get_official_notice`，保证与盖章时看到的 dict 同构。
    queue = TaskQueue(files["db"], busy_timeout_ms=3000)
    try:
        notice = queue.get_official_notice(manifest["event_id"])
        ev_rows = queue.list_official_evidence(task_id=manifest["task_id"])
    finally:
        queue.close()
    assert notice, "数据库里找不到通报行 —— 落库失败"
    assert ev_rows, "数据库里找不到证据行 —— 落库失败"
    ev_row = ev_rows[0]
    detail = (ev_row.get("detail") or {})
    db_attestation = str(detail.get("notice_attestation") or "")
    db_fp = str(detail.get("notice_fingerprint") or "")
    db_sha_after = hashlib.sha256(files["db"].read_bytes()).hexdigest()

    recomputed = el.notice_fingerprint(notice)
    same_key = trust.verify_attestation(dict(notice, **{trust.SEAL_KEY: db_attestation}))

    # ---- 2) 换一个密钥目录：应当验不过
    other = Path(tempfile.mkdtemp(prefix="ttauto-otherkey-"))
    old_env = os.environ.get(seal_key.ENV_KEY_DIR)
    os.environ[seal_key.ENV_KEY_DIR] = str(other)
    seal_key.reset_cache()
    try:
        other_key = trust.verify_attestation(dict(notice, **{trust.SEAL_KEY: db_attestation}))
        other_kid = seal_key.status().get("kids")
    finally:
        if old_env is None:
            os.environ.pop(seal_key.ENV_KEY_DIR, None)
        else:
            os.environ[seal_key.ENV_KEY_DIR] = old_env
        seal_key.reset_cache()

    # ---- 3) 损坏的密钥文件：应当拒绝（在独立临时目录里造，不碰生产密钥）
    broken = Path(tempfile.mkdtemp(prefix="ttauto-brokenkey-"))
    (broken / "seal.key.json").write_text("{not json", encoding="utf-8")
    os.environ[seal_key.ENV_KEY_DIR] = str(broken)
    seal_key.reset_cache()
    try:
        broken_res = trust.verify_attestation(dict(notice, **{trust.SEAL_KEY: db_attestation}))
    finally:
        if old_env is None:
            os.environ.pop(seal_key.ENV_KEY_DIR, None)
        else:
            os.environ[seal_key.ENV_KEY_DIR] = old_env
        seal_key.reset_cache()

    result = {
        "verify_pid": os.getpid(),
        "write_pid": manifest["write_pid"],
        "different_process": os.getpid() != manifest["write_pid"],
        "db": manifest["db"],
        "db_sha256_before": db_sha_before,
        "db_sha256_after": db_sha_after,
        "db_unmodified_by_verify": db_sha_before == db_sha_after,
        "read_path": "TaskQueue.get_official_notice / list_official_evidence",
        "evidence_row_found": True,
        "notice_row_found": True,
        "evidence_result_in_db": ev_row.get("verification_result"),
        "evidence_checked_at": ev_row.get("checked_at"),
        "notice_fingerprint_in_db": notice.get("fingerprint"),
        "attestation_in_db_matches_manifest": db_attestation == manifest["notice_attestation_in_detail"],
        "seal_key_path": kid_now.get("path"),
        "seal_kid_now": list((kid_now.get("kids") or {}).keys()),
        "seal_kid_at_write": manifest["seal_kid"],
        "seal_kid_in_db": str(detail.get("seal_kid") or ""),
        "kid_stable": manifest["seal_kid"] in (kid_now.get("kids") or {}),
        "attestation_present": bool(db_attestation),
        "fingerprint_present": bool(db_fp),
        "fingerprint_recomputed_matches": recomputed == notice.get("fingerprint"),
        "same_keyring_verify": list(same_key),
        "other_keyring_verify": list(other_key),
        "other_keyring_kids": other_kid,
        "broken_keyfile_verify": list(broken_res),
    }
    result["verdict"] = {
        "cross_process_ok": same_key[0] is True and result["different_process"],
        "attestation_persisted": result["attestation_in_db_matches_manifest"],
        "fingerprint_ok": result["fingerprint_recomputed_matches"],
        "verify_wrote_nothing": result["db_unmodified_by_verify"],
        "foreign_keyring_refused": other_key[0] is False,
        "broken_keyfile_refused": broken_res[0] is False,
        "kid_stable": result["kid_stable"],
    }
    result["verdict"]["all_ok"] = all(result["verdict"].values())
    files["result"].write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["write", "verify"], required=True)
    ap.add_argument("--work", default=str(ROOT / "reports" / "v420a1_work"))
    ap.add_argument("--spawn-child", action="store_true",
                    help="在子进程里再验一次（证明同一密钥在多进程可用）")
    args = ap.parse_args()
    work = Path(args.work)

    if args.phase == "write":
        out = phase_write(work)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    out = phase_verify(work)
    if args.spawn_child:
        # 用**脚本文件 + 同样的参数**起一个真正独立的子进程（不 exec 源码，避免递归歧义）
        child = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()),
             "--phase", "verify", "--work", str(work)],
            capture_output=True, text=True, timeout=300, cwd=str(ROOT))
        out["grandchild"] = {
            "returncode": child.returncode,
            "stdout_tail": (child.stdout or "")[-1200:],
            "stderr_tail": (child.stderr or "")[-800:],
        }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["verdict"]["all_ok"] else 4


if __name__ == "__main__":
    raise SystemExit(main())
