"""V4.2-A 专项测试：R-02 —— HMAC 封签必须跨进程、跨重启可稳定验证。

## 背景

V4.1.4 的密钥是 ``secrets.token_bytes(32)``（进程内存）。安全，但**换个进程就验不了**。
V4.2 要拆进程，这条必须在 V4.2-A 解决。修法不是"把密钥写进配置"，而是交给
操作系统托管：Windows 走 DPAPI 用户作用域，POSIX 走 0600 + 属主校验。
见 ``content_quality/seal_key.py``。

## 这份测试锁住什么

| 用例 | 期望 |
|---|---|
| 同进程盖章 → 验证 | 通过 |
| 跨进程验证（独立解释器） | 通过 |
| 进程重启（清缓存重读） | 通过，kid 不变 |
| 落库的长期封签在新进程里验证 | 通过 |
| 旧签名重放（超过 TTL） | 拒绝 |
| 时间戳来自未来 | 拒绝 |
| 伪造签名（随机十六进制） | 拒绝 |
| 未知 kid（别处签的） | 拒绝 |
| 盖章后篡改字段 | 拒绝 |
| 换一把密钥（另一个密钥目录） | 拒绝 |
| 密钥文件损坏 / 严格模式下的明文材料 | 拒绝（不降级） |
| 轮换后旧封签 | 仍可验证（retired 只验不签） |
| 注入封签当长期封签用（或反之） | 拒绝（域分离） |

## 不做的事

不为了凑绿而放宽任何断言：所有"拒绝"都用 ``pytest.raises`` / 明确的
``(False, 原因)`` 断言，不出现"只要不是 True 就算过"的写法。
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from content_quality import evidence_linkage as el
from content_quality import official_trust as trust
from content_quality import seal_key

ROOT = Path(__file__).resolve().parents[1]
GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
EXCERPT = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协原"
           "党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")


# ====================================================================
# 工具
# ====================================================================
def _notice(**over):
    record = {
        "event_id": el.event_id_for("ccdi_notice", GUO_URL),
        "adapter_key": "ccdi_notice",
        "source_host": "ccdi.gov.cn",
        "official_source": "中央纪委国家监委网站",
        "source_url": GUO_URL,
        "official_source_url": GUO_URL,
        "title": "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职",
        "published_at": "2026-11-02T14:30:00+08:00",
        "collected_at": "2026-11-02T15:00:00+08:00",
        "excerpt": EXCERPT,
        "evidence_excerpt": EXCERPT,
        "involved_entity": "郭永航",
        "involved_role": "副主席",
        "claim": "开除党籍和公职",
        "claim_code": "expelled",
        "detail_status": "OK",
        "fingerprint": "",
    }
    record.update(over)
    record["fingerprint"] = el.notice_fingerprint(record)
    return record


def _isolate_keyring(monkeypatch, tmp_path: Path) -> Path:
    """把密钥目录切到临时目录并清缓存（避免污染会话级真实密钥）。"""
    d = tmp_path / "seal"
    # D-053 第 3 项：密钥目录 group/other 有权限位时 status() 判不可用，夹具按生产要求建 0700
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(d))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    seal_key.reset_cache()
    return d


def _run_child(code: str, *, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(env_extra or {})
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)],
                          capture_output=True, text=True, timeout=180,
                          cwd=str(ROOT), env=env)


# ====================================================================
# 1. 密钥托管本身
# ====================================================================
def test_key_is_persisted_outside_project_and_protected(tmp_path, monkeypatch):
    d = _isolate_keyring(monkeypatch, tmp_path)
    # V4.2-A.4 / N-3：``status()`` 已改为纯只读，不再顺手创建密钥。
    # 本用例要检查的是"首次使用时密钥落在哪里、保护得如何"，
    # 所以显式走一次真正会创建密钥的 ``load()`` —— 断言一条都没减少。
    seal_key.load()
    st = seal_key.status()
    assert st["available"] is True, st
    assert Path(st["path"]).is_file()
    assert Path(st["path"]).parent == d.resolve()
    assert st["in_project_tree"] is False, "密钥不应落在项目目录里（会被一起备份/提交）"
    assert st["protection"] in {"dpapi-user", "posix-0600"}
    # 只暴露 kid，不暴露材料
    assert all(len(k) == 8 for k in st["kids"])
    text = Path(st["path"]).read_text(encoding="utf-8")
    assert "material" in text
    assert seal_key.current().key.hex() not in text, "密钥材料不得以明文十六进制落盘"


def test_key_material_is_not_leaked_through_describe(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    # V4.2-A.4 / N-3：``describe()`` 内部读的是 ``seal_key.status()``，
    # 而 status() 现在不创建密钥。先显式建好，确保这个用例检验的是
    # "密钥已存在时 describe 不泄漏材料"，而不是"密钥能不能被创建"。
    seal_key.load()
    d = trust.describe()
    blob = json.dumps(d, ensure_ascii=False, default=str)
    assert seal_key.current().key.hex() not in blob
    assert d["seal_version"] == "v420a"
    assert d["fingerprint_version"] == el.FINGERPRINT_VERSION
    assert d["seal_key"]["available"] is True


def test_corrupt_key_file_is_refused(tmp_path, monkeypatch):
    d = _isolate_keyring(monkeypatch, tmp_path)
    seal_key.load()                                    # 先正常生成一把
    (d / "seal.key.json").write_text("{not json", encoding="utf-8")
    seal_key.reset_cache()
    st = seal_key.status()
    assert st["available"] is False
    assert "JSON" in st["reason"] or "解析" in st["reason"]

    sealed = {"title": "x"}                            # 密钥不可用时必须拒绝验证
    fake = f"{trust.SEAL_VERSION}:{trust.SEAL_KIND_INJECT}:deadbeef:" \
           f"{int(time.time())}:{'0' * 64}"
    ok, reason = trust.verify_seal_detail(dict(sealed, **{trust.SEAL_KEY: fake}))
    assert ok is False
    assert "密钥不可用" in reason, reason


def test_wrong_format_key_file_is_refused(tmp_path, monkeypatch):
    d = _isolate_keyring(monkeypatch, tmp_path)
    seal_key.load()
    (d / "seal.key.json").write_text(
        json.dumps({"format": "ttauto-seal-key/0", "active": {}}), encoding="utf-8")
    seal_key.reset_cache()
    st = seal_key.status()
    assert st["available"] is False
    assert "格式" in st["reason"]


def test_posix_permission_rules():
    """权限位是纯函数判据，可直接构造非法值验证（不依赖当前平台）。"""
    assert seal_key.perm_problem(0o600, 1000, 1000) == ""
    assert "权限过宽" in seal_key.perm_problem(0o644, 1000, 1000)
    assert "权限过宽" in seal_key.perm_problem(0o640, 1000, 1000)
    assert "属主" in seal_key.perm_problem(0o600, 1000, 1001)


def test_strict_mode_rejects_plaintext_key_material(tmp_path, monkeypatch):
    """严格模式下，密钥文件里出现未加密材料必须拒绝（DPAPI 被绕过的情形）。"""
    if seal_key.platform_tag() != "windows":
        pytest.skip("该用例针对 Windows DPAPI 分支")
    d = _isolate_keyring(monkeypatch, tmp_path)
    # V4.2-A.4 / N-3：status() 不再创建密钥，这里显式建一把再改写成明文。
    seal_key.load()
    st = seal_key.status()
    raw = json.loads(Path(st["path"]).read_text(encoding="utf-8"))
    plain = b"\x11" * seal_key.KEY_BYTES
    raw["active"]["material"] = "raw:" + base64.b64encode(plain).decode()
    raw["active"]["kid"] = seal_key.key_id(plain)      # kid 必须与材料自洽
    Path(st["path"]).write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv(seal_key.ENV_STRICT_PERMS, "1")
    seal_key.reset_cache()
    st2 = seal_key.status()
    assert st2["available"] is False
    assert "raw" in st2["reason"], st2


# ====================================================================
# 2. 同进程 / 跨进程 / 重启
# ====================================================================
def test_same_process_roundtrip(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    sealed = trust.seal_record(_notice())
    ok, reason = trust.is_trusted(sealed)
    assert ok, reason


def test_cross_process_verification_succeeds(tmp_path, monkeypatch):
    """父进程盖章 → 子进程（独立解释器）验签。这是 R-02 的核心断言。"""
    _isolate_keyring(monkeypatch, tmp_path)
    sealed = trust.seal_record(_notice())
    payload = tmp_path / "sealed.json"
    payload.write_text(json.dumps(sealed, ensure_ascii=False), encoding="utf-8")

    proc = _run_child(f"""
        import json, sys
        sys.path.insert(0, {str(ROOT)!r})
        from content_quality import official_trust as trust
        rec = json.loads(open({str(payload)!r}, encoding="utf-8").read())
        ok, reason = trust.is_trusted(rec)
        print(json.dumps({{"ok": ok, "reason": reason}}, ensure_ascii=False))
    """)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["ok"] is True, out


def test_seal_survives_restart_same_key_id(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    first = seal_key.current()
    sealed = trust.seal_record(_notice())
    seal_key.reset_cache()                       # 模拟"进程重启后重新加载"
    second = seal_key.current()
    assert first.kid == second.kid
    assert first.key == second.key
    assert trust.is_trusted(sealed)[0]


def test_persisted_attestation_is_verifiable_in_a_new_process(tmp_path, monkeypatch):
    """落库的长期封签必须能被**另一个进程**验证 —— 这正是旧实现做不到的。"""
    from ttauto import db_guard
    from ttauto.queue import TaskQueue
    from ttauto.queue import evidence as ev

    _isolate_keyring(monkeypatch, tmp_path)
    db = tmp_path / "att.db"
    db_guard.mark_as_test(db)
    queue = TaskQueue(db, busy_timeout_ms=2000)
    queue.init_db()
    try:
        notice = _notice()
        queue.save_official_notice(notice)
        payload = ev.verify(queue, notice["title"], task_id="t-att",
                            content_type="topic", notices=[notice], record=True)
        assert payload["verified"] is True, payload
    finally:
        queue.close()

    proc = _run_child(f"""
        import json, sqlite3, sys
        sys.path.insert(0, {str(ROOT)!r})
        from content_quality import official_trust as trust
        conn = sqlite3.connect({str(db)!r})
        conn.row_factory = sqlite3.Row
        n = conn.execute("SELECT * FROM official_notices").fetchone()
        e = conn.execute("SELECT * FROM official_evidence WHERE verification_result="
                         "'VERIFIED'").fetchone()
        detail = json.loads(e["detail_json"])
        rec = dict(n)
        rec["official_source_url"] = rec["source_url"]
        rec["evidence_excerpt"] = rec["excerpt"]
        rec[trust.SEAL_KEY] = detail["notice_attestation"]
        ok, reason = trust.verify_attestation(rec)
        print(json.dumps({{"ok": ok, "reason": reason,
                          "kid": detail.get("seal_kid", ""),
                          "fp": detail.get("notice_fingerprint", "")}},
                         ensure_ascii=False))
    """)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["ok"] is True, out
    assert out["kid"], "detail 里应记录签发该封签的 kid"
    assert out["fp"].startswith(f"{el.FINGERPRINT_VERSION}:")


# ====================================================================
# 3. 重放 / 伪造 / 篡改 / 密钥错误
# ====================================================================
def test_expired_inject_seal_is_rejected(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    record = _notice()
    old = int(time.time()) - trust.SEAL_TTL_SECONDS - 60
    sealed = dict(record, **{trust.SEAL_KEY: trust.seal(record, iat=old)})
    ok, reason = trust.verify_seal_detail(sealed)
    assert ok is False
    assert "过期" in reason, reason


def test_seal_from_the_future_is_rejected(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    record = _notice()
    future = int(time.time()) + trust.SEAL_CLOCK_SKEW_SECONDS + 60
    sealed = dict(record, **{trust.SEAL_KEY: trust.seal(record, iat=future)})
    ok, reason = trust.verify_seal_detail(sealed)
    assert ok is False
    assert "时间戳异常" in reason, reason


def test_forged_seal_is_rejected(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    kid = seal_key.current().kid
    forged = dict(_notice(), **{trust.SEAL_KEY:
                                f"v420a:i:{kid}:{int(time.time())}:{'0' * 64}"})
    ok, reason = trust.verify_seal_detail(forged)
    assert ok is False
    assert "校验失败" in reason, reason


def test_unknown_kid_is_rejected(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    record = _notice()
    real = trust.seal(record)
    parts = real.split(":")
    parts[2] = "deadbeef"                      # 换成不存在的 kid
    ok, reason = trust.verify_seal_detail(dict(record, **{trust.SEAL_KEY: ":".join(parts)}))
    assert ok is False
    assert "不在当前密钥环" in reason, reason


def test_tampering_after_seal_is_rejected(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    sealed = trust.seal_record(_notice())
    for field, value in (("evidence_excerpt", EXCERPT + "（被改）"),
                         ("title", "标题被改"),
                         ("fingerprint", "n2:" + "b" * 64),
                         ("involved_entity", "李四")):
        tampered = dict(sealed, **{field: value})
        ok, reason = trust.verify_seal_detail(tampered)
        assert ok is False, field
        assert "校验失败" in reason or "指纹" in reason, (field, reason)


def test_wrong_key_is_rejected(tmp_path, monkeypatch):
    """换一个密钥目录 = 换一把密钥 → 旧封签必须验不过（不是"再试一把"）。"""
    _isolate_keyring(monkeypatch, tmp_path)
    sealed = trust.seal_record(_notice())
    assert trust.is_trusted(sealed)[0]

    other = tmp_path / "other"
    other.mkdir(mode=0o700)   # D-054 第 3 项：按生产要求建 0700，否则 load() 先因权限过宽拒绝
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(other))
    seal_key.reset_cache()
    ok, reason = trust.is_trusted(sealed)
    assert ok is False
    assert "不在当前密钥环" in reason, reason


def test_legacy_v414_seal_is_rejected_with_migration_hint(tmp_path, monkeypatch):
    """旧版封签（裸 64 位十六进制）必须拒绝，并提示"从数据库重新盖章"。"""
    _isolate_keyring(monkeypatch, tmp_path)
    legacy = dict(_notice(), **{trust.SEAL_KEY: "f" * 64})
    ok, reason = trust.verify_seal_detail(legacy)
    assert ok is False
    assert "重新盖章" in reason, reason


def test_kind_confusion_is_rejected(tmp_path, monkeypatch):
    """注入封签不能当长期封签用，反之亦然（MAC 域分离）。"""
    _isolate_keyring(monkeypatch, tmp_path)
    record = _notice()
    inject = dict(record, **{trust.SEAL_KEY: trust.seal(record)})
    attest = dict(record, **{trust.SEAL_KEY: trust.seal(record, kind=trust.SEAL_KIND_ATTEST)})

    ok, reason = trust.verify_attestation(inject)
    assert ok is False and "类型不符" in reason, reason
    ok, reason = trust.verify_seal_detail(attest)
    assert ok is False and "类型不符" in reason, reason


# ====================================================================
# 4. 轮换
# ====================================================================
def test_rotation_keeps_old_seals_verifiable(tmp_path, monkeypatch):
    _isolate_keyring(monkeypatch, tmp_path)
    before = trust.seal_record(_notice())
    old_kid = seal_key.current().kid
    assert trust.is_trusted(before)[0]

    info = seal_key.rotate()
    assert info["previous_kid"] == old_kid
    assert info["active_kid"] != old_kid
    assert info["retired_count"] == 1

    # 旧封签仍可验证（retired 只验不签）
    ok, reason = trust.is_trusted(before)
    assert ok, reason

    # 新封签用新 kid
    after = trust.seal_record(_notice())
    assert after[trust.SEAL_KEY].split(":")[2] == info["active_kid"]
    assert trust.is_trusted(after)[0]

    st = seal_key.status()
    assert st["retired_count"] == 1
    assert st["kids"] == {info["active_kid"]: "active", old_kid: "retired"}


def test_attestation_has_no_expiry(tmp_path, monkeypatch):
    """长期封签不带有效期 —— 隔很久、换进程都还要能验（这是与注入封签的关键区别）。"""
    _isolate_keyring(monkeypatch, tmp_path)
    record = _notice()
    attested = trust.attest_record(record)
    assert trust.verify_attestation(attested)[0]
    # 注入封签那边就有 TTL；把它推到很远的将来仍应通过（不参与时间判断）
    far_future = int(time.time()) + 10 * 365 * 24 * 3600
    ok, reason = trust.verify_seal_detail(attested, kind=trust.SEAL_KIND_ATTEST,
                                          now=far_future)
    assert ok, reason
