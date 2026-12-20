"""V4.2-A.3 / R-15：明文密钥彻底拒绝 —— 严格模式默认值与失败关闭。

## R-15 是什么

V4.2-A.2 验收登记的三条问题里，R-15 是"``raw:`` 明文密钥默认被接受"：

* ``_strict_perms()`` 默认返回 ``False`` —— 生产环境只要没人记得设
  ``TTAUTO_SEAL_STRICT_PERMS=1``，就是**宽松模式**；
* ``_unwrap()`` 在 Windows 上**主动接受** ``raw:`` 材料，注释理由是
  "例如从 POSIX 迁移过来"；
* 于是"把 ``dpapi:`` 密文改写成 ``raw:`` 明文"这条路是通的 ——
  A.2 的事故正是这么发生的（604B → 266B，明文密钥落盘）。

## 修复口径

1. **默认严格**：Windows 上未设置 ``TTAUTO_SEAL_STRICT_PERMS`` 即视为严格；
2. **``raw:`` 硬拒绝**：不是"严格模式下拒绝"，而是 Windows 上**无条件**拒绝，
   不依赖任何开关（开关可忘、可被改，代码不能）；
3. **不降级**：DPAPI 解不开就是解不开，不允许"解不开就试试 base64 明文"；
4. **统一拒绝**：格式、权限、结构三类不符都收敛成 :class:`SealKeyError`，
   上层（``official_trust``）一律变成 ``(False, 原因)``，最终表现为"拒绝验证"。

## 覆盖的 8 个场景

| # | 场景 | 期望 |
|---|---|---|
| 1 | 未设开关（默认） | Windows 上严格 |
| 2 | ``raw:`` 材料 | 无条件拒绝（含显式设 0 时） |
| 3 | ``dpapi:`` 密文被改 | 拒绝，不回退明文 |
| 4 | DPAPI 解不开（异机/异用户） | 拒绝，不降级 |
| 5 | 材料格式非法（无前缀） | 拒绝 |
| 6 | 结构不符（kid 与材料不自洽） | 拒绝 |
| 7 | 权限不符（ACL 污染） | 拒绝 |
| 8 | 上述每种失败下的**最终闸门** | 全部 ``(False, 原因)`` |

## 不做的事

不因为"想让测试过"而放宽任何一条。尤其场景 2：即使把开关显式设成 ``0``，
``raw:`` 也必须被拒绝 —— 这是本阶段的硬要求，不是可配置项。
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import evidence_linkage as el  # noqa: E402
from content_quality import official_trust as trust  # noqa: E402
from content_quality import seal_key  # noqa: E402

WIN_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="严格模式是 Windows 概念")

GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
EXCERPT = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协原"
           "党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")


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
    }
    record.update(over)
    record["fingerprint"] = el.notice_fingerprint(record)
    return record


def _isolate(monkeypatch, tmp_path: Path) -> Path:
    d = tmp_path / "seal"
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(d))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    monkeypatch.delenv(seal_key.ENV_STRICT_PERMS, raising=False)
    seal_key.reset_cache()
    return d


def _ring_path(d: Path) -> Path:
    return d / "seal.key.json"


def _rewrite_ring(d: Path, mutate) -> None:
    """读出密钥环 JSON，按 ``mutate`` 改，再写回（模拟磁盘被改）。"""
    p = _ring_path(d)
    data = json.loads(p.read_text(encoding="utf-8"))
    mutate(data)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    seal_key.reset_cache()


def _gate(sealed) -> tuple[bool, str]:
    """最终闸门：检查器唯一入口。"""
    return trust.is_trusted(sealed)


def _assert_gate_closed(sealed, *, expect_in: str = "") -> str:
    """断言最终闸门拒绝，并返回原因（供用例进一步核对文案）。"""
    ok, reason = _gate(sealed)
    assert ok is False, f"最终闸门放行了不该放行的记录：{reason}"
    assert reason, "拒绝但没给原因 —— 不可接受的静默拒绝"
    if expect_in:
        assert expect_in in reason, f"拒绝原因不含 {expect_in!r}：{reason}"
    return reason


# ====================================================================
# 场景 1：默认必须是严格
# ====================================================================
@WIN_ONLY
def test_r15_01_strict_is_default_on_windows(tmp_path, monkeypatch):
    """未设置 ``TTAUTO_SEAL_STRICT_PERMS`` 时，Windows 上默认严格。"""
    monkeypatch.delenv(seal_key.ENV_STRICT_PERMS, raising=False)
    assert seal_key.platform_tag() == "windows"
    assert seal_key._strict_perms() is True, (
        "默认值不是严格 —— 生产环境只要没人记得设开关就等于宽松，属于 fail-open")

    _isolate(monkeypatch, tmp_path)
    # V4.2-A.4 / N-3：``status()`` 纯只读，不再自动生成密钥 —— 先显式建一把。
    seal_key.load()
    st = seal_key.status()
    assert st["available"] is True
    assert st["strict_perms"] is True, "status 没如实反映默认严格"


@WIN_ONLY
def test_r15_01b_explicit_off_is_visible_in_status(tmp_path, monkeypatch):
    """显式放宽是允许的，但必须在 status 里**看得见**（可审计）。"""
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv(seal_key.ENV_STRICT_PERMS, "0")
    st = seal_key.status()
    assert st["strict_perms"] is False, "显式放宽没有在状态里暴露出来"


# ====================================================================
# 场景 2：raw: 明文无条件拒绝
# ====================================================================
@WIN_ONLY
@pytest.mark.parametrize("strict_value", [None, "0", "false", "1", "true"])
def test_r15_02_raw_material_is_always_rejected(tmp_path, monkeypatch, strict_value):
    """``raw:`` 材料在 Windows 上一律拒绝 —— **与开关无关**。

    这是 R-15 的核心：不能出现"把开关关掉就能用明文密钥"的路径。
    """
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()                                     # 先正常生成一把
    sealed_before = trust.seal_record(_notice())        # 有可用密钥时能盖章

    plain = b"\x42" * seal_key.KEY_BYTES

    def mutate(data):
        data["active"]["material"] = "raw:" + base64.b64encode(plain).decode()
        data["active"]["kid"] = seal_key.key_id(plain)

    _rewrite_ring(d, mutate)
    if strict_value is None:
        monkeypatch.delenv(seal_key.ENV_STRICT_PERMS, raising=False)
    else:
        monkeypatch.setenv(seal_key.ENV_STRICT_PERMS, strict_value)
    seal_key.reset_cache()

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    msg = str(exc.value)
    assert "raw" in msg, msg
    assert "拒绝" in msg, msg

    # 落盘内容不得被"顺手改回"——我们只拒绝，不擅自重写别人的文件
    assert "raw:" in _ring_path(d).read_text(encoding="utf-8")

    # 最终闸门：换了一把密钥（明文那把），旧封签也必须验不过
    _assert_gate_closed(sealed_before)


@WIN_ONLY
def test_r15_02b_raw_in_retired_material_is_also_rejected(tmp_path, monkeypatch):
    """``retired`` 里的明文材料同样必须拒绝 —— 明文落盘就是泄漏，不分 active/retired。

    这一条容易漏：``_ring_from_json`` 对**坏掉**的 retired 条目是"跳过继续"的
    （合理，单个坏条目不该让整环报废），但 ``raw:`` 不属于"坏条目"，
    它是明文密钥躺在磁盘上。因此不能走"跳过"路径，必须整文件拒绝。
    """
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()

    def mutate(data):
        data["retired"] = [{"kid": "deadbeef",
                            "material": "raw:" + base64.b64encode(b"\x00" * 32).decode(),
                            "retired_at": "2026-11-01T00:00:00+08:00"}]

    _rewrite_ring(d, mutate)
    # 即使显式关闭严格模式，也必须拒绝
    monkeypatch.setenv(seal_key.ENV_STRICT_PERMS, "0")
    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert "raw" in str(exc.value), str(exc.value)


@WIN_ONLY
def test_r15_02c_corrupt_retired_entry_is_skipped_without_breaking_ring(tmp_path, monkeypatch):
    """普通坏掉的 retired 条目（不是明文，只是解不开）→ 跳过，active 仍可用。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()

    def mutate(data):
        data["retired"] = [{
            "kid": "deadbeef",
            "material": "dpapi:" + base64.b64encode(os.urandom(160)).decode(),
            "retired_at": "2026-11-01T00:00:00+08:00",
        }]

    _rewrite_ring(d, mutate)
    assert seal_key.load().active.kid                # active 仍可用
    assert len(seal_key.load().retired) == 0, "解不开的 retired 条目不该被收进密钥环"


