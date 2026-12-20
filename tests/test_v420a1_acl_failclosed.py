"""V4.2-A.1 专项测试：R-10 —— 密钥 ACL 收紧后的**失败关闭**行为。

## 这份测试要证的不是"能读"，而是"读不到时一定拒绝"

R-10 修的是"同机其他沙箱账户能读密钥文件"。收紧 ACL 之后，必须证明两件事
同时成立，缺一个都不算修好：

1. **该读的人读得到** —— 当前运行账户跨进程、跨重启仍能读取并解密；
2. **不该读的人读不到，而且读不到不会变成放行** —— 任何一步密钥访问失败都必须
   让最终证据闸门拒绝，而不是"跳过验签"。

第 2 条是安全意义上的**真命题**：如果 ACL 收紧反而让程序在拿不到密钥时放行，
那这把锁就是负收益。所以这里逐一构造"拿不到密钥"的路径，并断言闸门一律拒绝。

## 用例与期望

| # | 场景 | 期望 |
|---|---|---|
| 1 | 对照组：密钥正常 | 能签能验（否则下面的拒绝不能说明问题） |
| 2 | OS 级拒读密钥文件（deny ACE） | ``SealKeyError``；解除后恢复 |
| 3 | 目录无密钥文件且被拒写 | ``SealKeyError``，**不得静默生成新密钥** |
| 4 | 未知 kid | 拒绝（不会"拿当前密钥再试一遍"） |
| 5 | 轮换后的 active 与 retired | 两个 kid 的封签都能验 |
| 6 | 密钥不可用 → 验长期封签 | ``(False, 原因含"密钥不可用")`` |
| 7 | 密钥不可用 → 最终闸门 ``require_pass`` | 抛 ``TopicReviewBlocked`` |
| 8 | 密钥不可用 → ``COLLECTED → SELECTED`` | 抛错，任务状态仍为 ``COLLECTED`` |
| 9 | 密钥目录 ACL 含 Everyone/Users/Authenticated Users | 不允许（过宽主体） |
| 10 | 生产密钥目录含沙箱内部组 | 不允许（R-10 的原始缺陷） |
| 11 | ``status()`` / ``describe()`` 是否泄露明文材料 | 不含 |

所有"拒绝"类断言都用 ``pytest.raises`` 或对 ``(False, 原因)`` 的具体断言，
**没有一句"只要不是 True 就算过"的写法**。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from content_quality import evidence_linkage as el
from content_quality import official_trust as trust
from content_quality import seal_key
from ttauto.queue import status as st
from ttauto.queue import topic_review

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL
from _seed_helpers import seed_official_notice

ROOT = Path(__file__).resolve().parents[1]
WIN_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="ACL 用例仅 Windows")

GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
CASE_A = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"
NOTICE_GUO = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
EXCERPT_GUO = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协"
               "原党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")

#: 实测：密钥目录与文件所有者 = 当前账户（收紧 ACL 后可回滚的根保证）
def _current_sid():
    import csv
    import re
    raw = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], timeout=10)
    sid = next(csv.reader([raw.decode("mbcs", errors="replace").strip()]))[-1]
    if not re.fullmatch(r"S-1-\d+(?:-\d+)+", sid):
        raise ValueError("invalid current user SID")
    return sid
#: 实测：`DESKTOP-C9R0JOS\CodexSandboxUsers`，R-10 就是它拿到了 (RX)
SANDBOX_GROUP_SID = "S-1-5-21-1629344655-2269387506-2847755513-1003"
#: 出现在密钥 ACL 里即视为过宽的众所周知主体
BROAD_SIDS = {
    "S-1-1-0": "Everyone",
    "S-1-5-7": "Anonymous",
    "S-1-5-11": "Authenticated Users",
    "S-1-5-32-545": "BUILTIN\\Users",
    "S-1-5-32-546": "BUILTIN\\Guests",
}


# ====================================================================
# 工具
# ====================================================================
def _isolate_keyring(monkeypatch, tmp_path: Path) -> Path:
    """把密钥目录切到临时目录并清缓存（不污染会话/生产密钥）。"""
    d = tmp_path / "seal"
    # D-054 第 3 项：load() 对 group/other 有权限位的密钥目录失败关闭，夹具按生产要求建 0700
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(d))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    seal_key.reset_cache()
    return d


def _icacls(path: Path, *args: str) -> int:
    proc = subprocess.run(["icacls", str(path), *args], capture_output=True, timeout=60)
    return proc.returncode


def _deny_read(path: Path) -> int:
    """对当前用户加一条**显式拒读** ACE（(RD) = FILE_READ_DATA）。"""
    return _icacls(path, "/deny", f"*{_current_sid()}:(RD)")


def _undo_deny(path: Path) -> int:
    return _icacls(path, "/remove:d", f"*{_current_sid()}")


def _aces(path: Path) -> list:
    from scripts._v420a1_acl_snapshot import parse_aces, read_sddl
    return parse_aces(read_sddl(path))


def _seed_task(queue, title: str):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "title": title, "source": TRUSTED_SOURCE, "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL, "trend_id": "tr-acl",
        "hot_value": 100000, "rank": 1, "collected_at": now.isoformat(),
        "extra": {},
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=f"acl-{title}", title=title,
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-acl",
        payload=payload, status=st.COLLECTED,
    )
    return task


def _reviewed(queue):
    """对照组基线：通报 + 任务 + PASS 审核记录 + 闸门已通过。"""
    seed_official_notice(queue, title=NOTICE_GUO, entity="郭永航", role="副主席",
                         url=GUO_URL, published_at="2026-11-02T14:30:00+08:00",
                         excerpt=EXCERPT_GUO)
    task = _seed_task(queue, CASE_A)
    record = topic_review.ensure(queue, task)
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert topic_review.require_pass(queue, task)
    return task, record


def _record(**over) -> dict:
    base = {
        "event_id": el.event_id_for("ccdi_notice", GUO_URL),
        "adapter_key": "ccdi_notice", "source_host": "ccdi.gov.cn",
        "official_source": "中央纪委国家监委网站",
        "source_url": GUO_URL, "official_source_url": GUO_URL,
        "title": NOTICE_GUO, "published_at": "2026-11-02T14:30:00+08:00",
        "collected_at": "2026-11-02T15:00:00+08:00",
        "excerpt": EXCERPT_GUO, "evidence_excerpt": EXCERPT_GUO,
        "involved_entity": "郭永航", "involved_role": "副主席",
        "claim": "开除党籍和公职", "claim_code": "expelled",
        "detail_status": "OK",
    }
    base.update(over)
    return base


# ====================================================================
# 1. 对照组
# ====================================================================
def test_control_key_is_usable(tmp_path, monkeypatch):
    """密钥正常时必须能签能验 —— 否则后面所有"拒绝"都不说明问题。"""
    _isolate_keyring(monkeypatch, tmp_path)
    rec = _record()
    sealed = trust.seal_record(rec)
    assert trust.verify_seal(sealed) is True
    attested = trust.attest_record(rec)
    assert trust.verify_attestation(attested) == (True, "")


# ====================================================================
# 2. OS 级拒读 → SealKeyError
# ====================================================================
@WIN_ONLY
def test_os_denied_key_file_read_is_refused(tmp_path, monkeypatch):
    """用真实 deny ACE 让当前用户读不到密钥文件 → 必须 SealKeyError。

    这不是 monkeypatch 模拟，而是**真的让操作系统拒绝**：加一条
    ``(RD)`` 拒读 ACE，``read_text`` 会拿到 ``PermissionError``，
    ``seal_key`` 必须把它归成 ``SealKeyError``。
    """
    d = _isolate_keyring(monkeypatch, tmp_path)
    seal_key.load()                                     # 先生成一把
    key = d / "seal.key.json"
    assert _deny_read(key) == 0, "加 deny ACE 失败，用例前提不成立"
    try:
        seal_key.reset_cache()
        with pytest.raises(seal_key.SealKeyError) as exc:
            seal_key.load()
        assert "无法读取密钥文件" in str(exc.value), str(exc.value)
    finally:
        assert _undo_deny(key) == 0, "解除 deny ACE 失败 —— 请手工检查临时目录"
    seal_key.reset_cache()
    assert seal_key.load().active.kid                      # 恢复后仍可用
    assert seal_key.status()["available"] is True


# ====================================================================
# 3. 无密钥文件 + 目录拒写 → 不得静默生成新密钥
# ====================================================================
@WIN_ONLY
def test_missing_key_in_unwritable_dir_is_refused(tmp_path, monkeypatch):
    """目录里没有密钥文件、又不允许写 → 拒绝，**绝不能就地生成一把新的**。

    如果这里"生成一把新密钥继续跑"，后果是所有历史长期封签全部失效却没人发现 ——
    这正是"ACL 失败后降级"的一种，必须堵死。
    """
    d = tmp_path / "seal"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(d))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    seal_key.reset_cache()

    sid = _current_sid()
    assert _icacls(d, "/deny", f"*{sid}:(WD,AD)") == 0
    try:
        with pytest.raises(seal_key.SealKeyError) as exc:
            seal_key.load()
        assert "无法创建密钥文件" in str(exc.value), str(exc.value)
        assert not (d / "seal.key.json").exists(), "拒绝写入时不得留下密钥文件"
    finally:
        assert _icacls(d, "/remove:d", f"*{sid}") == 0
    seal_key.reset_cache()


# ====================================================================
# 4. 未知 kid
# ====================================================================
def test_unknown_kid_is_refused_after_acl_repair(tmp_path, monkeypatch):
    """ACL 收紧不改变 kid 选择逻辑：未知 kid 一律拒绝。"""
    _isolate_keyring(monkeypatch, tmp_path)
    rec = _record()
    forged = dict(rec, **{trust.SEAL_KEY:
                          f"{trust.SEAL_VERSION}:{trust.SEAL_KIND_ATTEST}:deadbeef:"
                          + "0" * 64})
    ok, why = trust.verify_attestation(forged)
    assert ok is False
    assert "不在当前密钥环" in why, why


# ====================================================================
# 5. 轮换后 active 与 retired 都能验
# ====================================================================
def test_rotation_keeps_active_and_retired_verifiable(tmp_path, monkeypatch):
    """轮换 = 新密钥进 active、旧密钥进 retired（只验不签）。两个 kid 都要能验。"""
    _isolate_keyring(monkeypatch, tmp_path)
    rec = _record()
    old_sealed = trust.attest_record(rec)
    old_kid = seal_key.current().kid

    info = seal_key.rotate()
    seal_key.reset_cache()
    new_kid = seal_key.current().kid
    assert info["previous_kid"] == old_kid
    assert info["active_kid"] == new_kid != old_kid

    # 旧封签（retired kid）仍可验；新封签（active kid）也可验
    assert trust.verify_attestation(old_sealed) == (True, "")
    new_sealed = trust.attest_record(rec)
    assert f":{new_kid}:" in new_sealed[trust.SEAL_KEY]
    assert trust.verify_attestation(new_sealed) == (True, "")

    # 签名只用 active：旧密钥不会再签
    assert seal_key.current().kid == new_kid
    kids = seal_key.status()["kids"]
    assert kids[old_kid] == "retired" and kids[new_kid] == "active"


# ====================================================================
# 6. 密钥不可用 → 验签失败（单元级）
# ====================================================================
def test_key_unavailable_fails_attestation(monkeypatch):
    def boom(*_a, **_k):
        raise seal_key.SealKeyError("测试：密钥目录不可访问")

    monkeypatch.setattr(seal_key, "load", boom)
    ok, why = trust.verify_attestation(_record(**{trust.SEAL_KEY:
                                                 f"{trust.SEAL_VERSION}:"
                                                 f"{trust.SEAL_KIND_ATTEST}:"
                                                 "3963a562:" + "0" * 64}))
    assert ok is False
    assert "封签密钥不可用" in why and "不可访问" in why, why


# ====================================================================
# 7. 密钥不可用 → 最终闸门拒绝
# ====================================================================
def test_key_unavailable_blocks_final_gate(queue, monkeypatch):
    """完整链路已通过后**再**把密钥弄坏，闸门必须改判拒绝。

    这一条是 R-10 的安全底线：ACL 收紧只允许"读不到 → 拒绝"，
    绝不允许"读不到 → 跳过验签 → 放行"。
    """
    task, _ = _reviewed(queue)                              # 先让链路正常通过

    def boom(*_a, **_k):
        raise seal_key.SealKeyError("测试：密钥已被 ACL 拒绝")

    monkeypatch.setattr(seal_key, "load", boom)
    with pytest.raises(topic_review.TopicReviewBlocked) as exc:
        topic_review.require_pass(queue, task)
    reason = str(exc.value)
    # 拒绝原因必须**指得出是哪一步**：长期封签校验失败 + 密钥不可用。
    # 只写「被拦了」不够 —— 那样无法区分"真的验签失败"和"别处先拦了"。
    assert "长期封签校验失败" in reason, reason
    assert "封签密钥不可用" in reason, reason


# ====================================================================
# 8. 密钥不可用 → 进不了 SELECTED
# ====================================================================
def test_key_unavailable_prevents_entering_selected(queue, monkeypatch):
    task, _ = _reviewed(queue)

    def boom(*_a, **_k):
        raise seal_key.SealKeyError("测试：密钥不可用")

    monkeypatch.setattr(seal_key, "load", boom)
    with pytest.raises(topic_review.TopicReviewBlocked):
        queue.update_status(task.task_id, st.SELECTED)
    # 状态必须原地不动
    after = queue.get_task(task.task_id)
    status_now = getattr(after, "status", None) or (after or {}).get("status")
    assert status_now == st.COLLECTED


# ====================================================================
# 9. 密钥目录 ACL 不得出现过宽主体
# ====================================================================
@WIN_ONLY
def test_key_dir_acl_has_no_broad_principal(tmp_path, monkeypatch):
    """密钥目录的 DACL 里不允许出现 Everyone / Users / Authenticated Users。"""
    d = _isolate_keyring(monkeypatch, tmp_path)
    seal_key.load()
    sids = {a["sid"] for a in _aces(d)}
    bad = {sid: BROAD_SIDS[sid] for sid in sids if sid in BROAD_SIDS}
    assert not bad, f"密钥目录 ACL 出现过宽主体：{bad}"


# ====================================================================
# 10. 生产密钥目录不得含沙箱内部组（R-10 本体）
# ====================================================================
@WIN_ONLY
def test_production_key_dir_excludes_sandbox_group():
    """R-10 的原始缺陷：``CodexSandboxUsers:(RX)`` 从 ``AppData`` 继承到密钥文件。

    收紧后，生产密钥目录与其文件的 DACL 里都不应再有这个组。
    目录不存在（例如在别的机器上跑）则跳过。
    """
    prod_dir = seal_key.default_key_dir()
    if not prod_dir.is_dir():
        pytest.skip("生产密钥目录不存在")
    for target in (prod_dir, prod_dir / "seal.key.json"):
        if not target.exists():
            continue
        sids = {a["sid"] for a in _aces(target)}
        assert SANDBOX_GROUP_SID not in sids, (
            f"{target} 的 ACL 仍包含沙箱内部组 {SANDBOX_GROUP_SID}")


# ====================================================================
# 11. 不泄露明文材料
# ====================================================================
def test_no_plaintext_key_in_status_or_describe(tmp_path, monkeypatch):
    """``status()`` / ``describe()`` 只允许出现 kid，不允许出现密钥材料。"""
    _isolate_keyring(monkeypatch, tmp_path)
    ring = seal_key.load()
    secret_hex = ring.active.key.hex()
    import base64
    secret_b64 = base64.b64encode(ring.active.key).decode("ascii")

    for blob in (json.dumps(seal_key.status(), ensure_ascii=False),
                 json.dumps(trust.describe(), ensure_ascii=False, default=str)):
        assert secret_hex not in blob, "报告里出现了明文密钥（hex）"
        assert secret_b64 not in blob, "报告里出现了明文密钥（base64）"
        assert "raw:" not in blob, "报告里出现了 raw 材料标记"

    # 落盘文件本身也不得有 raw 材料（Windows 上必须是 dpapi:）
    if seal_key.platform_tag() == "windows":
        text = (tmp_path / "seal" / "seal.key.json").read_text(encoding="utf-8")
        assert "dpapi:" in text and "raw:" not in text
