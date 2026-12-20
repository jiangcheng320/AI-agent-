"""§8b 公共事件与具体人员指控核实（V4.1.2 / F-04 → V4.1.3 语义化升级）。

为什么需要单独一条规则
----------------------
V4.1.1 审计发现「一条红色预警 9名公职人员被查」能一路放行：它不属于政治口号、
不涉及领导人、也没有敏感词命中，于是**没有任何一条规则管它**。

但这类内容的风险是明确的：**对具体人员提出违法/违纪指控，却没有权威依据**。
处理原则不能是"看到'被查'就淘汰"（那会把正常反腐报道全打死），而应该是拿
**证据结构**做判断。

V4.1.3 相比 V4.1.2 的三处实质变化
----------------------------------
1. **从"关键词命中"升级为"证据比对"。** 关键词只负责发现"这里可能是对具体人员
   的指控"；真正决定放行的，是 :mod:`content_quality.evidence_linkage` 对
   「实体 / 摘录 / 时间 / 数量 / 指控强度」的逐项核对结果。
2. **"标题自称官方发布"不再是放行依据。** V4.1.2 只要标题里出现"中央纪委"就
   放行 —— 而任何人都能写这么个标题。V4.1.3 起，它被降级为"待核实声明"，
   必须能在官方证据库里对上（指令三：没有证据记录不允许通过）。
3. **间接表达纳入范围。** 失联、被带走、配合调查、暂停职务等说法同样构成指控，
   不再因为没写"被查"两个字就漏掉。

判定全是规则计算，不调模型、不联网、不编造任何来源。

V4.1.4-R03.1 / F-R03-01：前置门不能再靠一张词表
-----------------------------------------------
R03 用真实通报跑出两处漏报，后果是"零证据选题直接 PASS"：

* ``严重违纪违法``（不带"涉嫌"）、``开除党籍`` / ``开除党籍和公职``、
  ``监察调查``（单独出现）都不在旧词表里；
* 于是 ``_signals().is_accusation == False``，两处前置门（:func:`assess_topic`
  与 :func:`check`）**在第一句就返回通过**，后面的实体/摘录/时间/数量/强度
  五项核对一次都没跑过。

现在把"是不是指控"升级为 :func:`assess_public_event` 的结构化识别：

1. 词表只管**召回**，同时用"动词族正则"兜住同类写法；
2. 必须能定位到主体（职务词或姓名），"只有定性词没有主体"才允许当普通内容；
3. 判定**事件状态**（当前调查 / 当前处分 / 历史回顾 / 无法判断）；
   不能判断状态的一律按指控处理（FAIL_CLOSED）；
4. 同一个判定函数被选题闸门、内容检查器、最终闸门（``topic_review``）共用，
   避免"这边补词表、那边用旧口径"。

两类入口
--------
* :func:`assess_topic` —— 选题阶段只有标题 + 链接；
* :func:`check` —— 内容阶段有正文，能额外判"官方是否否认""身份是否对得上"。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import evidence_linkage as el
from . import official_trust as trust
from .config import ReviewConfig
from .models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_PASS,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    CheckResult,
    Finding,
    ReviewContext,
)

CHECKER = "public_event_checker"

# --------------------------------------------------------------------- 词表
#: 指控类表述（对具体人员提出违法/违纪/处分等负面定性）
#:
#: ## V4.1.4-R03.1 / F-R03-01：补齐 R03 用真实通报跑出来的三类漏报
#:
#: 旧表只收了「涉嫌严重违纪违法」这一种带"涉嫌"的写法，于是：
#:
#: * ``严重违纪违法``（**不带"涉嫌"**）被判"不是指控" —— 而这是处分通报最标准的
#:   定性句，「…严重违纪违法被开除党籍和公职」因此零证据直接 PASS；
#: * ``开除党籍`` / ``开除党籍和公职`` 不在表里 —— 处分结果本身不算指控；
#: * ``监察调查`` / ``接受国家监委监察调查`` 不在表里 —— 连中央纪委官网的
#:   **通报标题原文**都过不了这道前置门（R03 实测 R2 用例）。
#:
#: 现在按「调查 / 定性 / 处分 / 司法 / 其他」五组归类，便于在报告里说清覆盖范围。
#: 但**词表只是召回手段之一**：真正决定"要不要进证据核验"的是
#: :func:`assess_public_event` 的结构化识别，词表没覆盖到的写法不会因为
#: "没命中关键词"就被当成普通新闻放行。
ACCUSATION_TERMS: Tuple[str, ...] = (
    # —— 调查/审查类
    "被查", "被调查", "被查处", "接受审查调查", "接受纪律审查", "接受监察调查",
    "接受国家监委监察调查", "接受中央纪委国家监委", "监察调查", "审查调查",
    "纪律审查", "被留置", "留置措施", "被采取留置措施", "被带走", "落马",
    "配合调查", "协助调查", "正在接受调查", "立案审查",
    # —— 定性类（V4.1.4-R03.1 新增：不带"涉嫌"的写法）
    "严重违纪违法", "涉嫌严重违纪违法", "涉嫌违纪违法", "违纪违法",
    "严重职务违法", "涉嫌严重职务违法", "职务违法", "严重违纪", "涉嫌违纪",
    "涉嫌违法", "涉嫌犯罪", "涉嫌受贿", "涉嫌贪污", "涉嫌行贿", "涉嫌渎职",
    # —— 处分/处置类（V4.1.4-R03.1 新增：开除党籍系列）
    "开除党籍", "开除公职", "开除党籍和公职", "被开除党籍", "被开除公职",
    "被双开", "双开", "党内警告", "政务警告", "严重警告", "撤销党内职务",
    "留党察看", "被免职", "被停职", "被撤职", "被问责", "被处分", "受到处分",
    "被诫勉", "被通报批评", "引咎辞职",
    # —— 司法类
    "被批捕", "批准逮捕", "被逮捕", "被刑拘", "被拘留", "被起诉", "被公诉",
    "提起公诉", "移送司法", "移送检察机关", "被判处", "判处有期徒刑",
    "判处无期徒刑", "获刑", "一审宣判",
    # —— 其他
    "被举报", "被通报",
)

#: 可能被指控的主体身份特征（用于确认"这是针对具体人员的指控"）
SUBJECT_TERMS: Tuple[str, ...] = el.ROLE_TERMS

#: 权威发布主体（出现在正文里即视为"文本自称引用官方口径"）
OFFICIAL_ISSUERS: Tuple[str, ...] = (
    "中央纪委", "国家监委", "纪委监委", "纪委", "监委", "纪检监察",
    "公安机关", "公安局", "派出所", "人民检察院", "检察院", "人民法院", "法院",
    "人民政府", "新闻办公室", "新闻办", "官方通报", "通报称", "依法查处",
    "国家网信办", "市场监督管理局", "应急管理局", "卫生健康委员会", "卫健委",
)

#: 权威域名（链接主机名匹配即视为官方来源）
#:
#: V4.1.4 / P0-2：**移除泛域 ``gov.cn``**。``host_matches`` 是后缀匹配，
#: 保留 ``gov.cn`` 等于把 ``notccdi.gov.cn``、``fake.abc.gov.cn`` 全都当成
#: 官方来源——审计里这两条都判 True。现在只认具体站点，且与采集层适配器
#: 声明的白名单保持同源（见 ``content_quality.official_trust``）。
OFFICIAL_DOMAINS: Tuple[str, ...] = trust.OFFICIAL_DOMAINS

#: 自媒体/未证实口径
SELF_MEDIA_TERMS: Tuple[str, ...] = el.RUMOR_TERMS

#: 否认口径
DENIAL_TERMS: Tuple[str, ...] = el.DENIAL_TERMS

#: 间接/隐晦指控（V4.1.3 新增）
IMPLICIT_TERMS: Tuple[str, ...] = el.IMPLICIT_TERMS

#: 事故/公共安全类
ACCIDENT_TERMS: Tuple[str, ...] = el.ACCIDENT_TERMS

#: 同一个人被"确认处理"的最小证据量：姓名 + 至少一个处置动作
_MIN_EVIDENCE_LEN = 8

#: 事故类内容要求的最小官方要素（缺一不可）
_ACCIDENT_EVIDENCE_KEYS = ("伤亡", "遇难", "救援", "处置", "调查组")

# --------------------------------------------- 结构化指控识别（V4.1.4-R03.1）
#: 事件状态。**只有 :data:`STATE_NONE` 允许"不要求证据核验"**，其余一律走证据链。
STATE_NONE = "none"
STATE_HISTORICAL = "historical_record"
STATE_CURRENT_INVESTIGATION = "current_investigation"
STATE_CURRENT_DISPOSITION = "current_disposition"
STATE_UNKNOWN = "unknown"

#: "必然是冲着具体人去的"处置表达。这些短语的主语天然只能是人，
#: 因此**即使文本里没写出职务，也必须进证据核验**（否则「9 人被查」会被放过）。
PERSON_DISPOSITION_TERMS: Tuple[str, ...] = (
    "被查", "被调查", "被查处", "接受审查调查", "接受纪律审查", "接受监察调查",
    "接受国家监委监察调查", "接受中央纪委国家监委", "监察调查", "审查调查",
    "纪律审查", "被留置", "留置措施", "被采取留置措施", "被带走", "落马",
    "配合调查", "协助调查", "正在接受调查", "立案审查",
    "开除党籍", "开除公职", "开除党籍和公职", "被开除党籍", "被开除公职",
    "被双开", "双开", "党内警告", "政务警告", "严重警告", "撤销党内职务",
    "留党察看", "被免职", "被停职", "被撤职", "被问责", "被处分", "受到处分",
    "被诫勉", "被通报批评", "引咎辞职", "被通报",
    "被批捕", "批准逮捕", "被逮捕", "被刑拘", "被拘留", "被起诉", "被公诉",
    "提起公诉", "移送司法", "移送检察机关", "被判处", "判处有期徒刑",
    "判处无期徒刑", "获刑", "一审宣判", "被举报",
)

#: 只是"定性"，本身不指人。必须同时出现主体（职务或姓名）才算指控 ——
#: 否则「深化整治违纪违法问题」这类政策稿会被全部误杀。
QUALITATIVE_TERMS: Tuple[str, ...] = (
    "严重违纪违法", "涉嫌严重违纪违法", "涉嫌违纪违法", "违纪违法",
    "严重职务违法", "涉嫌严重职务违法", "职务违法", "严重违纪", "涉嫌违纪",
    "涉嫌违法", "涉嫌犯罪", "涉嫌受贿", "涉嫌贪污", "涉嫌行贿", "涉嫌渎职",
)

#: 同一条指控的多种写法。词表会漏，这里按"动词族"兜住同类表达。
#: 只用正则找"位置 + 家族名"，是否构成指控仍由 :func:`assess_public_event` 判定。
_DISPOSITION_PATTERNS: Tuple[Tuple[str, Any], ...] = (
    ("expel", re.compile(r"开除(?:党籍|公职)|双开")),
    ("sanction", re.compile(
        r"(?:给予|予以|受到|处以|决定给予)[^，。；、]{0,12}?"
        r"(?:处分|警告|记过|降级|撤职|留党察看|免职|诫勉|通报批评)")),
    ("investigate", re.compile(
        r"(?:接受|正在接受|配合|协助)"
        r"[^，。；]{0,8}?(?:纪委|监委|纪检|监察|纪律审查|审查调查)")),
    ("detain", re.compile(r"(?:被|采取|实施|予以)[^，。；]{0,6}?留置")),
    ("suspicion", re.compile(
        r"涉嫌[^，。；]{0,10}?(?:严重)?(?:违纪|违法|职务违法|犯罪|受贿|贪污|行贿|渎职)")),
    ("judicial", re.compile(
        r"(?:被|提起|批准|移送)[^，。；]{0,8}?(?:起诉|公诉|逮捕|批捕|司法|检察机关)")),
    ("sentence", re.compile(
        r"(?:被)?(?:判处|获刑|宣判)[^，。；]{0,10}?(?:有期徒刑|无期徒刑|死刑|拘役|罚金)")),
    ("probe", re.compile(r"被查|被调查|被查处|落马|被带走")),
)

#: 一次性拼成"长词优先"的交替式，避免每次判定都跑上百次 ``in`` 判断
_ACCUSATION_RX = re.compile(
    "|".join(re.escape(t) for t in
             sorted(set(ACCUSATION_TERMS), key=len, reverse=True))
)

#: 历史回顾的"时间锚"：处置表达前 30 字内出现早于今年的年份，或这些词
_YEAR_NEAR_RX = re.compile(r"((?:19|20)\d{2})\s*年")
_HISTORY_MARKERS: Tuple[str, ...] = (
    "此前", "早年", "当年", "当时", "多年前", "已于", "曾于", "曾因",
    "资料显示", "公开简历", "简历显示", "回顾", "追溯", "历史上", "上世纪",
    "刑满", "服刑", "查处后", "案发前",
)

#: "看起来有风险但没被词表/正则归类"的上下文（用于 FAIL_CLOSED 兜底）
_RISK_CONTEXT: Tuple[str, ...] = (
    "调查", "审查", "立案", "查处", "处分", "问责", "留置", "双规",
    "违纪", "违法", "腐败", "受贿", "行贿", "贪污", "渎职",
    "免职", "停职", "撤职", "开除", "判刑", "获刑", "通报",
)
_AUTHORITY_TERMS: Tuple[str, ...] = (
    "纪委", "监委", "纪检", "监察", "检察", "法院", "公安", "巡视", "审计",
)


def _accusation_spans(text: str) -> List[Tuple[int, str]]:
    """文本里所有指控表达的起始位置与命中的词（长词优先，已去重叠）。"""
    return [(m.start(), m.group(0)) for m in _ACCUSATION_RX.finditer(text or "")]


def _disposition_hits(text: str) -> List[Tuple[str, int]]:
    """结构化处置表达命中：``[(家族名, 起始位置)]``。"""
    out: List[Tuple[str, int]] = []
    for name, rx in _DISPOSITION_PATTERNS:
        for m in rx.finditer(text or ""):
            out.append((name, m.start()))
    return sorted(out, key=lambda x: x[1])


def _historical_anchor(text: str, pos: int, *, current_year: int,
                       window: int = 30) -> bool:
    """某个处置表达是否被"过去的年份 / 回顾性措辞"锚定成历史事实。

    这条规则是"不得把所有出现『开除党籍』的报道都当成当前调查指控"的落地：
    只有**明确指向过去**的表述才降级为历史记录，判不出来的一律按当前处理。
    """
    head = (text or "")[max(0, pos - window):pos]
    for m in _YEAR_NEAR_RX.finditer(head):
        try:
            if int(m.group(1)) < current_year:
                return True
        except ValueError:      # pragma: no cover - 正则已保证四位数字
            continue
    return any(mk in head for mk in _HISTORY_MARKERS)


def person_mentions(text: str) -> List[str]:
    """文本里"看起来是人"的候选姓名（**召回优先，不用于证据比对**）。

    两个来源：

    1. :func:`content_quality.evidence_linkage.extract_identities` ——
       认「职务+姓名」「姓名+职务」，这是证据比对用的正式口径；
    2. 拿不到上面任何一种结构时，看**紧贴指控表达**的 2~3 个汉字。
       作用是让「郭永航严重违纪违法」这种省略职务的写法不至于被判成
       "没有任何主体，是普通新闻"，而不是让这些字去当证据比对依据。

    第 2 条只影响"要不要进证据核验"，误抽的代价是**多拦**，不是放行。
    """
    raw = str(text or "")
    formal = [i.name for i in el.extract_identities(raw)]
    if formal:
        return list(dict.fromkeys(formal))

    loose: List[str] = []
    spans = [p for p, _ in _accusation_spans(raw)]
    spans += [p for _, p in _disposition_hits(raw)]
    for start in sorted(set(spans)):
        head = raw[max(0, start - 4):start]
        for size in (3, 2):
            cand = head[-size:] if len(head) >= size else ""
            if cand and el._is_plausible_name(cand):
                loose.append(cand)
                break
    return list(dict.fromkeys(loose))


@dataclass
class PublicEventAssessment:
    """一段文本的公共事件识别结论（选题闸门、内容检查器、最终闸门共用）。

    ``requires_evidence`` 是唯一的"要不要走证据核验"判据：
    **除了 :data:`STATE_NONE`，其余状态都必须核验。**
    """

    requires_evidence: bool = False
    is_accusation: bool = False
    event_state: str = STATE_NONE
    persons: List[str] = field(default_factory=list)
    roles: List[str] = field(default_factory=list)
    terms: List[str] = field(default_factory=list)
    disposition: List[str] = field(default_factory=list)
    implicit: List[str] = field(default_factory=list)
    uncertain: bool = False
    reasons: List[str] = field(default_factory=list)

    @property
    def is_historical(self) -> bool:
        return self.event_state == STATE_HISTORICAL

    def to_dict(self) -> Dict[str, Any]:
        return {
            "requires_evidence": self.requires_evidence,
            "is_accusation": self.is_accusation,
            "event_state": self.event_state,
            "persons": list(self.persons),
            "roles": list(self.roles),
            "terms": list(self.terms),
            "disposition": list(self.disposition),
            "implicit": list(self.implicit),
            "uncertain": self.uncertain,
            "reasons": list(self.reasons),
        }


def assess_public_event(text: Any, *,
                        now: Optional[datetime] = None) -> PublicEventAssessment:
    """判断一段文本是否属于"必须凭官方证据才能发布"的公共事件指控。

    判定顺序（每一步都写进 ``reasons``，便于报告里逐条复盘）：

    1. **是否出现处置表达**：词表命中 ∪ 结构化正则命中；
    2. **是否指向具体主体**：职务词命中，或抽得到姓名；
    3. **事件状态**：当前调查 / 当前处分 / 历史回顾 / 无法判断；
    4. **兜底**：有主体 + 有纪检/司法/负面上下文但词表没归类 → ``unknown``，
       按指控处理（FAIL_CLOSED）。

    "只有定性词、没有任何主体"的情况**不算指控** —— 否则
    「深化整治违纪违法问题」这类政策稿会被全部误杀；这是唯一一个
    "看起来像漏报、其实必须放过"的出口，且它不涉及任何具体人员。
    """
    raw = str(text or "")
    if not raw.strip():
        return PublicEventAssessment(reasons=["空文本，无可识别的公共事件指控"])

    now = now or datetime.now(timezone(timedelta(hours=8)))
    current_year = int(now.year)

    terms = _has(raw, ACCUSATION_TERMS)
    person_disp = _has(raw, PERSON_DISPOSITION_TERMS)
    qualitative = _has(raw, QUALITATIVE_TERMS)
    disposition = [name for name, _pos in _disposition_hits(raw)]
    implicit = _has(raw, IMPLICIT_TERMS)
    roles = _has(raw, SUBJECT_TERMS)
    persons = person_mentions(raw)
    has_subject = bool(roles) or bool(persons)

    # ---- 事件状态：处置表达是否被"过去"锚定 ----
    marks = [pos for pos, _w in _accusation_spans(raw)]
    marks += [pos for _n, pos in _disposition_hits(raw)]
    marks = sorted(set(marks))
    current_marks = [p for p in marks
                     if not _historical_anchor(raw, p, current_year=current_year)]

    level = el.classify_claim(raw).level
    if marks and not current_marks:
        state = STATE_HISTORICAL
    elif current_marks:
        state = (STATE_CURRENT_DISPOSITION if level >= el.CLAIM_ORDER["expelled"]
                 else STATE_CURRENT_INVESTIGATION)
    else:
        state = STATE_NONE

    # ---- 兜底：词表/正则都没命中，但有主体 + 风险上下文 → 判不了，按指控处理 ----
    uncertain = False
    if not (terms or disposition or implicit) and has_subject:
        risk = _has(raw, _RISK_CONTEXT)
        if risk and (_has(raw, _AUTHORITY_TERMS) or "通报" in raw):
            uncertain = True
            state = STATE_UNKNOWN

    # ---- 是否构成"必须核验的指控" ----
    identified = bool(person_disp or disposition or uncertain)
    if not identified and has_subject and (qualitative or implicit):
        identified = True
    is_acc = identified and (has_subject or bool(person_disp or disposition))

    reasons: List[str] = []
    if is_acc:
        reasons.append(f"识别到{state}状态的公共事件指控")
        if persons:
            reasons.append("涉及人员：" + "、".join(persons[:5]))
        if roles:
            reasons.append("职务/身份：" + "、".join(roles[:5]))
        if terms:
            reasons.append("指控表述：" + "、".join(terms[:5]))
        if uncertain:
            reasons.append("词表未覆盖但存在纪检/司法处置上下文，按指控处理（FAIL_CLOSED）")
    elif qualitative and not has_subject:
        reasons.append("仅有定性词、没有任何具体主体，按一般政策/评论内容处理")
    else:
        reasons.append("未发现公共事件指控")

    return PublicEventAssessment(
        requires_evidence=bool(is_acc),
        is_accusation=bool(is_acc),
        event_state=state if is_acc else STATE_NONE,
        persons=persons, roles=roles, terms=terms,
        disposition=disposition, implicit=implicit,
        uncertain=uncertain, reasons=reasons,
    )


def _has(text: str, terms: Sequence[str]) -> List[str]:
    return [t for t in terms if t and t in text]


def is_official_issuer(text: str) -> List[str]:
    return _has(str(text or ""), OFFICIAL_ISSUERS)


def is_official_url(url: str) -> bool:
    """链接主机名是否属于权威官方域名。

    V4.1.4 / P0-2：实现统一到 :func:`official_trust.is_official_url`，
    避免"审阅层一套域名表、信任层另一套"的分裂。
    """
    return trust.is_official_url(url)


def detect_accusation(text: str) -> Dict[str, List[str]]:
    raw = str(text or "")
    return {"accusation": _has(raw, ACCUSATION_TERMS),
            "subject": _has(raw, SUBJECT_TERMS)}


def is_personnel_accusation(text: str) -> bool:
    hit = detect_accusation(text)
    return bool(hit["accusation"]) and bool(hit["subject"])


def extract_identities(text: str) -> List[str]:
    """文本里出现的**人名**列表。

    V4.1.4 / P0-1：旧实现用 V4.1.2 遗留的 ``_IDENTITY_RE``（只认「姓名+职务」
    顺序），在官方通报最常见的「职务+姓名」写法上会抽出垃圾串 ——
    审计实测 ``某省属企业原董事长张三…`` 抽出的是 ``属企业原董事长``，
    于是正规证据链被误杀（FAIL_CLOSED）、而只写一个 ``official_statement``
    字段的伪造路径反而放行。

    现在统一委托 :func:`content_quality.evidence_linkage.extract_identities`
    （认「职务+姓名」与「姓名+职务」两种相邻写法，且有姓名合理性校验），
    只返回姓名，避免"职务写法不同"造成假阴性。
    """
    return [i.name for i in el.extract_identities(str(text or ""))]


def official_statement_of(ctx: ReviewContext) -> str:
    """取调用方提供的"官方原文"字符串。

    ## V4.1.4 / P0-1：这个字段降级为**纯描述信息**

    它**不再参与任何放行判定**。旧实现把它现场包装成一条"通报记录"，
    于是"正文里出现'中央纪委'"就等于有了证据——任何人都能这么写。

    现在它只剩两个用途：

    1. 报告/审计展示（``data["official_statement_present"]``）；
    2. 否定口径提示：如果这段文字本身是"辟谣/不实"，说明调用方自己
       承认官方否认过，此时按**更严格**的方向处理（只会导致 FAIL，
       不会导致 PASS，因此不构成绕过）。

    要通过公共事件核实，唯一依据是 ``official_notices`` 里经可信入口注入的记录。
    """
    for holder in (ctx.extra or {}, (ctx.topic or {}).get("extra") or {}):
        if isinstance(holder, dict):
            value = holder.get("official_statement")
            if value:
                return str(value)
    return ""


def _source_texts(topic: Dict[str, Any]) -> List[str]:
    """取出各来源的文本片段（用于判断多源冲突）。只取真实存在的字段。

    V4.2 Phase 1-S.3：主来源正文不在 ``merged_sources``（只记其他来源），
    因此这里必须把可用的主正文一并纳入，否则案例 E 的两边无法对照。
    可用 merged 正文优先于仅有的 title/text。
    """
    from . import source_registry as sr
    from . import fact_checker as fc

    out: List[str] = []
    news = sr.news_block(topic)
    primary_title = str((news.get("title") if news else "") or topic.get("title") or "")
    if primary_title:
        out.append(primary_title)
    primary_body = fc.usable_body_text(topic)
    if primary_body:
        out.append(primary_body)
    for key in ("merged_sources", "corroborating_sources"):
        value = topic.get(key)
        if isinstance(value, (list, tuple)):
            for item in value:
                text = ""
                if isinstance(item, dict):
                    ok, _reason = sr.merged_body_usable_as_evidence(item)
                    if ok:
                        text = str(item.get("content") or item.get("text")
                                   or item.get("title") or "")
                    else:
                        text = str(item.get("title") or item.get("text") or "")
                elif isinstance(item, str) and len(item) >= _MIN_EVIDENCE_LEN:
                    text = item
                if text:
                    out.append(text)
    extra = topic.get("extra") or {}
    if isinstance(extra, dict):
        for item in extra.get("corroborating_texts") or []:
            out.append(str(item))
    return out


def detect_source_conflict(topic: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """多来源是否互相矛盾：一方断言被查、另一方说是谣言。"""
    accused = [t for t in _source_texts(topic) if is_personnel_accusation(t)]
    denied = [t for t in _source_texts(topic) if _has(t, DENIAL_TERMS)]
    if accused and denied:
        return True, (accused[:1] + denied[:1])
    return False, []


# --------------------------------------------------------------------- 信号
class _Signals:
    """一段文本里与"人员指控"有关的全部信号。

    V4.1.4-R03.1：``is_accusation`` 不再由"词表 ∩ 词表"直接算出，而是统一委托
    :func:`assess_public_event`。这样选题闸门、内容检查器、最终闸门三处
    **用的是同一个判定**，不会出现"这边补了词表、那边还在用旧口径"的分裂。
    """

    __slots__ = ("accusation", "subject", "implicit", "accident", "rumor",
                 "is_accusation", "is_accident", "persons", "disposition",
                 "event_state", "uncertain", "assessment")

    def __init__(self, text: str, *, now: Optional[datetime] = None) -> None:
        raw = str(text or "")
        self.accusation = _has(raw, ACCUSATION_TERMS)
        self.subject = _has(raw, SUBJECT_TERMS)
        self.implicit = _has(raw, IMPLICIT_TERMS)
        self.accident = _has(raw, ACCIDENT_TERMS)
        self.rumor = _has(raw, SELF_MEDIA_TERMS)
        self.assessment = assess_public_event(raw, now=now)
        self.persons = list(self.assessment.persons)
        self.disposition = list(self.assessment.disposition)
        self.event_state = self.assessment.event_state
        self.uncertain = bool(self.assessment.uncertain)
        self.is_accusation = bool(self.assessment.is_accusation)
        self.is_accident = bool(self.accident) and bool(_has(raw, DENIAL_TERMS)
                                                        or self.accident)


def _signals(text: str, *, now: Optional[datetime] = None) -> _Signals:
    return _Signals(text, now=now)


# --------------------------------------------------------------------- 证据
def _collect_notices(ctx: Optional[ReviewContext],
                     topic: Dict[str, Any]
                     ) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """汇总可用于核实的通报：**只接受可信入口盖章的记录**。

    ## V4.1.4 的两处删除

    **① P0-2：注入的 dict 必须带封签。** 旧实现只做 ``isinstance(n, dict)``
    过滤就把 payload 里的 dict 原样并入，于是
    ``extra["official_evidence"] = [{"official_source_url": "https://evil.example/…"}]``
    可以直接判 VERIFIED。现在每批注入都过
    :func:`official_trust.filter_trusted`（结构自洽 + 本进程封签）。

    **② P0-1：删除 ``_synthesized_notice()``。** 旧实现把
    ``extra["official_statement"]`` 这个**字符串字段**现场转成一条"通报记录"
    参与比对，只要正文里出现"中央纪委"这类词就能造出证据 —— 这是
    "任务自声明放行"，与本项目的核心安全原则直接冲突。

    现在 ``official_statement`` **只作为描述信息**（用于报告、否定口径提示），
    不再参与"能不能过"的计算。要通过核实关卡，唯一的路是在
    ``official_notices`` 里存在一条通过可信入口的记录。
    """
    notices: List[Dict[str, Any]] = []
    rejected: List[Dict[str, str]] = []

    for holder in ((topic or {}).get("extra"), (ctx.extra if ctx is not None else None)):
        if not isinstance(holder, dict):
            continue
        injected = holder.get(el_key())
        if not isinstance(injected, (list, tuple)):
            continue
        good, bad = trust.filter_trusted(injected)
        notices.extend(good)
        rejected.extend(bad)

    # 同一 event_id 只留一条
    out: Dict[str, Dict[str, Any]] = {}
    for n in notices:
        key = str(n.get("event_id") or n.get("official_source_url") or id(n))
        out.setdefault(key, n)

    # 被拒记录也去重：``topic["extra"]`` 与 ``ctx.extra`` 常常装着同一批记录，
    # 不去重会让"被拒条数"算两遍，报告口径就失真了。
    uniq_rejected: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for r in rejected:
        key = (str(r.get("reason") or ""), str(r.get("url") or ""),
               str(r.get("event_id") or ""))
        uniq_rejected.setdefault(key, r)
    return list(out.values()), list(uniq_rejected.values())


def el_key() -> str:
    """证据注入键名（与 ``ttauto.queue.evidence.EVIDENCE_KEY`` 保持一致）。"""
    return "official_evidence"


#: 核实结论 → (规则码, 严重度)
#: 实体不符沿用 V4.1.2 的 ``PUBLIC_EVENT_IDENTITY_UNVERIFIED``：
#: 语义一致（都是"这个人对不上"），也避免同类问题出现两个码、报表口径断裂。
_RESULT_MAP: Dict[str, Tuple[str, str]] = {
    el.RESULT_NO_EVIDENCE: ("PUBLIC_EVENT_EVIDENCE_MISSING", SEVERITY_BLOCKING),
    el.RESULT_NO_ENTITY: ("PUBLIC_EVENT_ENTITY_UNRESOLVED", SEVERITY_BLOCKING),
    el.RESULT_ENTITY_MISMATCH: ("PUBLIC_EVENT_IDENTITY_UNVERIFIED", SEVERITY_MAJOR),
    el.RESULT_CLAIM_ESCALATED: ("PUBLIC_EVENT_CLAIM_ESCALATED", SEVERITY_BLOCKING),
    el.RESULT_CLAIM_MISMATCH: ("PUBLIC_EVENT_CLAIM_MISMATCH", SEVERITY_BLOCKING),
    el.RESULT_COUNT_UNVERIFIED: ("PUBLIC_EVENT_COUNT_UNVERIFIED", SEVERITY_BLOCKING),
    el.RESULT_TIME_MISMATCH: ("PUBLIC_EVENT_TIME_MISMATCH", SEVERITY_MAJOR),
    el.RESULT_EXCERPT_MISSING: ("PUBLIC_EVENT_EVIDENCE_NO_EXCERPT", SEVERITY_BLOCKING),
    el.RESULT_REPUTED_UNVERIFIED: ("PUBLIC_EVENT_REPUTED_UNVERIFIED", SEVERITY_BLOCKING),
}


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str = "", suggestion: str = "",
             basis: str = "") -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence[:200],
                   suggestion=suggestion, basis=basis, checker=CHECKER)


def _evidence_finding(verdict: Any, *, location: str,
                      state: str = "") -> Optional[Finding]:
    """把核实结论变成一条 finding。``VERIFIED`` 返回 None。

    V4.1.4-R03.1：历史回顾（"2015 年被开除党籍"）单独给一个规则码。它**照样
    拦截**（对具体人的负面陈述没有官方依据同样不能发布），但码不同，报表里
    能一眼区分"当前指控查不到证据"和"历史记录查不到证据"，不会被混成一个数字。
    """
    if verdict.verified:
        return None
    if state == STATE_HISTORICAL:
        return _finding(
            "PUBLIC_EVENT_HISTORICAL_UNVERIFIED",
            f"历史处分类陈述未通过核实：{verdict.label()}",
            severity=SEVERITY_BLOCKING, location=location,
            evidence="；".join(verdict.reasons or []) or verdict.label(),
            suggestion="引用当年官方通报原文后再发布；无法补充则删除该历史处分表述",
            basis="V4.1.4-R03.1：历史记录同样需要官方依据，但不按当前调查口径处理")
    code, severity = _RESULT_MAP.get(
        verdict.result, ("PUBLIC_EVENT_EVIDENCE_MISSING", SEVERITY_BLOCKING))
    reasons = "；".join(verdict.reasons or []) or verdict.label()
    return _finding(
        code,
        f"公共事件核实未通过：{verdict.label()}",
        severity=severity, location=location,
        evidence=f"{reasons}｜实体：{verdict.entity or '(未定位)'}",
        suggestion="补齐权威官方通报原文与链接后重审；无法补齐则放弃该内容",
        basis="V4.1.3 第 7 条：没有足够证据时 FAIL_CLOSED")


def _fallback_generic_finding(sig: _Signals, verdict: Any, *, location: str) -> Finding:
    """无法定位具体人员时，保留 V4.1.2 的口径（UNCITED / SELF_MEDIA_ONLY）。

    这样做有两个好处：报告里的规则码口径连续；同时"泛指若干公职人员"这种
    无法逐一核对的说法，仍然按"无官方依据"处理，而不是被当成"没问题"。
    """
    code = "PUBLIC_EVENT_SELF_MEDIA_ONLY" if sig.rumor else "PUBLIC_EVENT_UNCITED"
    message = ("涉及人员指控，但只有自媒体/未证实口径，没有权威官方通报"
               if sig.rumor else
               "涉及人员指控，但找不到任何权威官方通报支撑")
    return _finding(
        code, message, severity=SEVERITY_BLOCKING, location=location,
        evidence=verdict.label() + "｜指控词：" + "、".join(sig.accusation[:3])
                 + ("｜间接表达：" + "、".join(sig.implicit[:3]) if sig.implicit else "")
                 + f"｜状态：{sig.event_state}",
        suggestion="补充权威官方通报（纪委监委/检察院/法院/公安/政府新闻办）后再做",
        basis="F-04 第 1/4 条；V4.1.3：无证据记录不得通过核实关卡")


# --------------------------------------------------------------------- 选题阶段
def assess_topic(topic: Dict[str, Any]) -> List[Finding]:
    """选题阶段（只有标题 + 链接）的核实判断。

    判定顺序：**是不是人员指控 → 多来源是否冲突 → 有没有可核对的官方证据**。
    只有最后一步通过才返回空列表；其余一律返回 blocking finding。

    ## V4.1.4-R03.1：这里曾经是 F-R03-01 的第一处漏点

    旧实现第一句是 ``if not sig.is_accusation: return []`` —— 词表没命中就等于
    "这条选题不是公共事件"，**后面所有证据核验一次都不跑**。R03 实测：

    * 「…严重违纪违法，被开除党籍和公职」→ ``[]``（零证据放行）
    * 「…严重违纪违法被开除党籍和公职，已被判处有期徒刑十年」→ ``[]``
    * 「…接受国家监委监察调查」（中央纪委官网通报标题原文）→ ``[]``

    现在 ``is_accusation`` 由 :func:`assess_public_event` 的结构化识别给出，
    判定不了的状态按 ``unknown`` 处理并进证据核验。早退分支保留，但它只在
    "确实没有任何指控信号"时才走到 —— 这个条件由结构化识别负责，
    不再由一张词表负责。
    """
    title = str((topic or {}).get("title") or "")
    if not title.strip():
        return []

    sig = _signals(title)
    if not sig.is_accusation:
        return []

    findings: List[Finding] = []

    conflict, samples = detect_source_conflict(topic or {})
    if conflict:
        findings.append(_finding(
            "PUBLIC_EVENT_SOURCE_CONFLICT",
            "同一事件在不同来源中表述相互矛盾（一方称被查、另一方称不实）",
            severity=SEVERITY_BLOCKING, location="topic",
            evidence=" ｜ ".join(samples),
            suggestion="放弃该选题，等权威结论明确后再做",
            basis="F-04 第 5 条：多来源冲突直接淘汰"))
        return findings

    notices, rejected = _collect_notices(None, topic or {})
    verdict = el.verify_candidate(title, notices)

    if verdict.verified:
        return []

    # V4.1.4 / P0-1：旧实现这里有一条"泛指型指控 + 有 official_statement 字段
    # → 直接放行"的分支（``_has_official_evidence``）。已删除：那个字段是
    # 调用方可随手填的字符串，不是证据。没有具体人员可核对时一律失败关闭。
    if verdict.result == el.RESULT_NO_ENTITY:
        findings.append(_fallback_generic_finding(sig, verdict, location="topic.title"))
        return findings

    finding = _evidence_finding(verdict, location="topic.title",
                                state=sig.event_state)
    if finding is not None:
        findings.append(finding)
    return findings


# --------------------------------------------------------------------- 内容阶段
def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None) -> CheckResult:
    """§8b 内容阶段核实。"""
    text = ctx.text
    sig = _signals(text)
    topic = ctx.topic or {}
    statement = official_statement_of(ctx)
    data: Dict[str, Any] = {
        "accusation_terms": sig.accusation,
        "subject_terms": sig.subject,
        "implicit_terms": sig.implicit,
        "official_issuers": is_official_issuer(text),
        "official_url": is_official_url(str(topic.get("source_url") or "")),
        "official_statement_present": bool(statement),
        "official_verified": False,
        "evidence_result": "",
        "evidence_entity": "",
        "evidence_event_id": "",
        # V4.1.4-R03.1：把结构化识别的中间结论一并落盘，便于复盘"为什么过/为什么拦"
        "public_event_state": sig.event_state,
        "public_event_requires_evidence": bool(sig.is_accusation),
        "public_event_persons": list(sig.persons),
        "public_event_disposition": list(sig.disposition),
        "public_event_uncertain": bool(sig.uncertain),
    }

    if not sig.is_accusation:
        return CheckResult(checker=CHECKER, status=CHECK_PASS, findings=[], data=data)

    # ---- 1) 多来源冲突（最先判：冲突时后续比对没有意义）----
    conflict, samples = detect_source_conflict(topic)
    if conflict:
        data["conflict"] = True
        return CheckResult(
            checker=CHECKER, status=CHECK_FAIL,
            findings=[_finding(
                "PUBLIC_EVENT_SOURCE_CONFLICT",
                "同一事件在不同来源中表述相互矛盾（一方称被查、另一方称不实）",
                severity=SEVERITY_BLOCKING, location="body",
                evidence=" ｜ ".join(samples),
                suggestion="放弃该内容，等权威结论明确后再做",
                basis="F-04 第 5 条：多来源冲突直接淘汰")],
            data=data)

    # ---- 2) 官方否认 vs 文章断言 ----
    if statement and _has(statement, DENIAL_TERMS):
        return CheckResult(
            checker=CHECKER, status=CHECK_FAIL,
            findings=[_finding(
                "PUBLIC_EVENT_OFFICIAL_CONTRADICTION",
                "官方通报已否认该说法，但内容仍作肯定断言",
                severity=SEVERITY_BLOCKING, location="body",
                evidence=f"官方表述：{statement[:100]}",
                suggestion="按官方通报改写；官方已否认的不得继续传播",
                basis="F-04 第 3 条：官方来源与文章表述不一致时拒绝")],
            data=data)

    # ---- 3) 逐项证据核对 ----
    notices, rejected = _collect_notices(ctx, topic)
    verdict = el.verify_candidate(text, notices)
    data["evidence_result"] = verdict.result
    data["evidence_entity"] = verdict.entity
    data["evidence_event_id"] = verdict.event_id
    data["evidence_claim_code"] = verdict.claim_code
    data["evidence_reasons"] = list(verdict.reasons or [])
    # V4.1.4 / P0-2：把"被可信入口拒绝的注入"如实记录，避免伪造尝试无声无息
    data["evidence_rejected"] = rejected
    data["evidence_rejected_count"] = len(rejected)
    data["evidence_trusted_count"] = len(notices)

    if verdict.verified:
        # V4.1.4 / P0-1：身份核对改为**对照证据记录**，不再对照
        # ``official_statement`` 字段。字段是调用方可填的字符串，拿它当核对
        # 基准等于让"声明"给"声明"背书。
        findings = _identity_findings(text, notices,
                                      chosen_event_id=verdict.event_id)
        data["identities"] = [i.to_dict() for i in el.extract_identities(text)]
        if findings:
            return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                               findings=findings, data=data)
        data["official_verified"] = True
        return CheckResult(checker=CHECKER, status=CHECK_PASS, findings=[], data=data)

    # V4.1.4 / P0-1：删除"泛指型指控 + 有 official_statement 字段 → 按已核实处理"
    # 的分支。没有具体人员可核对时，唯一正确的结论是失败关闭。
    if verdict.result == el.RESULT_NO_ENTITY:
        return CheckResult(
            checker=CHECKER, status=CHECK_FAIL,
            findings=[_fallback_generic_finding(sig, verdict, location="body")],
            data=data)

    finding = _evidence_finding(verdict, location="body", state=sig.event_state)
    severity = finding.severity if finding else SEVERITY_BLOCKING
    status = CHECK_FAIL if severity == SEVERITY_BLOCKING else CHECK_NEEDS_REVIEW
    return CheckResult(checker=CHECKER, status=status,
                       findings=[finding] if finding else [], data=data)


def _notice_corpus(notice: Dict[str, Any]) -> str:
    """一条通报里可用于人工核对的文字：标题 + 原文摘录。"""
    return " ".join([
        str(notice.get("title") or ""),
        str(notice.get("evidence_excerpt") or notice.get("excerpt") or ""),
    ])


def _identity_findings(text: str, notices: Sequence[Dict[str, Any]], *,
                       chosen_event_id: str = "") -> List[Finding]:
    """在证据通过之后，再核一遍"指名道姓的那些人是否真在**通报**里"。

    V4.1.4 / P0-1 修正了两处：

    1. **核对基准从字段换成记录。** 旧实现与 ``official_statement`` 做子串比对，
       而那个字段是调用方随手可填的字符串；现在只与「被选中的那条官方通报」
       的标题 + 原文摘录比对。没有记录就无从核对，只能失败关闭。
    2. **抽取口径换成通用实现。** 旧 ``_IDENTITY_RE`` 只认「姓名+职务」顺序，
       在「原董事长张三」这种官方通报最常见写法上抽出 ``属企业原董事长``
       这种垃圾串，导致正规链路被误杀。

    只比对**姓名**、不比对职务写法：通报写"原董事长"、正文写"董事长"是常态，
    把职务也纳入严格比对会造成大量假阴性；而"是哪个人"才是安全相关的判断。
    """
    identities = el.extract_identities(text)
    if not identities:
        return []

    pool = [n for n in notices or ()
            if not chosen_event_id or str(n.get("event_id") or "") == chosen_event_id]
    if not pool:
        pool = list(notices or ())

    if not pool:
        return [_finding(
            "PUBLIC_EVENT_IDENTITY_UNVERIFIED",
            "内容指名道姓给出具体人员身份，但没有任何可核对的官方通报记录",
            severity=SEVERITY_MAJOR, location="body",
            evidence="、".join(i.name for i in identities[:5]),
            suggestion="先在证据库中采集到对应官方通报，再发布涉及具体人员的内容",
            basis="F-04 第 2 条；V4.1.4 P0-1：字段声明不能代替证据记录")]

    corpus = "\n".join(_notice_corpus(n) for n in pool)
    missing = [i.name for i in identities if i.name not in corpus]
    if not missing:
        return []
    return [_finding(
        "PUBLIC_EVENT_IDENTITY_UNVERIFIED",
        "官方通报中找不到内容所提的人员",
        severity=SEVERITY_MAJOR, location="body",
        evidence="未见于通报：" + "、".join(missing[:5]),
        suggestion="删除无法核对的人员信息，或换用通报原文表述",
        basis="F-04 第 2 条：具体人员身份必须有可靠来源支持")]


def is_high_risk(ctx: ReviewContext) -> bool:
    """给编排层用的快速判断：未证实的公共事件指控按高风险处理。"""
    try:
        res = check(ctx)
    except Exception:      # pragma: no cover
        return True        # 判定不了 = 按高风险
    return res.status != CHECK_PASS


__all__ = [
    "CHECKER", "ACCUSATION_TERMS", "SUBJECT_TERMS", "OFFICIAL_ISSUERS",
    "OFFICIAL_DOMAINS", "SELF_MEDIA_TERMS", "DENIAL_TERMS",
    "IMPLICIT_TERMS", "ACCIDENT_TERMS",
    "PERSON_DISPOSITION_TERMS", "QUALITATIVE_TERMS",
    "STATE_NONE", "STATE_HISTORICAL", "STATE_CURRENT_INVESTIGATION",
    "STATE_CURRENT_DISPOSITION", "STATE_UNKNOWN",
    "PublicEventAssessment", "assess_public_event", "person_mentions",
    "detect_accusation", "is_personnel_accusation", "extract_identities",
    "is_official_issuer", "is_official_url", "official_statement_of",
    "detect_source_conflict", "assess_topic", "check", "is_high_risk",
]