# ====================================================================
# 场景 3：dpapi 密文被改
# ====================================================================
@WIN_ONLY
def test_r15_03_tampered_dpapi_ciphertext_is_rejected(tmp_path, monkeypatch):
    """密文被改一个字节 → DPAPI 解不开 → 拒绝，**不得回退成明文尝试**。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    sealed = trust.seal_record(_notice())

    def mutate(data):
        mat = data["active"]["material"]
        assert mat.startswith("dpapi:")
        blob = bytearray(base64.b64decode(mat[6:]))
        blob[len(blob) // 2] ^= 0xFF                    # 改中间一个字节
        data["active"]["material"] = "dpapi:" + base64.b64encode(bytes(blob)).decode()

    _rewrite_ring(d, mutate)

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    msg = str(exc.value)
    assert "DPAPI" in msg or "解密" in msg, msg
    # 关键：不能出现"解不开就试明文"的痕迹
    assert "raw" not in msg.lower(), f"失败路径提到了 raw，疑似存在降级分支：{msg}"

    _assert_gate_closed(sealed)


# ====================================================================
# 场景 4：DPAPI 解不开（异机/异用户）
# ====================================================================
@WIN_ONLY
def test_r15_04_foreign_dpapi_blob_is_rejected_without_downgrade(tmp_path, monkeypatch):
    """把整段密文换成随机字节（等价于"从别的机器拷来的密文"）→ 拒绝。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    sealed = trust.seal_record(_notice())

    def mutate(data):
        junk = os.urandom(160)
        data["active"]["material"] = "dpapi:" + base64.b64encode(junk).decode()

    _rewrite_ring(d, mutate)

    with pytest.raises(seal_key.SealKeyError):
        seal_key.load()

    st = seal_key.status()
    assert st["available"] is False
    assert "raw" not in st["reason"].lower(), st["reason"]

    _assert_gate_closed(sealed)


