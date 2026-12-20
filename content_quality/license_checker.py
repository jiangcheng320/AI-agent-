"""§9（授权面）版权与许可审核：**授权不是"有文件"就算有。**

7 项逐条核：
    可追溯来源 / 作者或权利方 / 许可证明 / 商用许可 / 转载许可 /
    改编许可 / 地域与期限限制

核心规则（来自指令，也来自现实教训）：
* **非 VERIFIED 的授权一律不得自动放行。** ``unknown`` 不是"也许可以"，
  是"不可以"。公开可访问 ≠ 有转载许可。
* 期限过期、禁止商用、地域不符 → 直接否决。
* 权利人/许可证明缺失 → 不得进入 READY，需人工补齐。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from ttauto.timeutil import today as shanghai_today

from .config import ReviewConfig
from . import license_binding as lb
from . import license_policy as lp
from .models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_NOT_APPLICABLE,
    CHECK_PASS,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    Finding,
    ReviewContext,
)

CHECKER = "license_checker"

RIGHTS_ALLOWED = frozenset({"owned", "licensed", "public_domain", "cc0"})
VERIFIED_STATUSES = frozenset({"VERIFIED"})
#: DEFERRED = 已做能做的校验，但仍有未完成项（如缺 FFmpeg）
ACCEPTABLE_STATUSES = frozenset({"VERIFIED", "DEFERRED"})

_NO_COMMERCIAL = ("禁止商用", "不可商用", "不得用于商业", "非商业使用",
                  "仅限个人", "non-commercial", "noncommercial")
_NEED_ATTRIBUTION = ("需署名", "须署名", "注明出处", "署名作者", "attribution")
_NO_DERIVATIVE = ("禁止改编", "不得改编", "禁止演绎", "no derivative", "noderivs")
_TERRITORY = re.compile(r"(?:仅限|限|适用)([\u4e00-\u9fa5]{2,8})(?:地区|地域|境内)")
_EXPIRY = re.compile(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})")


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence, suggestion=suggestion,
                   basis=basis, checker=CHECKER)


@dataclass
class LicenseVerdict:
    asset_id: str
    media_type: str
    rights_status: str
    verification_status: str
    commercial_ok: bool
    republication_ok: bool
    adaptation_ok: bool
    territory: str = ""
    expires_at: str = ""
    expired: bool = False
    reasons: List[str] = field(default_factory=list)
    #: 本条素材是否带 12 列结构化授权台账（有则本判定的结论来自结构，而非正则）
    structured: bool = False
    #: 结构化判定的阻断码（来自 :mod:`license_policy`）
    structured_codes: List[str] = field(default_factory=list)
    structured_reasons: List[str] = field(default_factory=list)
    structured_warnings: List[str] = field(default_factory=list)
    structured_detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def releases(self) -> bool:
        return (self.rights_status in RIGHTS_ALLOWED
                and self.verification_status in ACCEPTABLE_STATUSES
                and self.commercial_ok and self.republication_ok
                and not self.expired
                and not self.structured_codes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "media_type": self.media_type,
            "rights_status": self.rights_status,
            "verification_status": self.verification_status,
            "commercial_ok": self.commercial_ok,
            "republication_ok": self.republication_ok,
            "adaptation_ok": self.adaptation_ok,
            "territory": self.territory,
            "expires_at": self.expires_at,
            "expired": self.expired,
            "releases": self.releases,
            "reasons": list(self.reasons),
            "structured": self.structured,
            "structured_codes": list(self.structured_codes),
            "structured_reasons": list(self.structured_reasons),
            "structured_warnings": list(self.structured_warnings),
            "structured_detail": dict(self.structured_detail),
        }


def _parse_expiry(text: str) -> Optional[str]:
    m = _EXPIRY.search(text or "")
    if not m:
        return None
    y, mo, d = (int(g) for g in m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


# ---- D-059：许可证明（license_evidence）里只有「到期类」日期才算到期日 ----
# 证明文本按 ；;。，,、| 与换行切段；段内每个日期取它前面的「键」（上一个日期或段首到该日期之间的文字，
# 去掉 = : ： 等分隔）。键经 NFKC、转小写、去空白与 _ - · . 后：
#   * 含下列到期类词，或以「至」「止」「到」结尾 → 到期类，算到期日；
#   * 日期后紧跟到期类后缀（如「2025-01-01前有效」「…到期」「…为止」）→ 到期类；
#   * 键为空（没有任何键可归属的裸日期）→ 无法判定类别，按更严一侧仍算到期日（与改前同）；
#   * 其他有键的日期（生成时间、采集时间、发布时间、政策版本、授权日期等）→ 不当到期日。
# D-059b 第 1 项（负责人 01:53 授权）：上面的「到期类白名单」口径已反转为**非到期键白名单**，
# 见 :data:`NON_EXPIRY_KEYS` 与 :func:`_evidence_expiry_dates`。下面的到期类词表只作历史保留，不再参与判定。
_EXPIRY_KEY_TOKENS = (
    "到期", "有效期", "有效至", "有效截止", "截止", "截至", "届满", "期满", "失效", "过期", "终止",
    "期限", "有效", "valid", "until", "through", "thru", "expir", "enddate", "endson",
    "termination", "deadline",
)
_EXPIRY_KEY_ENDINGS = ("至", "止", "到")
_EXPIRY_SUFFIX_TOKENS = (
    "前", "到期", "止", "为止", "截止", "失效", "过期", "届满", "期满", "终止", "expir",
)
_EVIDENCE_SEGMENT = re.compile(r"[；;。，,、|\n\r]+")
_KEY_STRIP = " \t=:：-—–>→是为于在的（）()[]【】「」\"'"


def _norm_key(text: str) -> str:
    return re.sub(r"[\s_\-·.]+", "", text.lower())


def _expiry_key(key: str) -> bool:
    k = _norm_key(key)
    return any(t in k for t in _EXPIRY_KEY_TOKENS) or k.endswith(_EXPIRY_KEY_ENDINGS)


def _expiry_suffix(after: str) -> bool:
    s = _norm_key(after.lstrip(_KEY_STRIP))
    return any(s.startswith(t) for t in _EXPIRY_SUFFIX_TOKENS)


# ---- D-059b 第 1 项：反向白名单——带键的日期默认都是到期日 ----
# 只有键名规范化后**完全等于**下列明确的非到期键，才不当到期日。规范化：NFKC、去零宽字符与软连字符、
# 去空白、小写；同形字（如西里尔字母）不做转换，不匹配即按到期处理。前后的分隔符（= : ： 为 等，
# 见 ``_KEY_STRIP``）在规范化之后剥掉。裸日期（无键）、区间、日期后「前 / 到期」等到期类后缀维持严口径：
# 一律算到期日（后缀即使跟在非到期键的日期后面也算）。
#: 负责人点名的 25 个非到期键
NON_EXPIRY_KEYS_AUTHORIZED = (
    "生成时间", "生成日期", "创建时间", "创建日期", "采集时间", "抓取时间", "发布时间", "发布日期",
    "上传时间", "记录时间", "签署日期", "授权开始", "生效日期", "起始日期",
    "generated_at", "created_at", "captured_at", "fetched_at", "published_at", "uploaded_at",
    "recorded_at", "signed_at", "valid_from", "start_date", "effective_date",
)
#: 补录：本系统自生成证明里实际用到、确属非到期含义的键（来源见 DECISIONS D-059b）
#:  * 「政策版本」：ttauto/media/ai_illustration.py 的 build_evidence 写 ``政策版本={POLICY_VERSION}``，
#:    值为提示词政策版本号（如 2026-11-13.1），是版本标识，不是期限。
NON_EXPIRY_KEYS_SYSTEM = ("政策版本",)
NON_EXPIRY_KEYS = frozenset(NON_EXPIRY_KEYS_AUTHORIZED + NON_EXPIRY_KEYS_SYSTEM)
#: 规范化时去掉的零宽字符与软连字符
_INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u180e\u00ad]")
#: D-059b 差分发现：日期正则只吃到「年-月-日」数字，「2026年11月1日前」「2026-11-01T08:00:00+08:00到期」
#: 的后缀前面还留着「日」或时刻/时区，导致到期后缀漏判。判断后缀前先剥掉这段日期尾巴（只会更严）。
_DATE_TAIL = re.compile(r"^\s*[日号]?(?:\s*[T ]?\s*\d{1,2}[:时点]\d{1,2}分?(?::?\d{1,2}(?:\.\d+)?秒?)?)?"
                        r"(?:\s*(?:Z|[+-]\d{2}:?\d{2}))?")


# ---- D-059c（负责人 02:33）：正向白名单——白名单键的日期只有「日期本体 + 可选的已知非到期尾巴」且整段到此
# 结束、后一段是新的「键=值」时才不当到期日；其余一律算到期日（最严）。D-059b 的 _DATE_TAIL + 到期后缀判断
# 不再用于判定（保留作历史）。已知非到期尾巴只有：「日」；时刻（HH:MM[:SS]、HH时[MM分[SS秒]]、HH点[MM分]，
# 只有小时也算，可带「上午/下午/晚上」，ISO 的 T 前缀与紧随时刻的 Z）；时区（UTC、GMT、CST，可带 ±n 或
# ±hh:mm；或 +08:00 这类偏移）；括注「（北京时间）」（全/半角括号，NFKC 后同形）。按此顺序可组合，不能有其他内容。
# D-059d（负责人 03:18，只收紧）：
#  P1 时区最多出现一次（Z 只能紧跟「时:分」且其后不得再接时区；Z+08:00、Z UTC、UTC+08:00 GMT 等叠加一律不合法）；
#  P2 时刻取值：时 0–23、分秒 0–59（24:00、24时、99:99 不合法）；上午/下午/晚上 只配 1–12 时；
#  P3 只认 ASCII 数字（显式 [0-9]）；全角数字在规范化处先转 ASCII（「政策版本」.序号 不认全角），
#     其他 Unicode 数字（阿拉伯文、天城文、数学字体等）所在的日期/尾巴一律不享受非到期例外。
_H24 = r"(?:[01]?[0-9]|2[0-3])"
_H12 = r"(?:0?[1-9]|1[0-2])"
_MM = r"[0-5][0-9]"
_M_CN = r"[0-5]?[0-9]"
_AMPM = r"(?:上午|下午|晚上)\s*"
_COLON_SECS = r"(?::" + _MM + r"(?:\.[0-9]+)?)?"
_TIME_COLON = (r"(?:[T ]\s*)?(?:" + _AMPM + _H12 + r":" + _MM + _COLON_SECS
               + r"|" + _H24 + r":" + _MM + _COLON_SECS + r")")
_TIME_CN = (r"(?:[T ]\s*)?(?:" + _AMPM + _H12 + r"|" + _H24 + r")[时点]"
            r"(?:\s*" + _M_CN + r"分(?:\s*" + _M_CN + r"秒)?)?")
_TAIL_TIME = r"(?:" + _TIME_COLON + r"|" + _TIME_CN + r")"
_OFF_H = r"(?:0?[0-9]|1[0-4])"
_TAIL_ZONE = (r"(?:(?:UTC|GMT|CST)(?:\s*[+-]\s*" + _OFF_H + r"(?::?" + _MM + r")?)?"
              r"|[+-](?:0[0-9]|1[0-4]):?" + _MM + r")")
_LEGAL_TAIL = re.compile(
    r"^\s*(?:日)?\s*(?:" + _TIME_COLON + r"Z|(?:" + _TAIL_TIME + r")?\s*(?:" + _TAIL_ZONE + r")?)"
    r"\s*(?:\(北京时间\))?\s*$")
#: 系统键「政策版本」的值是 POLICY_VERSION 版本号（如 2026-11-13.1），日期正则只吃到 2026-11-13，
#: 余下「.序号」（1–3 位 ASCII 数字）整段结束才算合法（只对该键；后面再接任何内容仍算到期日）。
_POLICY_VERSION_KEY = "政策版本"
_POLICY_VERSION_TAIL = re.compile(r"^\.[0-9]{1,3}$")
#: 后一段须是新的「键=值」（键里不含日期）
_NEXT_KV = re.compile(r"^\s*[^=:：0-9]{1,40}?\s*[=:：]")
#: D-059d P4：到期词完整表（在去零宽/软连字符、去空白、NFKC、小写、同形字统一之后匹配）
_NEXT_EXPIRY_WORDS = re.compile(
    r"到期|失效|过期|過期|截止|截至|届满|屆滿|期满|期滿|终止|終止|终了|終了|结束|結束|作废|作廢|停用|"
    r"不得使用|禁止使用|停止使用|不得晚于|最晚使用|有效期|有效至|有効|期限|"
    r"until|till|expir|expire|exp(?![a-z])|valid|end|lapse|terminat|sunset|notafter|deadline|through|thru",
    re.IGNORECASE)
#: 同形字统一（只用于到期词检查，取更严：把西里尔/希腊字母里与拉丁同形者映射为拉丁）
_HOMOGLYPHS = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "і": "i", "ј": "j", "ѕ": "s",
    "к": "k", "м": "m", "т": "t", "н": "h", "в": "b", "ԁ": "d", "ɡ": "g", "ӏ": "l", "ո": "n", "ս": "u",
    "α": "a", "ε": "e", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "ι": "i", "κ": "k", "ν": "v", "χ": "x",
    "ı": "i", "ⅰ": "i", "ℓ": "l",
})
#: P3：标记非 ASCII 数字的占位符（不是数字，不会被日期/尾巴正则吃到）
_DIGIT_MARK = "\ufffd"


def _norm_words(text: str) -> str:
    """D-059d P4：到期词检查用的规范化：NFKC → 去零宽/软连字符 → 去全部空白 → 小写 → 同形字统一。"""
    t = unicodedata.normalize("NFKC", text or "")
    t = _INVISIBLE.sub("", t)
    t = re.sub(r"\s+", "", t).lower()
    return t.translate(_HOMOGLYPHS)


def _has_expiry_words(text: str) -> bool:
    return bool(_NEXT_EXPIRY_WORDS.search(_norm_words(text)))


def _mark_digits(text: str, *, keep_fullwidth: bool) -> str:
    """把非 ASCII 的数字类字符替换为占位符（长度与其 NFKC 结果相同，便于与 NFKC 全文逐位对齐）。
    ``keep_fullwidth`` 为真时全角数字先转 ASCII；否则全角也标记。"""
    out = []
    for ch in text or "":
        if "0" <= ch <= "9":
            out.append(ch)
            continue
        if keep_fullwidth and "\uff10" <= ch <= "\uff19":
            out.append(chr(ord(ch) - 0xFF10 + 0x30))
            continue
        n = unicodedata.normalize("NFKC", ch)
        if unicodedata.digit(ch, None) is not None or unicodedata.decimal(ch, None) is not None \
                or any("0" <= x <= "9" for x in n) or any(x.isdigit() for x in n):
            out.append(_DIGIT_MARK * max(1, len(n)))
        else:
            out.append(ch)
    return "".join(out)


def _legal_nonexpiry_value(key_norm: str, tail: str, tail_policy: Optional[str] = None) -> bool:
    """``tail``：已把非 ASCII（全角除外，已转 ASCII）数字标记过的尾巴；``tail_policy``：连全角也标记的尾巴。"""
    if _DIGIT_MARK in tail:
        return False
    if key_norm == _POLICY_VERSION_KEY:
        tp = tail if tail_policy is None else tail_policy
        if _DIGIT_MARK not in tp and _POLICY_VERSION_TAIL.match(tp):
            return True
        # D-059c 收紧（负责人 02:55 裁定②）：「.序号」只能单独紧接段尾，不能与时刻/时区/括注组合（前后都不行）。
        # 该键下尾巴里任何「.数字」（含时刻小数秒，如 T08:00:00.1）都视为「时刻再接 .序号」→ 算到期日。
        if re.search(r"\.[0-9]", tail):
            return False
    return bool(_LEGAL_TAIL.match(tail))


def _next_segment_ok(nxt: Optional[str]) -> bool:
    if nxt is None:
        return True
    if not _NEXT_KV.match(nxt):
        return False            # 「，到期」「；该日到期」「|到期」：分段接续内容一律算到期（负责人已拍板）
    if not _EXPIRY.search(nxt) and _has_expiry_words(nxt):
        return False            # D-059d P4：无日期的键=值，键与值规范化后命中到期词 → 算到期
    return True


def _later_free_text_ok(later: List[str]) -> bool:
    """D-059d P4：白名单日期之后、直到下一个带日期的段为止，各段（含第三段起的自由文本）都不得含到期词。"""
    for seg in later:
        if _EXPIRY.search(seg):
            return True         # 带日期的段由它自己按全套口径判
        if seg.strip() and _has_expiry_words(seg):
            return False
    return True


# ---- D-059e（负责人 12-04 12:04）：结构化封闭白名单——词表不再给放行，只追加拦截 ----
# 白名单键的日期除满足 D-059d 合法尾巴外，同一字段里**其后每一段**都必须是下列之一，否则该日期算到期日：
#   * 「已知证明键=值」：键在 NFKC 后与 EVIDENCE_KEYS 逐字相等（不去空白以外的任何字符、不转小写；含不可见
#     字符、组合附加符、同形字等一律不匹配），分隔符只认「=」（NFKC 后），值按该键的口径单独校验；
#   * 本系统证明里日期之后的固定句（EVIDENCE_FIXED_SENTENCES），NFKC 后整段逐字相等。
# 自由文本段、未知键、键名不逐字相等的段，都使前面的白名单日期算到期日。D-059d 的后一段/后续自由文本词表检查
# 仍保留（与本条取交集，只会更严）。键与固定句只取自本系统生成证明的代码：
#   ttauto/media/ai_illustration.py build_evidence（「模型」「生成时间」「政策版本」「提示词哈希」与其后两句固定句）。
#: 值为日期、按该键自身的全套口径（白名单键 + 合法尾巴 + ASCII 数字）校验；值为空也算合法（build_evidence 可写空）
EVIDENCE_KEYS_DATE = ("生成时间", "政策版本")
#: 值为模型名：只认「（未记录）」或 ASCII 标识符；仍过到期词表（含去掉非字母后再查一遍），命中即算到期
EVIDENCE_KEY_MODEL = "模型"
#: 值为提示词 sha256（build_evidence 写 64 位小写十六进制，可为空）：只认 0–128 位小写十六进制（十六进制写不出到期词）
EVIDENCE_KEY_PROMPT_SHA = "提示词哈希"
EVIDENCE_KEYS = frozenset(EVIDENCE_KEYS_DATE + (EVIDENCE_KEY_MODEL, EVIDENCE_KEY_PROMPT_SHA))
EVIDENCE_FIXED_SENTENCES = frozenset(unicodedata.normalize("NFKC", s) for s in (
    "已施加显式「AI生成」标识", "禁止作为新闻现场实拍或真人肖像使用"))
_EVIDENCE_MODEL_UNRECORDED = unicodedata.normalize("NFKC", "（未记录）")
_EVIDENCE_MODEL_VALUE = re.compile(r"^[A-Za-z0-9._:/@+\-]{1,128}$")
_EVIDENCE_SHA_VALUE = re.compile(r"^[0-9a-f]{0,128}$")
_SEG_WS = " \t"
#: 「模型」值的额外拦截词（只追加拦截，不给放行）：QA 报告 d971c62 r2 N1 列出的词，规范化（NFKC、小写、去空白）后
#: 在值本身与「只留字母」的值上查找；残留风险见 DECISIONS D-059e（模型值仍是可写入英文词的标识符）。
_EVIDENCE_MODEL_EXTRA_WORDS = tuple(re.sub(r"\s+", "", w.lower()) for w in (
    "逾期", "超期", "失効", "満了", "无效", "失去效力", "不再有效", "撤销", "吊销", "收回授权", "取消授权",
    "下架", "禁用", "勿用", "不可使用", "不能使用", "不可再用", "为止", "到此为止", "过时", "限期",
    "过后不可用", "届时下线", "void", "revoke", "cease", "eol", "retire", "stop using",
    "do not use after", "no longer", "obsolete"))


def _key_has_hidden(text: str) -> bool:
    """D-059e：不可见字符（Cf 类，含零宽/软连字符/标签字符/函数应用等）或组合附加符（Mn/Mc/Me）。"""
    return any(unicodedata.category(ch) in ("Cf", "Mn", "Mc", "Me") for ch in text or "")


# ---- D-059f N5（负责人 12-04 13:19，明确授权改 license_checker）：「模型」值改为封闭值白名单 ----
# 不管该段在证明里的位置，「模型=」的值必须与下列之一逐字相等（NFKC 后），其余一律不合法（该证明里的日期按到期处理）。
# 名单写死在本模块，只取自代码常量（不读 config/凭据/环境变量）：
#   * 「（未记录）」：ttauto/media/ai_illustration.py build_evidence 在 provenance 无 model 时写的值；
#   * 「doubao-seedream-5-0-flash-260915」：ttauto/media/ark_image_generator.py DEFAULT_MODEL，也是三份真实证明
#     （d051p/d055p：0d16f063、3637798b、c3a8a542）里出现的唯一模型值。
# 测试锁定：本名单与 build_evidence 在上述取值下的实际输出一致；换模型须同时改本名单（否则失败关闭）。
EVIDENCE_MODEL_ALLOWED = frozenset(unicodedata.normalize("NFKC", s) for s in (
    "（未记录）", "doubao-seedream-5-0-flash-260915"))
# ---- D-059f N4：系统证明的首句（build_evidence 第一句）。只在证明**开头**逐字出现、且其后紧跟分段符（或到此结束）
# 时，它切出的段才算已知段；出现在其他位置、或被改写（如「本系统原创 AI 配图，授权于……」）都不算 ----
EVIDENCE_HEADER = unicodedata.normalize("NFKC", "本系统原创 AI 配图（自有来源，非转载）")


def _evidence_model_value_ok(value: str) -> bool:
    # D-059f N5：封闭值白名单，逐字相等；下面 D-059e 的标识符/词表口径不再给放行（保留为历史，不可达）。
    return value in EVIDENCE_MODEL_ALLOWED


def _evidence_model_value_ok_d059e(value: str) -> bool:
    """D-059e 旧口径（历史保留，不参与判定）。"""
    if value == _EVIDENCE_MODEL_UNRECORDED:
        return True
    if not _EVIDENCE_MODEL_VALUE.match(value):
        return False
    letters = re.sub(r"[^a-z]", "", _norm_words(value))
    if _has_expiry_words(value) or _NEXT_EXPIRY_WORDS.search(letters):
        return False
    if any(w in _norm_words(value) or w in letters for w in _EVIDENCE_MODEL_EXTRA_WORDS):
        return False
    return True


def _norm_nonexpiry_key(key: str) -> str:
    """D-059b：键名规范化（NFKC → 去零宽/软连字符 → 去空白 → 小写 → 剥前后分隔符）。"""
    k = unicodedata.normalize("NFKC", key or "")
    k = _INVISIBLE.sub("", k)
    k = re.sub(r"\s+", "", k).lower()
    return k.strip(_KEY_STRIP)


def _non_expiry_key(key: str) -> bool:
    if _key_has_hidden(unicodedata.normalize("NFKC", key or "")):
        return False            # D-059e：键名含不可见字符或组合附加符一律不匹配（不再先剥掉再比）
    k = _norm_nonexpiry_key(key)
    return bool(k) and k in NON_EXPIRY_KEYS


def _segment_spans(norm: str) -> List[Tuple[int, int]]:
    spans: List[Tuple[int, int]] = []
    pos = 0
    for m in _EVIDENCE_SEGMENT.finditer(norm):
        spans.append((pos, m.start()))
        pos = m.end()
    spans.append((pos, len(norm)))
    return spans


def _evidence_expiry_dates(text: str) -> List[str]:
    """许可证明里的到期日（D-059b 反向白名单 + D-059c 正向值口径 + D-059d 收紧：除非键规范化后完全等于
    非到期键、值是「日期本体 + 已知非到期尾巴」（ASCII 数字、取值合法、时区至多一次）且整段结束、后一段是
    新的「键=值」且其后直到下一个带日期段都不含到期词，否则都算），按出现顺序，ISO 格式。"""
    out: List[str] = []
    raw = text or ""
    norm = unicodedata.normalize("NFKC", raw)
    marked = unicodedata.normalize("NFKC", _mark_digits(raw, keep_fullwidth=True))
    marked_p = unicodedata.normalize("NFKC", _mark_digits(raw, keep_fullwidth=False))
    aligned = len(marked) == len(norm) and len(marked_p) == len(norm)
    spans = _segment_spans(norm)
    segs = [norm[s:e] for s, e in spans]
    seen = set()
    # D-059e 第一遍：每个日期的「本地合法」（白名单键 + ASCII 数字 + 合法尾巴），与后续段无关
    seg_matches = [list(_EXPIRY.finditer(seg)) for seg in segs]
    local_ok = {}
    for si, (s0, e0) in enumerate(spans):
        seg = segs[si]
        prev_end = 0
        for i, m in enumerate(seg_matches[si]):
            key = seg[prev_end:m.start()]
            tail = seg[m.end():]
            prev_end = m.end()
            if aligned:
                date_ascii = _DIGIT_MARK not in marked[s0 + m.start():s0 + m.end()] and all(
                    "0" <= ch <= "9" for g in m.groups() for ch in g)
                tail_m = marked[s0 + m.end():e0]
                tail_p = marked_p[s0 + m.end():e0]
            else:
                date_ascii, tail_m, tail_p = False, tail, tail
            local_ok[(si, i)] = bool(date_ascii and _non_expiry_key(key)
                                     and _legal_nonexpiry_value(_norm_nonexpiry_key(key), tail_m, tail_p))

    def _known_segment(sj: int) -> bool:
        """D-059e：第 sj 段是否为「已知证明键=合法值」或本系统固定句。"""
        seg = segs[sj].strip(_SEG_WS)
        if seg in EVIDENCE_FIXED_SENTENCES:
            return True
        if "=" not in seg:
            return False
        k, v = seg.split("=", 1)
        k, v = k.strip(_SEG_WS), v.strip(_SEG_WS)
        if k not in EVIDENCE_KEYS:
            return False        # 未知键或键名不逐字相等（含不可见/组合/同形字）
        ms = seg_matches[sj]
        if k in EVIDENCE_KEYS_DATE:
            if not v:
                return not ms
            # 值必须从日期开始、整段只此一个日期，且该日期按本键口径本地合法
            return (len(ms) == 1 and segs[sj][ms[0].start():].strip(_SEG_WS) == v
                    and segs[sj][:ms[0].start()].strip(_SEG_WS) == k + "=" and local_ok[(sj, 0)])
        if ms:
            return False        # 非日期键的值里出现日期：结构不合（该日期自身另按全套口径判）
        if k == EVIDENCE_KEY_MODEL:
            return _evidence_model_value_ok(v)
        return bool(_EVIDENCE_SHA_VALUE.match(v))

    known = [(not segs[j].strip()) or _known_segment(j) for j in range(len(segs))]
    # D-059f N4：取消「只查白名单日期之后」。证明首句只在开头逐字出现时算已知段；只要证明里出现日期，
    # 整条证明除该日期**自身所在段**外的每一段（日期前后都算）都须为空、首句、「已知证明键=合法值」或固定句，
    # 否则该日期按到期处理。日期自身所在段仍按 D-059c/d 口径（非到期键逐字白名单 + 合法尾巴 + ASCII 数字）。
    head_segs = [s for s in _EVIDENCE_SEGMENT.split(EVIDENCE_HEADER)]
    if (norm.startswith(EVIDENCE_HEADER) and segs[:len(head_segs)] == head_segs
            and (len(norm) == len(EVIDENCE_HEADER) or _EVIDENCE_SEGMENT.match(norm, len(EVIDENCE_HEADER)))):
        for j in range(len(head_segs)):
            known[j] = True
    unknown_idx = {j for j, ok in enumerate(known) if not ok}
    # D-059f N4：词表仍对整行加拦：除日期自身所在段（其键/尾巴已是逐字白名单）外，任何一段命中到期词 → 按到期处理
    word_idx = {j for j, s in enumerate(segs) if s.strip() and _has_expiry_words(s)}
    for si, (s0, e0) in enumerate(spans):
        seg = segs[si]
        matches = seg_matches[si]
        seen.update((s0 + m.start(), s0 + m.end()) for m in matches)
        nxt_seg = next((s for s in segs[si + 1:] if s.strip()), None)
        later_known = unknown_idx <= {si} and word_idx <= {si}     # D-059f N4：整条证明，不再只看日期之后
        for i, m in enumerate(matches):
            if (local_ok[(si, i)] and later_known
                    and _next_segment_ok(nxt_seg) and _later_free_text_ok(segs[si + 1:])):
                continue    # 白名单键 + 合法值 + 其后各段均为已知证明段（D-059e）+ D-059d 词表：不当到期日
            y, mo, d = (int(g) for g in m.groups())
            try:
                out.append(date(y, mo, d).isoformat())
            except ValueError:
                continue
    # D-059d P3：整段用非 ASCII 数字（阿拉伯-印度、天城文等，NFKC 不转 ASCII）写的日期，上面的 _EXPIRY
    # 因字面「20」匹配不到。逐字按十进制值转 ASCII（等长）后补扫：凡含非 ASCII 数字的日期一律算到期日，
    # 不给任何例外；只追加、不影响上面任何一项的判定（相对旧口径只会更严）。
    trans = "".join(str(unicodedata.decimal(ch)) if not ("0" <= ch <= "9")
                    and unicodedata.decimal(ch, None) is not None else ch for ch in norm)
    if trans != norm and len(trans) == len(norm):
        for m in _EXPIRY.finditer(trans):
            if (m.start(), m.end()) in seen or norm[m.start():m.end()] == trans[m.start():m.end()]:
                continue
            y, mo, d = (int(g) for g in m.groups())
            try:
                out.append(date(y, mo, d).isoformat())
            except ValueError:
                continue
    return out


# ---- D-064（负责人 12-04 14:52，授权改 license_checker）：N7 与重复日期键 ----
#: 中文数字日期写法：中文数字（〇零一二…十百千两）后接 年/月/日/号
_CN_DATE = re.compile(r"[〇○零一二三四五六七八九十百千两兩壹贰贰叁肆伍陆柒捌玖拾]+\s*[年月日号號]")
#: 阿拉伯数字的年/月/日残片（已被完整日期吃掉的部分先替换掉，剩下的才算无法解析）
_ARABIC_DATE_PART = re.compile(r"\d\s*[年月日号號]")
#: 其他日期写法：日/月/年 顺序的斜杠或横线日期、年-月（无日）、英文月份名 + 数字
_OTHER_DATE = re.compile(
    r"\d{1,2}\s*[/\-.]\s*\d{1,2}\s*[/\-.]\s*\d{2,4}"
    r"|(?<![\d.])(?:19|20)\d{2}\s*[/\-.年]\s*\d{1,2}(?![\d/\-.月])"
    r"|(?<![a-z0-9])(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*\d{1,2}(?!\d)"
    r"|(?<!\d)\d{1,2}\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)(?![a-z])",
    re.IGNORECASE)
#: 同一证明里只允许出现一次的日期键（NFKC 后逐字；键后接 = : ：）
_DUP_DATE_KEYS = EVIDENCE_KEYS_DATE


def _evidence_failclosed_reasons(text: str) -> List[str]:
    """D-064：返回「按到期失败关闭」的原因（空列表表示本项不拦）。

    * N7-a：证明里没有任何可解析的日期（``_EXPIRY`` 在 NFKC 全文与非 ASCII 数字转写后都匹配不到）时，
      到期词表对**整行**拦截；
    * N7-b：出现中文数字日期（〇一二…十 + 年/月/日）、阿拉伯数字的年/月/日残片（完整日期之外）、
      非法日期（如 2026-02-30）、或其他无法解析的日期写法（日/月/年、年-月、英文月份名）→ 一律拦；
    * 重复键：「生成时间」或「政策版本」键（NFKC、去空白与零宽后）出现两次及以上 → 拦。
    """
    out: List[str] = []
    raw = text or ""
    norm = unicodedata.normalize("NFKC", raw)
    words = _norm_words(raw)
    trans = "".join(str(unicodedata.decimal(ch)) if not ("0" <= ch <= "9")
                    and unicodedata.decimal(ch, None) is not None else ch for ch in norm)
    full = list(_EXPIRY.finditer(norm)) + (list(_EXPIRY.finditer(trans)) if trans != norm else [])
    if not full and _has_expiry_words(norm):
        out.append("证明里没有可解析的日期，但含到期类词（整行词表）")
    rest = norm
    for m in _EXPIRY.finditer(norm):
        y, mo, d = (int(g) for g in m.groups())
        try:
            date(y, mo, d)
        except ValueError:
            out.append(f"证明里的日期「{m.group(0)}」不是合法日期")
        rest = rest[:m.start()] + "\u0000" * (m.end() - m.start()) + rest[m.end():]
    rest_w = _INVISIBLE.sub("", rest)
    if _CN_DATE.search(rest_w):
        out.append("证明里有中文数字日期写法，无法解析")
    if _ARABIC_DATE_PART.search(re.sub(r"\s+", "", rest_w)):
        out.append("证明里有不完整或无法解析的年/月/日写法")
    if _OTHER_DATE.search(rest_w):
        out.append("证明里有无法解析的日期写法（日/月/年、年-月或英文月份）")
    for key in _DUP_DATE_KEYS:
        n = len(re.findall(re.escape(key) + r"[=:：]", words))
        if n >= 2:
            out.append(f"证明里「{key}」键出现 {n} 次")
    return out


def audit_asset(asset: Any, cfg: ReviewConfig, *,
                today: Optional[date] = None) -> LicenseVerdict:
    aid = str(getattr(asset, "asset_id", ""))
    mtype = str(getattr(asset, "media_type", ""))
    rights = str(getattr(asset, "rights_status", "") or "").lower()
    vstatus = str(getattr(asset, "verification_status", "") or "").upper()
    evidence = str(getattr(asset, "license_evidence", "") or "")
    restrictions = str(getattr(asset, "usage_restrictions", "") or "")
    url = str(getattr(asset, "source_url", "") or "")
    if today is None:
        today = shanghai_today("Asia/Shanghai")

    reasons: List[str] = []
    v = LicenseVerdict(aid, mtype, rights, vstatus,
                       commercial_ok=True, republication_ok=True,
                       adaptation_ok=True)

    # 1) 可追溯来源
    if not url:
        v.reasons.append("缺少来源链接，无法追溯")
    # 2) 权益状态
    if rights not in RIGHTS_ALLOWED:
        v.reasons.append(f"权益状态为 {rights or '(空)'}，未获授权")
    # 3) 许可证明
    if not evidence.strip():
        v.reasons.append("缺少许可证明（license_evidence 为空）")
    # 4) 商用
    low = restrictions.lower()
    if any(k.lower() in low for k in _NO_COMMERCIAL):
        v.commercial_ok = False
        v.reasons.append("使用限制明确禁止商用")
    elif not restrictions.strip() and rights in ("licensed", "cc0", "public_domain"):
        # 权利类型本身允许商用，但没写限制 → 视为可商用（记录说明）
        pass
    # 5) 转载
    if "禁止转载" in restrictions or "不得转载" in restrictions:
        v.republication_ok = False
        v.reasons.append("使用限制禁止转载")
    # 6) 改编
    if any(k.lower() in low for k in _NO_DERIVATIVE):
        v.adaptation_ok = False
        v.reasons.append("使用限制禁止改编")
    # 7) 地域
    m = _TERRITORY.search(restrictions)
    if m:
        v.territory = m.group(1)
        if "中国" not in v.territory and "大陆" not in v.territory:
            v.reasons.append(f"地域限制为「{v.territory}」，与本平台发布地域不符")
    # 7) 期限
    # D-059：usage_restrictions 照旧取第一个日期；license_evidence 只取到期类日期（见
    # _evidence_expiry_dates），生成时间等其他日期不再当作到期日。任一候选已过即判过期。
    evidence_expiries = _evidence_expiry_dates(evidence)
    candidates = [d for d in [_parse_expiry(restrictions)] if d] + evidence_expiries
    if candidates:
        past = sorted(d for d in candidates if date.fromisoformat(d) < today)
        expiry = past[0] if past else candidates[0]
        v.expires_at = expiry
        if past:
            v.expired = True
            v.reasons.append(f"许可已于 {expiry} 到期")
    # D-064：N7 / 重复日期键 → 按到期失败关闭（只收紧，不改上面任何判定）
    if evidence.strip():
        failclosed = _evidence_failclosed_reasons(evidence)
        if failclosed:
            v.expired = True
            v.reasons.append("许可证明到期无法确认，按到期失败关闭：" + "；".join(failclosed))

    if any(k in restrictions for k in _NEED_ATTRIBUTION):
        v.reasons.append("许可要求署名，发布时必须保留作者与出处")

    # ---- V4.2-B2-1a：结构化授权优先 ----
    # 上面的 7 项是按自由文本正则推断出来的，只作为**没有结构化台账时的兜底**。
    # 一旦素材带了 12 列台账，四项实质判断（商用/转载/改编/地域/期限/署名）
    # 全部改为读结构化字段，并且用 license_policy 给出阻断码 ——
    # 不再存在"正则没匹配到所以视为没有限制"这条路。
    structured_fields = {name: getattr(asset, name, None) for name in lp.LICENSE_FIELDS}
    ledger_flag = getattr(asset, "license_ledger_present", None)
    if ledger_flag is None:
        # 测试替身/外部对象没有这个属性 → 按"字段有没有值"判断
        use_structured = any(x is not None for x in structured_fields.values())
    else:
        use_structured = bool(ledger_flag)
    if use_structured:
        v.structured = True
        tokens, uses_valid = lp.parse_allowed_uses(structured_fields.get("allowed_uses"))
        if uses_valid:
            token_set = set(tokens or [])
            v.commercial_ok = bool(token_set & lp.USE_COMMERCIAL)
            v.adaptation_ok = bool(token_set & lp.USE_ADAPT)
            v.republication_ok = bool(token_set & lp.USE_EDITORIAL)
            if not v.commercial_ok:
                v.reasons.append(f"结构化台账允许用途 {tokens} 不含 commercial")
            if not v.adaptation_ok:
                v.reasons.append(f"结构化台账允许用途 {tokens} 不含改编权限")
        else:
            # 用途不明 → 三项全按不允许处理（默认拒绝），不再回落到正则
            v.commercial_ok = v.adaptation_ok = v.republication_ok = False
            v.reasons.append("结构化台账 allowed_uses 缺失或不是合法 JSON 数组")

        raw_territory = str(structured_fields.get("license_territory") or "").strip()
        territories = lp.parse_territories(raw_territory)
        if raw_territory and territories and not (
                set(territories) & lp.TERRITORY_WORLDWIDE) and not (
                set(territories) & lp.TERRITORY_ACTUAL):
            v.territory = ",".join(territories)
            v.reasons.append(f"许可地域 {territories} 不含实际发布地域")
        else:
            v.territory = ""

        valid_until = str(structured_fields.get("license_valid_until") or "").strip()
        structured_expiry = None
        if valid_until and valid_until.lower() not in lp.PERPETUAL:
            structured_expiry = lp.parse_iso_date(valid_until)
            if structured_expiry is not None:
                # D-059：结构化到期日已过 → 过期；未过时不再把上面证明里已过的到期日抹掉（只收紧）。
                if not v.expired or structured_expiry < today:
                    v.expires_at = structured_expiry.isoformat()
                v.expired = v.expired or structured_expiry < today
        # D-059：perpetual 分支里过期标记只来自证明里的到期类日期，不再来自生成时间等其他日期。
        # 结构化（perpetual 或一个日期）与证明里的到期类日期不一致 → 矛盾，失败关闭。
        conflict = ""
        if evidence_expiries and valid_until:
            if valid_until.lower() in lp.PERPETUAL:
                conflict = (f"结构化台账到期为 {valid_until}，许可证明却写有到期日 "
                            f"{'、'.join(evidence_expiries)}，二者矛盾")
            elif structured_expiry is not None and any(
                    d != structured_expiry.isoformat() for d in evidence_expiries):
                conflict = (f"结构化台账到期日 {structured_expiry.isoformat()} 与许可证明中的到期日 "
                            f"{'、'.join(evidence_expiries)} 不一致，二者矛盾")

        attr = structured_fields.get("attribution_required")
        if attr is not None and int(attr or 0) == 1:
            if "署名" not in " ".join(v.reasons):
                v.reasons.append("许可证要求署名，发布时必须保留作者与出处")

        verdict = lp.structured_publish_candidate(asset, today=today)
        # IMG_BASE_NOT_CANDIDATE 与下面的 LICENSE_NOT_VERIFIED 重复，不重复报
        pairs = [(code, reason.split(": ", 1)[-1])
                 for code, reason in zip(verdict.codes, verdict.reasons)
                 if code != "IMG_BASE_NOT_CANDIDATE"]
        v.structured_codes = [c for c, _ in pairs]
        v.structured_reasons = [r for _, r in pairs]
        v.structured_warnings = list(verdict.warnings)
        v.structured_detail = verdict.to_dict()
        if conflict:
            # 复用 license_policy 既有的「期限不明」码，不新增码
            v.structured_codes.append("IMG_LICENSE_TERM_UNKNOWN")
            v.structured_reasons.append(conflict)

    return v


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None,
          today: Optional[date] = None) -> CheckResult:
    cfg = config or ctx.config or ReviewConfig()
    assets = list(ctx.assets or [])

    if not ctx.media_required and not assets:
        return CheckResult(
            checker=CHECKER, status=CHECK_NOT_APPLICABLE,
            data={"reason": f"{ctx.content_type} 不要求素材，且无登记素材"})
    if not assets:
        return CheckResult(
            checker=CHECKER, status=CHECK_FAIL,
            findings=[_finding(
                "LICENSE_NO_ASSET",
                f"{ctx.content_type} 需要版权可核验的素材，但没有任何登记记录",
                severity=SEVERITY_BLOCKING, location="assets", evidence="",
                suggestion="登记素材并提供许可证明",
                basis="§9：非 VERIFIED 授权不得自动放行")],
            data={"asset_count": 0})

    findings: List[Finding] = []
    pending: List[Finding] = []
    minors: List[Finding] = []
    verdicts: List[LicenseVerdict] = []
    bindings: List[lb.BindingVerdict] = []

    for a in assets:
        v = audit_asset(a, cfg, today=today)
        verdicts.append(v)
        loc = f"asset:{v.asset_id[:8]}"
        evidence = str(getattr(a, "source_url", "") or "")[:100]

        # ---- §六 授权与文件的哈希绑定 ----
        # 这一层只回答"授权记录与当前文件是不是同一份"，
        # **不重复承担**"有没有授权"（那是下面 LICENSE_RIGHTS_UNKNOWN 的职责）。
        binding = lb.verify_binding(a)
        bindings.append(binding)
        if binding.state == lb.HASH_MISMATCH:
            findings.append(_finding(
                "LICENSE_HASH_MISMATCH",
                f"素材 {v.asset_id[:8]} 的文件已在授权后被替换/修改："
                f"授权记录指向 {binding.record_sha256[:16]}…，"
                f"当前文件为 {binding.file_sha256[:16]}…",
                severity=SEVERITY_BLOCKING, location=loc,
                evidence=f"{binding.record_sha256[:16]}→{binding.file_sha256[:16]}",
                suggestion="重新取得该文件的授权；或换回授权记录对应的那一份",
                basis="§六：素材哈希必须与授权记录绑定"))
        elif binding.state == lb.UNBOUND_RECORD:
            minors.append(_finding(
                "LICENSE_AUTH_UNBOUND",
                f"素材 {v.asset_id[:8]} 的授权记录未记录文件哈希，"
                "无法确认当前文件就是被授权的那一份",
                severity=SEVERITY_MINOR, location=loc,
                evidence=binding.record_sha256 or "无",
                suggestion="补录授权时的文件哈希",
                basis="§六：授权记录必须可追溯到具体文件"))
        elif binding.state == lb.HASH_UNAVAILABLE:
            minors.append(_finding(
                "LICENSE_AUTH_HASH_UNAVAILABLE",
                f"素材 {v.asset_id[:8]} 的文件不可读，无法校验授权绑定",
                severity=SEVERITY_MINOR, location=loc,
                evidence=str(getattr(a, "local_path", ""))[:120],
                suggestion="确认文件存在后再核验授权",
                basis="§六：不能确认即为未确认"))
        elif binding.state == lb.NO_RECORD:
            minors.append(_finding(
                "LICENSE_AUTH_NO_LEDGER",
                f"素材 {v.asset_id[:8]} 没有授权记录（未建立授权台账），"
                "授权与文件的对应关系无从查证",
                severity=SEVERITY_MINOR, location=loc, evidence="payload.authorization 缺失",
                suggestion="为素材建立授权记录，记录 asset_id + sha256 + 授权凭据",
                basis="§六：授权文件必须可追溯；CDN 可访问不等于已获授权"))
        if binding.state == lb.BOUND_OK and not binding.record.traceable:
            minors.append(_finding(
                "LICENSE_AUTH_UNTRACEABLE",
                f"素材 {v.asset_id[:8]} 的授权记录缺少凭据引用或授权时间，不可追溯",
                severity=SEVERITY_MINOR, location=loc,
                evidence=(binding.record.evidence_ref or "(无 evidence_ref)")[:120],
                suggestion="补授权书编号/合同号/官方授权页链接与授权日期",
                basis="§六：授权文件必须可追溯"))

        # ---- V4.2-B2-1a：结构化授权台账的阻断码 ----
        # 有台账的素材，实质结论以 ``license_policy`` 为准；这里把每一个阻断码
        # 原样落成 BLOCKING finding，让「审核阶段」与「发布闸门」用的是同一套判据，
        # 不会出现"审核放行、闸门才拦"或反过来的双标。
        for code, reason in zip(v.structured_codes, v.structured_reasons):
            findings.append(_finding(
                code, f"素材 {v.asset_id[:8]} {reason}",
                severity=SEVERITY_BLOCKING, location=loc, evidence=evidence,
                suggestion="补齐授权台账后再放行；台账不完整一律按未授权处理",
                basis="§9 + V4.2-B2-1a：结构化授权是放行的唯一依据"))
        for code in v.structured_warnings:
            minors.append(_finding(
                code, f"素材 {v.asset_id[:8]} 结构化台账提示：{code}",
                severity=SEVERITY_MINOR, location=loc, evidence=evidence,
                suggestion="确认后补全该字段", basis="§9：台账完整性"))

        if v.rights_status not in RIGHTS_ALLOWED:
            findings.append(_finding(
                "LICENSE_RIGHTS_UNKNOWN",
                f"素材 {v.asset_id[:8]} 权益状态为 {v.rights_status or '(空)'}，"
                "公开可访问不等于有转载许可",
                severity=SEVERITY_BLOCKING, location=loc, evidence=evidence,
                suggestion="补齐授权类型（owned/licensed/public_domain/cc0）与许可证明",
                basis="§9：非 VERIFIED 授权一律不得自动放行"))
        elif not str(getattr(a, "license_evidence", "") or "").strip():
            findings.append(_finding(
                "LICENSE_EVIDENCE_MISSING",
                f"素材 {v.asset_id[:8]} 标注为 {v.rights_status} 但没有许可证明",
                severity=SEVERITY_BLOCKING, location=loc, evidence=evidence,
                suggestion="补许可编号/合同/官方授权页链接",
                basis="§9：必须核验许可证明"))
        elif v.expired:
            findings.append(_finding(
                "LICENSE_EXPIRED",
                f"素材 {v.asset_id[:8]} 的许可已于 {v.expires_at} 到期",
                severity=SEVERITY_BLOCKING, location=loc, evidence=v.expires_at,
                suggestion="续期或更换素材",
                basis="§9：期限校验"))
        elif not v.commercial_ok:
            findings.append(_finding(
                "LICENSE_NO_COMMERCIAL",
                f"素材 {v.asset_id[:8]} 的许可禁止商用",
                severity=SEVERITY_BLOCKING, location=loc, evidence=evidence,
                suggestion="更换可商用素材",
                basis="§9：商用许可"))
        elif not v.republication_ok:
            findings.append(_finding(
                "LICENSE_NO_REPUBLICATION",
                f"素材 {v.asset_id[:8]} 的许可禁止转载",
                severity=SEVERITY_BLOCKING, location=loc, evidence=evidence,
                suggestion="更换素材或取得转载授权",
                basis="§9：转载权"))
        elif v.verification_status not in ACCEPTABLE_STATUSES:
            pending.append(_finding(
                "LICENSE_NOT_VERIFIED",
                f"素材 {v.asset_id[:8]} 的校验状态为 "
                f"{v.verification_status or '(空)'}，未达 VERIFIED/DEFERRED",
                severity=SEVERITY_MAJOR, location=loc, evidence=v.verification_status,
                suggestion="完成文件校验后再放行",
                basis="§9：素材必须通过校验"))
        elif v.verification_status == "DEFERRED":
            minors.append(_finding(
                "LICENSE_DEFERRED",
                f"素材 {v.asset_id[:8]} 仅达到 DEFERRED（部分校验未完成）",
                severity=SEVERITY_MINOR, location=loc, evidence="DEFERRED",
                suggestion="补做未完成的校验项",
                basis="§9：DEFERRED 不等于 VERIFIED"))

        if not v.adaptation_ok:
            minors.append(_finding(
                "LICENSE_NO_DERIVATIVE",
                f"素材 {v.asset_id[:8]} 的许可禁止改编，裁剪/加字/配乐都可能构成改编",
                severity=SEVERITY_MINOR, location=loc, evidence="",
                suggestion="不做二次编辑，或取得改编授权",
                basis="§9：改编权"))
        if v.territory:
            minors.append(_finding(
                "LICENSE_TERRITORY",
                f"素材 {v.asset_id[:8]} 存在地域限制：{v.territory}",
                severity=SEVERITY_MINOR, location=loc, evidence=v.territory,
                suggestion="确认发布地域在许可范围内",
                basis="§9：地域限制"))
        if any("署名" in r for r in v.reasons):
            minors.append(_finding(
                "LICENSE_ATTRIBUTION_REQUIRED",
                f"素材 {v.asset_id[:8]} 要求署名，发布时必须保留作者与出处",
                severity=SEVERITY_MINOR, location=loc, evidence="",
                suggestion="在正文或图注中标注作者与来源",
                basis="§9：许可条件"))

    releasing = [v for v in verdicts if v.releases]
    data = {
        "content_type": ctx.content_type,
        "media_required": ctx.media_required,
        "asset_count": len(assets),
        "releasing_assets": [v.asset_id for v in releasing],
        "verdicts": [v.to_dict() for v in verdicts],
        "authorization_bindings": [b.to_dict() for b in bindings],
        "structured_assets": [v.asset_id for v in verdicts if v.structured],
        "binding_states": {
            s: sum(1 for b in bindings if b.state == s)
            for s in (lb.BOUND_OK, lb.HASH_MISMATCH, lb.NO_RECORD,
                      lb.UNBOUND_RECORD, lb.HASH_UNAVAILABLE)},
        "rule": ("非 VERIFIED 授权不得自动放行；unknown 视为不可用；"
                 "授权绑定到文件哈希，绑定不一致即阻断"),
    }

    # 体裁不要求素材时（如微头条）：未授权素材不构成"内容不合格"，
    # 但必须明确标注「不得随文发布」，而不是悄悄放过去。
    if not ctx.media_required and findings:
        downgraded: List[Finding] = []
        for f in findings:
            downgraded.append(Finding(
                code=f.code,
                message="[该素材不得随文发布] " + f.message,
                severity=SEVERITY_MINOR, location=f.location, evidence=f.evidence,
                suggestion=f.suggestion, basis=f.basis, auto_fixable=f.auto_fixable,
                checker=CHECKER))
        minors = downgraded + minors
        findings = []
        data["downgraded_because_not_required"] = True

    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + pending + minors, data=data)
    if pending:
        return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                           findings=pending + minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


__all__ = ["check", "audit_asset", "LicenseVerdict", "CHECKER",
           "RIGHTS_ALLOWED", "ACCEPTABLE_STATUSES"]
