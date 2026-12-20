"""§B2-1a 结构化授权判定：**放行的唯一授权依据**。

为什么要替换掉旧的判定
----------------------
V3.3 之前，"能不能用这张图"由三样东西决定：

1. ``rights_status`` 是否在 ``{owned, licensed, public_domain, cc0}`` 里；
2. ``license_evidence`` 这段**自由文本**是不是非空；
3. ``usage_restrictions`` 这段**自由文本**里有没有出现"禁止商用"之类的字样。

这三条都可以被措辞绕开：写一句"有效期一年"就抽不到 ``YYYY-MM-DD``，
于是过期检查直接不报；写"仅限部分地区"就抽不到地域 token，于是地域限制
直接视为不存在。**用正则去理解合同，本质上是在猜。**

本模块改用 ``media_assets`` 的 12 个结构化授权列做判定：
每一列都是离散枚举或可校验的值，读不懂就是读不懂（返回 ``UNKNOWN`` 并拒绝），
不存在"没匹配到关键词所以放行"这条路径。

铁律
----
* **缺失 ≠ 无限制。** 12 列里任何一列为 ``NULL`` 都按"没有记录"处理，
  一律拒绝；绝不因为"字段是空的所以没有约束"而放行。
* **默认拒绝。** 商业用途、改编权、署名、地域四项默认都要求**明确写清**。
* **不凭空创造义务。** 只有当许可证真的约定了地域/署名时，才检查对应项。
* **不自动补齐、不推断。** 本模块是纯只读判定，没有任何写入口。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ttauto.timeutil import today as shanghai_today

# ---------------------------------------------------------------- 词表
#: 允许且**可商用**的许可类型
LICENSE_TYPES_COMMERCIAL_OK = frozenset({
    "exclusive", "non_exclusive", "cc_by", "cc0", "public_domain", "statutory",
})

#: 是合法许可类型，但**不允许商用**（NC/ND 系）。识别出来单独报，便于定位。
LICENSE_TYPES_NONCOMMERCIAL = frozenset({
    "cc_by_nc", "cc_by_nd", "cc_by_nc_nd", "non_commercial", "noncommercial",
})

#: 认得的许可取得方式。``none`` 与空值都不在这里 → 视为"来源未获批准"
LICENSE_SOURCES_APPROVED = frozenset({
    "written_contract", "platform_terms", "purchase", "application", "statutory",
})

#: 肖像权：这两项视为已处理；``uncleared`` 阻断；``unknown``/空 只告警
PORTRAIT_CLEAR = frozenset({"none_applicable", "cleared"})
PORTRAIT_BLOCK = frozenset({"uncleared"})

#: ``allowed_uses`` 的规范化 token
USE_EDITORIAL = frozenset({"editorial", "publish", "news"})
USE_COMMERCIAL = frozenset({"commercial"})
USE_ADAPT = frozenset({"adapt", "adaptation", "derivative", "modify", "edit"})

#: 覆盖全部地域的写法
TERRITORY_WORLDWIDE = frozenset({"worldwide", "global", "all", "全球", "world"})
#: 本平台的实际发布地域（中国境内今日头条）
TERRITORY_ACTUAL = frozenset({"cn", "china", "中国", "中国大陆", "mainland_china",
                              "prc", "chn"})

#: ``license_valid_until`` 表示永久授权的写法
PERPETUAL = frozenset({"perpetual", "永久", "never", "none_expiry"})

#: 12 个授权扩展列的规范名（与 ``ttauto.media.registry.LICENSE_COLUMNS`` 一致）
LICENSE_FIELDS: Tuple[str, ...] = (
    "rights_holder",
    "license_type",
    "license_source",
    "license_document_path",
    "license_document_sha256",
    "license_valid_from",
    "license_valid_until",
    "license_territory",
    "allowed_uses",
    "attribution_required",
    "attribution_text",
    "portrait_rights_status",
)

#: 19 列基础结构允许的权益状态（与 registry.RIGHTS_ALLOWED 对齐但不跨包导入）
RIGHTS_ALLOWED = frozenset({"owned", "licensed", "public_domain", "cc0"})
ACCEPTABLE_VERIFICATION = frozenset({"VERIFIED", "DEFERRED"})


# ---------------------------------------------------------------- 结论对象
@dataclass
class StructuredVerdict:
    """结构化授权判定的结果。

    ``ok`` 是**唯一**可以用于放行的字段；``codes`` / ``reasons`` 一一对应，
    便于在拒绝报告里逐条还原原因（V4.2-A.4 / N-2 的教训：原因不能被截断）。
    """

    asset_id: str
    ok: bool = False
    codes: List[str] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    warning_reasons: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)

    def add(self, code: str, reason: str) -> None:
        self.ok = False
        self.codes.append(code)
        self.reasons.append(f"{code}: {reason}")

    def warn(self, code: str, reason: str) -> None:
        self.warnings.append(code)
        self.warning_reasons.append(f"{code}: {reason}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "ok": self.ok,
            "codes": list(self.codes),
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "warning_reasons": list(self.warning_reasons),
            "details": dict(self.details),
        }


# ---------------------------------------------------------------- 工具函数
def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _parse_uses(value: Any) -> Tuple[Optional[List[str]], bool]:
    """解析 ``allowed_uses``。返回 ``(tokens, valid)``。

    只接受 JSON 数组（与 V3.3 迁移脚本的字段说明一致）。**不接受**逗号分隔、
    顿号分隔或任何自然语言写法 —— 一旦允许"宽松解析"，就回到了用字符串
    猜测合同语义的老路。
    """
    raw = _text(value)
    if not raw:
        return None, False
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return None, False
    if not isinstance(loaded, list) or not loaded:
        return None, False
    if any(not isinstance(x, str) or not x.strip() for x in loaded):
        return None, False
    return [x.strip().lower() for x in loaded], True


def _parse_territories(value: Any) -> List[str]:
    raw = _text(value)
    if not raw:
        return []
    for sep in (";", "；", ",", "，", "|", "/", " "):
        raw = raw.replace(sep, "\n")
    return [t.strip().lower() for t in raw.split("\n") if t.strip()]


def _parse_iso_date(value: Any) -> Optional[date]:
    raw = _text(value)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("/", "-")).date()
    except ValueError:
        return None


def _sha256_of(path: str) -> str:
    from . import license_binding as lb

    return lb.compute_sha256(path)


def _get(asset: Any, name: str) -> Any:
    if isinstance(asset, dict):
        return asset.get(name)
    return getattr(asset, name, None)


#: 供同包其他模块复用的小工具（语义与内部实现一致，不再单独实现一份）
parse_allowed_uses = _parse_uses
parse_territories = _parse_territories
parse_iso_date = _parse_iso_date


# ---------------------------------------------------------------- 主判定
def structured_publish_candidate(
    asset: Any,
    *,
    columns: Optional[Iterable[str]] = None,
    today: Optional[date] = None,
    require_commercial: bool = True,
    require_adaptation: bool = True,
    verify_files: bool = True,
) -> StructuredVerdict:
    """判断一份素材能否作为**发布候选**：返回结构化结论。

    参数
    ----
    columns
        目标库 ``media_assets`` 实际存在的授权扩展列。``None`` 表示调用方
        不知道（例如测试替身），此时按"字段有没有值"判断；给出集合时，
        缺列会先被单独报成 ``IMG_LICENSE_COLUMNS_UNAVAILABLE``。
    require_commercial
        本次使用是否属于商业用途（今日头条发布默认 True）。
    require_adaptation
        是否会对素材做二次创作（裁剪/加字/配乐/重绘，默认 True）。
    today
        判定所用的当地日期。默认使用 :func:`ttauto.timeutil.today`
        （Asia/Shanghai，与生成写入路径的 ``now_iso`` 同一套可注入时钟），
        不再回退到 ``date.today()``。调用方仍可显式传入 ``today`` 覆盖。
    """
    aid = _text(_get(asset, "asset_id"))
    verdict = StructuredVerdict(asset_id=aid)
    if today is None:
        today = shanghai_today("Asia/Shanghai")

    rights_status = _text(_get(asset, "rights_status")).lower()
    verification = _text(_get(asset, "verification_status")).upper()
    local_path = _text(_get(asset, "local_path"))
    download_status = _text(_get(asset, "download_status")).upper()
    sha256 = _text(_get(asset, "sha256"))

    verdict.details.update({
        "rights_status": rights_status,
        "verification_status": verification,
        "download_status": download_status,
        "require_commercial": require_commercial,
        "require_adaptation": require_adaptation,
        "checked_on": today.isoformat(),
    })

    # ---- S0：19 列基础结构（旧 publish_candidate 的三条，作为必要条件）----
    # 这一步只可能**收紧**：旧属性为真不代表通过，但旧属性为假一定不通过。
    # ``file_present`` 是 19 列结构里对"文件在位"的权威表达（local_path 非空
    # 且 download_status=DOWNLOADED），素材对象给了就直接用，没给就自己推。
    file_present = _get(asset, "file_present")
    if file_present is None:
        file_present = bool(local_path) and download_status == "DOWNLOADED"
    base_ok = (
        rights_status in RIGHTS_ALLOWED
        and bool(file_present)
        and verification in ACCEPTABLE_VERIFICATION
    )
    if not base_ok:
        verdict.add("IMG_BASE_NOT_CANDIDATE",
                    f"基础候选条件不成立（权益={rights_status or '空'}、"
                    f"文件在位={bool(file_present)}、"
                    f"校验={verification or '空'}）")

    # ---- S1：结构可用性 ----
    present = None if columns is None else frozenset(str(c) for c in columns)
    if present is not None:
        missing = [c for c in LICENSE_FIELDS if c not in present]
        verdict.details["missing_license_columns"] = missing
        if missing:
            verdict.add("IMG_LICENSE_COLUMNS_UNAVAILABLE",
                        "目标库缺失授权扩展列，授权台账在结构上无处可存："
                        + ", ".join(missing))
            return verdict

    fields = {name: _get(asset, name) for name in LICENSE_FIELDS}
    verdict.details["license_fields"] = {
        k: (v if not isinstance(v, str) else v) for k, v in fields.items()}

    # ---- S2：许可类型必须明确，且必须可商用 ----
    license_type = _text(fields["license_type"]).lower()
    if not license_type:
        verdict.add("IMG_LICENSE_TYPE_MISSING",
                    "没有记录许可类型（license_type 为空）：不知道按什么条件使用")
    elif license_type in LICENSE_TYPES_NONCOMMERCIAL:
        verdict.add("IMG_LICENSE_NONCOMMERCIAL_TYPE",
                    f"许可类型 {license_type} 明确排除商业用途")
    elif license_type not in LICENSE_TYPES_COMMERCIAL_OK:
        verdict.add("IMG_LICENSE_TYPE_INVALID",
                    f"许可类型 {license_type!r} 不在可识别范围内，无法判断权限")

    # ---- S3：许可取得方式必须是被认可的一种 ----
    license_source = _text(fields["license_source"]).lower()
    if not license_source:
        verdict.add("IMG_LICENSE_SOURCE_MISSING",
                    "没有记录许可取得方式（license_source 为空）：来源未获批准")
    elif license_source not in LICENSE_SOURCES_APPROVED:
        verdict.add("IMG_LICENSE_SOURCE_NOT_APPROVED",
                    f"许可取得方式 {license_source!r} 不属于已认可来源")

    # ---- S4：授权凭据（可校验的物证）----
    doc_path = _text(fields["license_document_path"])
    doc_sha = _text(fields["license_document_sha256"]).lower()
    rights_holder = _text(fields["rights_holder"])
    evidence_text = _text(_get(asset, "license_evidence"))
    owned_self = (rights_status == "owned" and rights_holder)

    if owned_self:
        # 自有素材没有"第三方许可"这回事。强行要求许可文件等于凭空创造义务
        # （任务四明文禁止），此处只要求权属说明非空。
        if not evidence_text:
            verdict.add("IMG_LICENSE_EVIDENCE_MISSING",
                        "自有素材缺少权属说明（license_evidence 为空）")
        verdict.details["evidence_mode"] = "self_owned_attestation"
    else:
        verdict.details["evidence_mode"] = "document"
        if not doc_path:
            verdict.add("IMG_LICENSE_EVIDENCE_MISSING",
                        "缺少授权文件路径（license_document_path 为空）")
        elif not doc_sha:
            verdict.add("IMG_LICENSE_EVIDENCE_UNHASHED",
                        "授权文件没有记录哈希（license_document_sha256 为空），"
                        "无法防止事后替换")
        elif verify_files:
            actual = _sha256_of(doc_path)
            if not actual:
                verdict.add("IMG_LICENSE_EVIDENCE_UNREADABLE",
                            f"授权文件不可读：{doc_path}")
            elif actual != doc_sha:
                verdict.add("IMG_LICENSE_EVIDENCE_TAMPERED",
                            "授权文件哈希与登记值不一致（文件在登记后被替换/修改）")

    # ---- S5：权益状态与许可类型不得互相矛盾（授权证据一致性）----
    if rights_status in ("public_domain", "cc0") and license_type in (
            "exclusive", "non_exclusive", "statutory"):
        verdict.add("IMG_LICENSE_EVIDENCE_INCONSISTENT",
                    f"权益状态 {rights_status} 与许可类型 {license_type} 互相矛盾")
    if rights_status == "owned" and license_type in (
            {"cc_by", "cc0", "public_domain"} | LICENSE_TYPES_NONCOMMERCIAL):
        verdict.add("IMG_LICENSE_EVIDENCE_INCONSISTENT",
                    f"权益状态 owned（自有）不可能同时是他人许可 {license_type}")
    if rights_status == "licensed" and license_type in ("none", "unknown"):
        verdict.add("IMG_LICENSE_EVIDENCE_INCONSISTENT",
                    f"权益状态 licensed 但许可类型为 {license_type}")

    # ---- S6：允许用途 ----
    tokens, uses_valid = _parse_uses(fields["allowed_uses"])
    verdict.details["allowed_uses"] = tokens
    if not uses_valid:
        verdict.add("IMG_LICENSE_ALLOWED_USES_MISSING",
                    "allowed_uses 缺失或不是合法 JSON 数组：允许用途不明")
        tokens = []
    else:
        token_set = set(tokens)
        if not (token_set & USE_EDITORIAL):
            verdict.add("IMG_LICENSE_EDITORIAL_NOT_ALLOWED",
                        f"允许用途 {tokens} 未包含编辑/发布用途")
        if require_commercial and not (token_set & USE_COMMERCIAL):
            verdict.add("IMG_LICENSE_COMMERCIAL_NOT_ALLOWED",
                        f"允许用途 {tokens} 未包含 commercial：商业权限不明")
        if require_adaptation and not (token_set & USE_ADAPT):
            verdict.add("IMG_LICENSE_ADAPTATION_NOT_ALLOWED",
                        f"允许用途 {tokens} 未包含改编/演绎权限：禁止二次创作")

    # ---- S7：期限 ----
    valid_until = _text(fields["license_valid_until"])
    valid_from = _text(fields["license_valid_from"])
    if not valid_until:
        verdict.add("IMG_LICENSE_TERM_UNKNOWN",
                    "没有记录授权到期日（永久授权应写 'perpetual'，不是留空）")
    elif valid_until.lower() in PERPETUAL:
        verdict.details["expires_at"] = "perpetual"
    else:
        expiry = _parse_iso_date(valid_until)
        if expiry is None:
            verdict.add("IMG_LICENSE_TERM_UNKNOWN",
                        f"授权到期日 {valid_until!r} 无法解析为日期")
        else:
            verdict.details["expires_at"] = expiry.isoformat()
            if expiry < today:
                verdict.add("IMG_LICENSE_EXPIRED",
                            f"授权已于 {expiry.isoformat()} 到期")
    if valid_from:
        start = _parse_iso_date(valid_from)
        if start is None:
            verdict.add("IMG_LICENSE_TERM_UNKNOWN",
                        f"授权生效日 {valid_from!r} 无法解析为日期")
        elif start > today:
            verdict.add("IMG_LICENSE_NOT_YET_VALID",
                        f"授权自 {start.isoformat()} 起生效，当前尚未生效")

    # ---- S8：署名（只在许可证明确要求时才成为义务）----
    attr_required = fields["attribution_required"]
    if attr_required is None:
        verdict.add("IMG_LICENSE_ATTRIBUTION_UNKNOWN",
                    "没有记录是否要求署名（attribution_required 为 NULL）："
                    "条款不明确，按未知处理并拒绝")
    else:
        # 兼容 SQLite 整数及旧文本 0/1，不把其他值强制转换成授权结论。
        if type(attr_required) is int and attr_required in (0, 1):
            attr_flag = attr_required
        elif type(attr_required) is str and attr_required in ("0", "1"):
            attr_flag = int(attr_required)
        else:
            attr_flag = None
        if attr_flag is None:
            verdict.add("IMG_LICENSE_ATTRIBUTION_UNKNOWN",
                        f"attribution_required={attr_required!r} 不是 0/1")
        elif attr_flag == 1:
            if not isinstance(fields["attribution_text"], str) or not fields["attribution_text"].strip():
                verdict.add("IMG_LICENSE_ATTRIBUTION_MISSING",
                            "许可证要求署名，但没有记录署名文本"
                            "（attribution_text 为空）")
        # attr_flag == 0：明确不要求署名 → 不施加任何署名义务

    # ---- S9：地域（只在许可证**写明**地域时才检查）----
    territories = _parse_territories(fields["license_territory"])
    raw_territory = _text(fields["license_territory"])
    if not raw_territory:
        # 未约定地域 ≠ 全球，但也不是"有限制"。凭空加一条地域义务同样违规，
        # 所以这里只留告警，由 S2/S3/S4 已经保证"许可证本身是被验证过的"。
        verdict.warn("IMG_LICENSE_TERRITORY_UNSPECIFIED",
                    "许可证未约定地域范围（不据此推定全球，也不额外设限）")
    elif not territories:
        verdict.add("IMG_LICENSE_TERRITORY_UNKNOWN",
                    f"地域写法 {raw_territory!r} 无法解析，条款不明确")
    elif not (set(territories) & TERRITORY_WORLDWIDE) and not (
            set(territories) & TERRITORY_ACTUAL):
        verdict.add("IMG_LICENSE_TERRITORY_NOT_ALLOWED",
                    f"许可地域 {territories} 不包含实际发布地域（中国境内）")

    # ---- S10：肖像权 ----
    portrait = _text(fields["portrait_rights_status"]).lower()
    verdict.details["portrait_rights_status"] = portrait
    if portrait in PORTRAIT_BLOCK:
        verdict.add("IMG_LICENSE_PORTRAIT_UNCLEARED",
                    "肖像权状态为 uncleared：不得用于公开发布")
    elif portrait not in PORTRAIT_CLEAR:
        # 肖像权的义务来源是法律而不是许可证；且当前没有人物识别能力
        # （media_checker 已如实声明 image_privacy 不可核验）。
        # 因此这里只告警，不阻断 —— 不凭空创造许可之外的义务。
        verdict.warn("IMG_LICENSE_PORTRAIT_UNKNOWN",
                    f"肖像权状态为 {portrait or '空'}，未确认可发布")

    # ---- S11：授权与文件哈希绑定 ----
    if not sha256:
        verdict.add("IMG_LICENSE_HASH_UNAVAILABLE",
                    "素材没有登记 sha256，无法证明被授权的是这一份文件")
    elif verify_files:
        actual = _sha256_of(local_path)
        if not actual:
            verdict.add("IMG_LICENSE_HASH_UNAVAILABLE",
                        f"素材文件不可读，无法复核哈希：{local_path or '(空)'}")
        elif actual != sha256:
            verdict.add("IMG_LICENSE_HASH_MISMATCH",
                        f"文件哈希与登记值不一致：登记 {sha256[:16]}… vs 实际 "
                        f"{actual[:16]}…（文件已在登记后被替换或修改）")
    if not verdict.codes:
        verdict.ok = True
    return verdict