# ====================================================================
# 场景 5：格式非法
# ====================================================================
@WIN_ONLY
@pytest.mark.parametrize("bad_material,label", [
    ("", "空材料"),
    ("plain-base64-without-prefix", "缺前缀"),
    ("base64:AAAA", "未知前缀"),
    ("dpapi:", "dpapi 无内容"),
])
def test_r15_05_invalid_material_format_is_rejected(tmp_path, monkeypatch,
                                                    bad_material, label):
    """材料格式不符 → 统一 ``SealKeyError``（不区分"能猜"和"猜不出"）。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    sealed = trust.seal_record(_notice())

    def mutate(data):
        data["active"]["material"] = bad_material

    _rewrite_ring(d, mutate)

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert str(exc.value), f"{label}: 拒绝但没给原因"

    _assert_gate_closed(sealed)


@WIN_ONLY
def test_r15_05b_unknown_key_format_version_is_rejected(tmp_path, monkeypatch):
    """``format`` 版本不符 → 拒绝按旧格式解析。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    sealed = trust.seal_record(_notice())

    _rewrite_ring(d, lambda data: data.update({"format": "ttauto-seal-key/0"}))

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert "格式" in str(exc.value), str(exc.value)

    _assert_gate_closed(sealed)


# ====================================================================
# 场景 6：结构不符
# ====================================================================
@WIN_ONLY
def test_r15_06_kid_material_mismatch_is_rejected(tmp_path, monkeypatch):
    """kid 与材料不自洽（手工改过）→ 拒绝。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    sealed = trust.seal_record(_notice())

    _rewrite_ring(d, lambda data: data["active"].update({"kid": "00000000"}))

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert "自洽" in str(exc.value) or "kid" in str(exc.value), str(exc.value)

    _assert_gate_closed(sealed)


@WIN_ONLY
@pytest.mark.parametrize("mutate_fn,label", [
    (lambda data: data.pop("active"), "缺 active"),
    (lambda data: data.update({"active": "not-a-dict"}), "active 非对象"),
    (lambda data: data.update({"active": {}}), "active 空对象"),
    (lambda data: data.update({"active": {"kid": "x"}}), "缺 material"),
])
def test_r15_06b_broken_structure_is_rejected(tmp_path, monkeypatch, mutate_fn, label):
    """结构破损 → 拒绝，不尝试"尽量解析"。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()

    _rewrite_ring(d, mutate_fn)

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert str(exc.value), f"{label}: 没给原因"


