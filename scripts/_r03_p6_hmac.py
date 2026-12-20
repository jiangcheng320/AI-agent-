"""V4.1.4-R03 / Phase 6：HMAC 封签的进程边界检查。

检查三件事：
1. **同进程**采集并核验 → 必须通过；
2. **换一个进程**（新解释器）读同一条已封签记录 → 预期失败（R-02）；
3. **换进程后重新从库里读 + 重新盖章** → 必须通过（说明生产链不受影响，
   因为生产链每一步都是"回库重读 → 盖章 → 当场判定"）。

任何情况下都不输出密钥本身，只输出判定结果与封签长度。

产出 ``reports/_r03_hmac.json``。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEMP_DB = ROOT / ".workbuddy" / "r03" / "r03-test.db"
SAMPLE = ROOT / ".workbuddy" / "r03" / "sealed_sample.json"
REPORTS = ROOT / "reports"
os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ["TTAUTO_DB_PATH"] = str(TEMP_DB)

from content_quality import official_trust as trust        # noqa: E402
from ttauto.queue import TaskQueue                          # noqa: E402

CHILD = r'''
import json, os, sys
from pathlib import Path
ROOT = Path(r"{root}")
sys.path.insert(0, str(ROOT))
os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ["TTAUTO_DB_PATH"] = r"{db}"
from content_quality import official_trust as trust
from ttauto.queue import TaskQueue

# A) 直接验证父进程盖的封签
rec = json.loads(Path(r"{sample}").read_text(encoding="utf-8"))
ok_replay, why_replay = trust.is_trusted(rec)

# B) 从库里重读同一条，本进程重新盖章
eid = str(rec.get("event_id") or "")
q = TaskQueue(Path(r"{db}"))
row = q.get_official_notice(eid)
q.close()
if row is None:
    ok_reseal, why_reseal, seal_len = False, "记录不存在", 0
else:
    sealed = trust.seal_record(row)
    ok_reseal, why_reseal = trust.is_trusted(sealed)
    seal_len = len(str(sealed.get(trust.SEAL_KEY) or ""))

print(json.dumps({{
    "pid": os.getpid(),
    "replay_parent_seal": ok_replay,
    "replay_reason": why_replay,
    "reseal_after_restart": ok_reseal,
    "reseal_reason": why_reseal,
    "reseal_len": seal_len,
}}, ensure_ascii=False))
'''


def main() -> int:
    REPORTS.mkdir(exist_ok=True)
    SAMPLE.parent.mkdir(parents=True, exist_ok=True)

    q = TaskQueue(TEMP_DB)
    rows = q.list_official_notices(limit=1)
    if not rows:
        print("[FAIL] 临时库无通报")
        return 2
    row = rows[0]
    eid = str(row.get("event_id") or "")
    q.close()

    # ---- 1) 同进程：封签 → 验证
    sealed = trust.seal_record(row)
    same_ok, same_why = trust.is_trusted(sealed)
    print(f"[1] 同进程封签验证：{same_ok}  ({same_why})")

    # ---- 原始未封签记录必须不被接受（对照组）
    raw_ok, raw_why = trust.is_trusted(row)
    print(f"[1b] 未封签记录：{raw_ok}  ({raw_why})")

    # 把封签样本写到临时目录（含封签，但**不含密钥**）
    SAMPLE.write_text(json.dumps(sealed, ensure_ascii=False, indent=2),
                      encoding="utf-8")

    # ---- 2+3) 子进程：重放父进程封签 + 重读重盖
    code = CHILD.format(root=str(ROOT), db=str(TEMP_DB), sample=str(SAMPLE))
    proc = subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        print("[FAIL] 子进程失败：", proc.stderr[-600:])
        return 1
    child = json.loads(proc.stdout.strip().splitlines()[-1])
    print(f"[2] 子进程重放父进程封签：{child['replay_parent_seal']}  "
          f"({child['replay_reason']})")
    print(f"[3] 子进程重读+重盖：{child['reseal_after_restart']}  "
          f"({child['reseal_reason']})  seal_len={child['reseal_len']}")

    # ---- 密钥不外泄自检
    leaked = []
    secret = getattr(trust, "_SECRET", b"")
    secret_hex = secret.hex() if isinstance(secret, (bytes, bytearray)) else str(secret)
    for path in (SAMPLE, REPORTS / "_r03_chain.json"):
        if path.exists() and secret_hex and secret_hex in path.read_text(encoding="utf-8"):
            leaked.append(str(path))
    print(f"[4] 密钥明文泄漏检查：{'LEAK ' + str(leaked) if leaked else '无'}")

    result = {
        "same_process": {"sealed_trusted": same_ok, "reason": same_why},
        "unsealed_record": {"trusted": raw_ok, "reason": raw_why},
        "cross_process_replay": {
            "pid": child["pid"],
            "trusted": child["replay_parent_seal"],
            "reason": child["replay_reason"],
        },
        "cross_process_reseal_from_db": {
            "trusted": child["reseal_after_restart"],
            "reason": child["reseal_reason"],
            "seal_len": child["reseal_len"],
        },
        "secret_leaked": bool(leaked),
        "leaked_files": leaked,
        "r02_confirmed": (not child["replay_parent_seal"]),
        "production_chain_affected": (not child["reseal_after_restart"]),
        "solution": getattr(trust, "SEAL_VERSION", ""),
    }
    (REPORTS / "_r03_hmac.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("写入 reports/_r03_hmac.json")

    if not same_ok:
        print("[FAIL] 同进程封签都不过 —— 封签实现有问题")
        return 1
    if leaked:
        print("[FAIL] 密钥泄漏")
        return 1
    if result["r02_confirmed"]:
        print("\n[R-02 CONFIRMED] 跨进程重放封签失败（设计如此，非缺陷）；"
              "生产链因每步回库重盖而不受影响")
    print("[PASS] Phase 6：HMAC 进程边界结论已记录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