@WIN_ONLY
def test_r15_06c_non_json_key_file_is_rejected(tmp_path, monkeypatch):
    """压根不是 JSON → 拒绝。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    _ring_path(d).write_text("这是明文，不是 JSON", encoding="utf-8")
    seal_key.reset_cache()

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert "JSON" in str(exc.value), str(exc.value)


# ====================================================================
# 场景 7：权限不符
# ====================================================================
@WIN_ONLY
def test_r15_07_acl_violation_is_rejected_even_when_strict_off(tmp_path, monkeypatch):
    """ACL 不合规 → 拒绝，**且不受 ``STRICT_PERMS=0`` 影响**。

    「宽松模式」能放宽的只是冗余文本检查；"谁能访问密钥"这件事没有宽松档位。
    """
    from content_quality import _win_acl

    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    sealed = trust.seal_record(_notice())

    user = _win_acl.current_user_sid()
    _win_acl.harden(d, is_dir=True,
                    sids=[_win_acl.SID_SYSTEM, _win_acl.SID_ADMINISTRATORS,
                          user, "S-1-5-11"])
    monkeypatch.setenv(seal_key.ENV_STRICT_PERMS, "0")
    seal_key.reset_cache()

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert "ACL" in str(exc.value), str(exc.value)

    _assert_gate_closed(sealed)


# ====================================================================
# 场景 8：其他"不能有"的东西
# ====================================================================
def test_r15_08_no_hardcoded_or_default_key():
    """源码里不得出现硬编码密钥 / 默认密钥 / 兜底密钥。"""
    src = (ROOT / "content_quality" / "seal_key.py").read_text(encoding="utf-8")
    # 去掉注释与文档串后，不应出现长十六进制/长 base64 字面量
    code_lines = [ln for ln in src.splitlines()
                  if not ln.strip().startswith("#")]
    code = "\n".join(code_lines)

    suspicious = re.findall(r"""["'][A-Za-z0-9+/=]{32,}["']""", code)
    assert not suspicious, f"疑似硬编码密钥字面量：{suspicious[:3]}"

    hex_literals = re.findall(r"""["'](?:[0-9a-fA-F]{32,})["']""", code)
    assert not hex_literals, f"疑似硬编码十六进制密钥：{hex_literals[:3]}"

    # 必须真的用随机源生成
    assert "secrets.token_bytes" in code, "密钥不是用 secrets 生成的"
    # 不得存在"默认密钥"后门
    for bad in ("DEFAULT_KEY", "FALLBACK_KEY", "BUILTIN_KEY", "DEV_KEY"):
        assert bad not in code, f"源码出现可疑兜底密钥标识：{bad}"


def test_r15_08b_no_silent_key_substitution():
    """``load()`` 里不允许"读失败就新建一把"的降级分支。"""
    src = (ROOT / "content_quality" / "seal_key.py").read_text(encoding="utf-8")
    # load 的实现只有"文件在就读、不在就建"，不允许 except 后转 _create
    start = src.index("def load(")
    end = src.index("def reload(")
    body = src[start:end]
    assert "_create" in body and "_read" in body
    assert "except" not in body, (
        "load() 出现了异常捕获分支 —— 可能导致「读失败就换一把新密钥」的静默降级")

    # 换新密钥只能是显式的 rotate()
    assert src.count("_create(path)") == 1, "创建密钥的入口应当唯一"


@WIN_ONLY
def test_r15_08c_gate_closes_for_every_failure_mode(tmp_path, monkeypatch):
    """汇总：逐个破坏方式下，最终闸门都必须关着（不漏一个）。"""
    d = _isolate(monkeypatch, tmp_path)
    seal_key.load()
    sealed = trust.seal_record(_notice())

    # 对照：密钥正常时闸门是开的
    ok, reason = _gate(sealed)
    assert ok is True, f"对照组失败，后续断言无意义：{reason}"

    breakages = [
        ("raw 明文", lambda data: data["active"].update(
            {"material": "raw:" + base64.b64encode(b"\x01" * 32).decode()})),
        ("密文篡改", lambda data: data["active"].update(
            {"material": "dpapi:" + base64.b64encode(os.urandom(160)).decode()})),
        ("kid 不自洽", lambda data: data["active"].update({"kid": "ffffffff"})),
        ("格式版本", lambda data: data.update({"format": "ttauto-seal-key/0"})),
        ("active 缺失", lambda data: data.pop("active", None)),
    ]

    original = _ring_path(d).read_text(encoding="utf-8")
    for label, fn in breakages:
        _ring_path(d).write_text(original, encoding="utf-8")
        _rewrite_ring(d, fn)
        with pytest.raises(seal_key.SealKeyError):
            seal_key.load()
        _assert_gate_closed(sealed)

    # 恢复后闸门重新打开 —— 证明上面的"关"是密钥问题，不是别的原因
    _ring_path(d).write_text(original, encoding="utf-8")
    seal_key.reset_cache()
    ok, reason = _gate(sealed)
    assert ok is True, f"恢复密钥后闸门仍关闭：{reason}"
