"""官方证据与内容关联的**纯逻辑**（V4.1.3）。

本模块只做判断，**不读数据库、不联网、不写文件**，因此可以被选题闸门、
内容检查器、单元测试三处复用而不会互相污染。

设计要点（对应指令二、三）：

1. **不靠固定敏感词就下结论。** 关键词只用来"发现这里可能涉及对具体人员的指控"，
   真正决定放行与否的是「实体是否对得上 + 指控强度是否被夸大 + 时间/数量是否被夸大
   + 是否有官方原文摘录」这四项结构化的比对。
2. **实体必须能对上。** 只认「职务 + 姓名」或「姓名 + 职务」相邻的写法。
   裸姓名不抽取——中文里"职人员""名公职人员"这类片段太容易误当人名，
   宁可判"无法定位具体人员"而失败关闭，也不能凭猜测放行。
3. **官方通报不能自动证明所有相关报道都准确。** 所以比对是**逐项**的：
   指控强度、时间、人数分别核对，任一项被夸大就拒绝。
4. **任何"判定不了"的出口都返回非 VERIFIED 结果**，由调用方失败关闭。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------- 常量
#: 指控强度阶梯。数字越大表示处置越重。
#: 用途：文章把"接受审查调查"写成"已被双开"就是**夸大**，必须拒绝。
CLAIM_ORDER: Dict[str, int] = {
    "rumor": 0,                 # 传闻/网传（无权威口径）
    "under_investigation": 1,   # 接受审查调查 / 被查 / 被带走 / 失联协助调查
    "disciplinary": 2,          # 被处分 / 被免职 / 被问责 / 被诫勉
    "expelled": 3,              # 被双开 / 开除党籍 / 开除公职
    "prosecuted": 4,            # 被起诉 / 被公诉 / 被逮捕 / 移送司法
    "sentenced": 5,             # 被判处 / 获刑
}

#: 每个强度档的判定词（按强度从高到低匹配，先命中先得）
CLAIM_TERMS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("sentenced", ("被判处", "判处有期", "判处无期", "获刑", "一审宣判", "终审裁定")),
    ("prosecuted", ("被起诉", "被公诉", "提起公诉", "被逮捕", "批准逮捕",
                    "移送司法", "移送检察机关", "审查起诉")),
    ("expelled", ("被双开", "双开", "开除党籍", "开除公职", "开除党籍和公职",
                  "被开除党籍", "被开除公职")),
    ("disciplinary", ("被处分", "受到处分", "被免职", "被停职", "被问责",
                      "被诫勉", "党内警告", "政务警告", "被通报批评")),
    ("under_investigation", ("接受审查调查", "接受纪律审查", "接受监察调查",
                             "接受中央纪委国家监委", "纪律审查", "监察调查",
                             "审查调查", "被查", "被调查", "被查处",
                             "涉嫌严重违纪违法", "涉嫌违纪违法", "涉嫌违法",
                             "涉嫌犯罪", "落马", "被带走", "被留置", "配合调查",
                             "协助调查", "正在接受调查")),
)

#: 职务/身份词。实体抽取靠它定位，指控判定也靠它确认"这是针对人的指控"。
ROLE_TERMS: Tuple[str, ...] = (
    "公职人员", "官员", "干部", "书记", "局长", "县长", "市长", "厅长", "部长",
    "主任", "院长", "校长", "董事长", "总经理", "总裁", "首席执行官", "法定代表人",
    "实际控制人", "创始人", "董事", "监事", "高管", "镇长", "区长", "所长", "队长",
    "科长", "处长", "村支书", "主席", "委员", "法官", "检察官", "民警", "辅警",
    "副董事长", "副总裁", "副书记", "副局长", "副市长", "副主任", "副院长",
    "理事长", "秘书长", "巡视员", "调研员",
)

#: 间接/隐晦表达（V4.1.3 新增）：这些说法同样构成对具体人员的负面指控，
#: 只是没有直说"被查"。
IMPLICIT_TERMS: Tuple[str, ...] = (
    "失联", "联系不上", "无法联系", "下落不明", "被带走", "被请去", "被叫走",
    "已多日未露面", "未公开露面", "缺席重要会议", "暂停职务", "停止工作",
    "接受组织谈话", "配合调查", "协助调查", "正在接受调查", "被采取强制措施",
    "被限制人身自由", "辞去职务", "申请辞职", "不再担任", "被免去",
)

#: 事故/公共安全类（同样必须有官方通报，但判定口径与人员指控不同）
ACCIDENT_TERMS: Tuple[str, ...] = (
    "事故", "爆炸", "火灾", "坍塌", "泄漏", "中毒", "踩踏", "坠楼", "坠机",
    "沉船", "车祸", "伤亡", "遇难", "失联人员", "被困", "抢险", "救援",
)

#: 未证实传闻标记
RUMOR_TERMS: Tuple[str, ...] = (
    "网传", "网友爆料", "据知情人士", "知情人透露", "疑似", "未经证实",
    "网曝", "爆料称", "自媒体", "坊间传闻", "据了解", "有消息称", "传言",
)

#: 否定/辟谣口径
DENIAL_TERMS: Tuple[str, ...] = (
    "辟谣", "不实", "谣言", "系谣言", "否认", "查无此事", "并无此事",
    "纯属虚构", "未发现", "未接到",
)

#: 通报内容指纹的版本（V4.2-A / R-08）。
#:
#: * ``n1`` —— V4.1.4：``sha256(标题|链接|发布时间)``，裸 64 位十六进制，**不含摘录**；
#: * ``n2`` —— V4.2-A：``sha256(版本\\x1e标题\\x1f链接\\x1f发布时间\\x1f摘录)``，
#:   带 ``n2:`` 前缀。
#:
#: 版本号**写进哈希材料**，因此"给旧哈希补一个前缀"不能冒充新指纹。
#: 旧记录不会自动获得新验证资格：``validate_notice`` 要求版本必须是当前值。
FINGERPRINT_VERSION = "n2"

#: 职务词按长度倒序拼成正则分支，保证"副董事长"优先于"董事长"匹配
_ROLE_ALT = "|".join(sorted(ROLE_TERMS, key=len, reverse=True))

#: 职务前缀（副/常务/代/原/前）。做成通用前缀而不是穷举"副主席、副局长…"，
#: 否则每漏一个就得改一次代码，而漏掉的后果是角色记错、不是安全漏洞。
_ROLE_PREFIX_RX = r"(?:副|常务|代|原|前)?"

#: 姓名右侧的"终止字符"：出现这些字说明姓名已结束，后面是事件状态或标点。
#: 例："总经理王五已失联" → 王五 + 已；"董事长傅成玉接受…" → 傅成玉 + 接。
#: "严"是真实语料里最常见的一个（"…张建龙严重违纪违法"），漏了它会整条抽不出人名。
#: "等"是 V4.1.4 补的：「张三等 9 名高管被查」若抽不出"张三"，整条就走
#: NO_ENTITY 失败关闭，数量核验那一段根本到不了 —— 看起来"安全"，实际是误杀，
#: 而且掩盖了"人数到底能不能核对"这个问题。
_NAME_STOP_CHARS = "接受涉嫌被已正目失系因于将拟曾即遭疑严违构认辞免停查等，。；、：:（）() \t\n"

#: 「职务 + 姓名」：原中国石油化工集团公司党组书记、董事长傅成玉接受…
#: 姓名用量词**非贪婪** ``{2,3}?``：先按 2 字尝试，被终止字符挡住才扩到 3 字。
#: 这样"王五已失联"不会被抽成"王五已"。
_NAME_AFTER_ROLE = re.compile(
    rf"(?P<role>{_ROLE_PREFIX_RX}(?:{_ROLE_ALT}))"
    rf"(?P<name>[\u4e00-\u9fa5]{{2,3}}?)"
    rf"(?=[{re.escape(_NAME_STOP_CHARS)}]|$)"
)

#: 「姓名 + 职务」：张某局长涉嫌…
_NAME_BEFORE_ROLE = re.compile(
    rf"(?P<name>[\u4e00-\u9fa5]{{2,3}})(?P<role>{_ROLE_PREFIX_RX}(?:{_ROLE_ALT}))"
)

#: 提取"职务"用于记录（与姓名分开存，便于人工复核）
_ROLE_ONLY = re.compile(rf"(?:{_ROLE_ALT})")

_DATE_RE = re.compile(r"(\d{4})\s*[-年/]\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})")
_COUNT_RE = re.compile(r"(\d+)\s*(?:名|人|位)")

#: 中文数量词（"三人""十一名"）。只做 1–99 的常见写法：
#: 中文新闻里"3 名"和"三名"混用是常态，只认阿拉伯数字会让
#: "张三等三人被查" 完全绕过数量核验。
_CN_DIGITS = "一二三四五六七八九十"
_CN_COUNT_RE = re.compile(rf"([{_CN_DIGITS}两]{{1,3}})\s*(?:名|人|位)")

#: 数量与它的"归属实体"之间的取词窗口（字符数）。
#: 目的：把"9 人"绑定到它附近的那个人名，避免"数字相同但不是同一批人"被放过。
_COUNT_BIND_WINDOW = 14

#: 姓名黑名单：抽取结果落在这里说明是误抽，直接丢弃
_NAME_BLOCKLIST = frozenset({
    "公职", "人员", "官员", "干部", "工作", "有关", "相关", "负责", "原任",
    "现任", "该名", "多名", "若干", "记者", "编辑", "来源", "通报", "调查",
})

#: 绝不可能是姓氏开头的字。用于挡掉「传某县」「该局长」这类误抽片段。
#: 做法是宁可少抽（判"无法定位具体人员"→失败关闭），也不能把短语当人名。
_NAME_BAD_PREFIX = frozenset(
    "网传据某该有多近本当即在是为对关涉名位的了和与及或原现前后正已未不各每"
    "此其之并且但却只就还也都又很更最被让使把将对于关于")

#: 也几乎不会出现在姓名末尾的字（"司党组""政协"这类片段的尾巴）
_NAME_BAD_SUFFIX = frozenset("组司局部委办会厅院室站所队长员处科级等")

# --------------------------------------------------------------------- 实体
@dataclass
class Identity:
    """一条「姓名 + 职务」实体。"""

    name: str
    role: str = ""
    source: str = "text"

    def to_dict(self) -> Dict[str, str]:
        return {"name": self.name, "role": self.role, "source": self.source}


def extract_identities(text: Any) -> List[Identity]:
    """从文本里抽取「姓名 + 职务」。

    只认两种相邻写法，**不做裸姓名猜测**。抽取顺序与优先级：

    1. 先抽「职务 + 姓名」（如"董事长傅成玉"）——这种结构几乎不会有歧义；
    2. 再抽「姓名 + 职务」（如"张某局长"），但**跳过与第 1 步重叠的片段**，
       否则"中国石化原董事长傅成玉"会被顺带抽出一个"石化原"的假人名。

    同一姓名只保留首次出现。
    """
    raw = str(text or "")
    if not raw.strip():
        return []

    found: List[Identity] = []
    seen: set = set()
    #: 第一段（职务+姓名）命中的**全部**区间，用于第二段去重叠。
    #:
    #: V4.1.4 修正：这里必须收集"全部"命中，包括因为重名被 ``seen`` 跳过的那些。
    #: 旧实现只把**被采纳**的命中记进 ``spans``，于是同一人名第二次出现时的
    #: 「职务+姓名」没有登记区间，紧随其前的「姓名+职务」片段就无法被判重叠 ——
    #: 实测 ``某省属企业原董事长张三被查 … 原董事长张三已被带走`` 会额外抽出
    #: 一个假人名 ``属企业``，进而让身份核对误判"正文提到的人不在通报里"。
    after_spans: List[Tuple[int, int]] = [
        m.span() for m in _NAME_AFTER_ROLE.finditer(raw)
        if _is_plausible_name(m.group("name"))
    ]

    for m in _NAME_AFTER_ROLE.finditer(raw):
        name = m.group("name")
        if not _is_plausible_name(name) or name in seen:
            continue
        seen.add(name)
        found.append(Identity(name=name, role=m.group("role"),
                              source="role_then_name"))

    for m in _NAME_BEFORE_ROLE.finditer(raw):
        name = m.group("name")
        if not _is_plausible_name(name) or name in seen:
            continue
        if any(_overlaps(m.span(), s) for s in after_spans):
            continue
        seen.add(name)
        found.append(Identity(name=name, role=m.group("role"),
                              source="name_then_role"))

    return found


def _overlaps(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _is_plausible_name(name: str) -> bool:
    if not name or len(name) < 2:
        return False
    if name in _NAME_BLOCKLIST:
        return False
    if name[0] in _NAME_BAD_PREFIX:
        return False
    if name[-1] in _NAME_BAD_SUFFIX:
        return False
    if any(ch in name for ch in "的了和与及或在是名为"):
        return False
    return True


def entity_names(text: Any) -> List[str]:
    return [i.name for i in extract_identities(text)]


# --------------------------------------------------------------------- 指控
@dataclass
class Claim:
    code: str = ""
    level: int = -1
    terms: List[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return self.level >= 0

    def to_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "level": self.level, "terms": list(self.terms)}


def classify_claim(text: Any) -> Claim:
    """把文本归到指控强度阶梯上（取**最强**的一档）。"""
    raw = str(text or "")
    for code, terms in CLAIM_TERMS:
        hit = [t for t in terms if t in raw]
        if hit:
            return Claim(code=code, level=CLAIM_ORDER[code], terms=hit)
    return Claim()


def has_implicit_accusation(text: Any) -> List[str]:
    raw = str(text or "")
    return [t for t in IMPLICIT_TERMS if t in raw]


def has_rumor_marker(text: Any) -> List[str]:
    raw = str(text or "")
    return [t for t in RUMOR_TERMS if t in raw]


def has_denial(text: Any) -> List[str]:
    raw = str(text or "")
    return [t for t in DENIAL_TERMS if t in raw]


def _cn_to_int(text: str) -> Optional[int]:
    """中文数量词 → 整数（只覆盖 1–99 的常见写法，认不出返回 ``None``）。"""
    s = str(text or "").strip().replace("两", "二")
    if not s:
        return None
    if all(ch in _CN_DIGITS for ch in s):
        if s == "十":
            return 10
        if s.startswith("十"):                 # 十一 … 十九
            return 10 + _CN_DIGITS.index(s[1]) + 1
        if "十" in s:                          # 二十 / 二十三
            head, _, tail = s.partition("十")
            tens = _CN_DIGITS.index(head) + 1
            ones = (_CN_DIGITS.index(tail) + 1) if tail else 0
            return tens * 10 + ones
        if len(s) == 1:                        # 一 … 九
            return _CN_DIGITS.index(s) + 1
    return None


def extract_counts(text: Any) -> List[int]:
    """文本里出现的"人数"集合（升序去重）。

    同时识别阿拉伯数字与中文数量词：「9 名」「九名」「三人」都算。
    只认 ``名/人/位`` 三个量词 —— 放宽到裸数字会把年份、金额、编号全卷进来。
    """
    raw = str(text or "")
    out = {int(m.group(1)) for m in _COUNT_RE.finditer(raw)}
    for m in _CN_COUNT_RE.finditer(raw):
        value = _cn_to_int(m.group(1))
        if value is not None:
            out.add(value)
    return sorted(out)


def extract_count_bindings(text: Any) -> Dict[int, str]:
    """把每个"人数"绑定到它就近的**已知实体**：``{9: "张三"}``。

    ## 为什么需要绑定

    V4.1.3.1 审计的要求是"多主体多数量必须正确绑定"。只比较
    "正文数字集合 ∩ 通报数字集合"是不够的：

    * 正文「张三等 9 人被查」，通报把 9 人这一定语安到了另一个人头上 ——
      数字有交集，但**不是同一批人**。

    ## 只认已知实体，不做自由文本猜测

    实现上只用 :func:`extract_identities` 已经识别出来的姓名做匹配，取数量词
    前 ``_COUNT_BIND_WINDOW`` 字符里**最靠后出现**的那个。刻意不去正则抓
    "任意 2~3 个汉字"：实测 ``一条红色预警 9名公职人员被查`` 会抓出
    ``色预警`` 这种垃圾绑定，进而造成误判。抽不到就返回空串（表示"这个数字
    没有绑定到具体的人"），下游不会据此下结论。
    """
    raw = str(text or "")
    known = [i.name for i in extract_identities(raw)]
    out: Dict[int, str] = {}
    if not known:
        return out

    def _bind(match, value: Optional[int]) -> None:
        if value is None or value in out:
            return
        head = raw[max(0, match.start() - _COUNT_BIND_WINDOW):match.start()]
        hits = [(head.rfind(name), name) for name in known if name in head]
        out[value] = max(hits)[1] if hits else ""

    for m in _COUNT_RE.finditer(raw):
        _bind(m, int(m.group(1)))
    for m in _CN_COUNT_RE.finditer(raw):
        _bind(m, _cn_to_int(m.group(1)))
    return out


def extract_dates(text: Any) -> List[date]:
    raw = str(text or "")
    out: List[date] = []
    for m in _DATE_RE.finditer(raw):
        try:
            out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
    return out


def _parse_dt(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        # 兼容 "2026-10-31 17:30"
        try:
            dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                dt = datetime.strptime(text[:10], "%Y-%m-%d")
            except ValueError:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt


# --------------------------------------------------------------------- 标识
def event_id_for(adapter_key: Any, url: Any) -> str:
    """官方通报记录 ID。

    **它标识的是"这条通报"，不是"现实世界的那起事件"。** 同一起事件可能有多条
    通报（立案/双开/起诉），每条一个 event_id；跨通报的关联靠
    ``involved_entity`` + ``claim_code``，不靠 event_id。这一点写清楚是为了
    避免把 ID 当成"事件唯一键"来用。
    """
    blob = f"{str(adapter_key or '').strip().lower()}|{str(url or '').strip()}"
    return "ev-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def notice_fingerprint(notice: Dict[str, Any]) -> str:
    """通报内容指纹：**标题 + 链接 + 发布时间 + 正文摘录**（V4.2-A / R-08）。

    ## 为什么必须把摘录算进来

    V4.1.4 的指纹只覆盖「标题|链接|发布时间」。R031 审计登记了 R-08：一条申报
    的原文摘录被改写，指纹不变，``validate_notice`` 照样通过 —— 于是"通报正文"
    这个**真正用来逐项比对的东西**反而没有完整性保护。谁改了摘录，谁就等于改写了
    证据，却不在指纹上留痕。

    现在摘录进入指纹，且字段之间用 ``\\x1f`` / 材料前用 ``\\x1e`` 分隔 ——
    不再用 ``|`` 拼接：``|`` 是正文里可能出现的字符，``标题="A|B"`` 与
    ``标题="A", 链接="B"`` 会拼出同一串字节，属于**碰撞式歧义**。
    控制字符不会出现在任何一条真实通报表述里。

    ## 版本标记

    输出形如 ``n2:<64 位十六进制>``，版本号同时出现在返回值前缀与哈希材料里。
    这样：

    * 旧记录（裸 64 位十六进制，= 版本 ``n1``）**不会**被当成新指纹接受，
      见 :func:`fingerprint_version` / :func:`is_current_fingerprint`；
    * 手工在旧哈希前补一个 ``n2:`` 也没用 —— 材料里带版本号，重算必然不等。

    ## 规范化

    | 字段 | 规范化方式 |
    |---|---|
    | ``title`` | 去首尾空白，内部连续空白折叠为单个空格，``\\xa0``/``\\u3000`` 视为空白 |
    | 链接 | 去首尾空白（**不做**大小写/百分号/参数重排 —— 链接是来源身份的一部分） |
    | ``published_at`` | 去首尾空白 |
    | 摘录 | 去首尾空白，内部连续空白折叠为单个空格 |

    刻意**不**做全角半角归一、不删标点：指纹只回答"是不是同一份字节"，
    任何"聪明"的归一都会让"改一个全角字符"变成不可见改动。
    """
    material = "\x1e".join([
        FINGERPRINT_VERSION,
        _norm_fp_text(notice.get("title")),
        _norm_fp_text(notice.get("official_source_url")
                      or notice.get("source_url")),
        _norm_fp_text(notice.get("published_at")),
        _norm_fp_text(notice_excerpt(notice)),
    ])
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"{FINGERPRINT_VERSION}:{digest}"


def notice_excerpt(notice: Dict[str, Any]) -> str:
    """通报的正文摘录：``evidence_excerpt`` 优先，退回 ``excerpt``。

    两列在库里是同一个值的两份拷贝（``store._official_notice_from_row`` 同时填），
    但外部构造的记录可能只给其中一个，所以必须有一条统一的取值口径 ——
    否则"改哪一列"会决定"指纹算不算"，那就等于留了个后门。
    """
    if not isinstance(notice, dict):
        return ""
    return str(notice.get("evidence_excerpt") or notice.get("excerpt") or "")


_FP_WS = re.compile(r"[\s\u00a0\u3000]+")


def _norm_fp_text(value: Any) -> str:
    return _FP_WS.sub(" ", str(value or "")).strip()


def fingerprint_version(value: Any) -> str:
    """判断一个指纹值属于哪一代：``n2`` / ``n1``（旧）/ ``""``（非法）。

    * ``n2`` —— 当前版本，覆盖摘录；
    * ``n1`` —— V4.1.4 的裸 64 位十六进制，**不覆盖摘录**，不得自动获得新资格；
    * ``""`` —— 既不是 64 位十六进制也没有 ``n2:`` 前缀，属于伪造/损坏。
    """
    text = str(value or "")
    if text.startswith(f"{FINGERPRINT_VERSION}:"):
        body = text[len(FINGERPRINT_VERSION) + 1:]
        return FINGERPRINT_VERSION if _is_hex64(body) else ""
    return "n1" if _is_hex64(text) else ""


def _is_hex64(text: str) -> bool:
    return len(text) == 64 and all(c in "0123456789abcdef" for c in text)


def is_current_fingerprint(value: Any) -> bool:
    """指纹是否为当前版本（旧版本一律 ``False``，由调用方失败关闭）。"""
    return fingerprint_version(value) == FINGERPRINT_VERSION



def content_fingerprint(text: Any) -> str:
    """被核实内容的指纹（正文去空白后取哈希）。"""
    blob = re.sub(r"\s+", "", str(text or ""))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ------------------------------------------- 证据行副本完整性（V4.2-A.4.4 / R-08.2）
#: 证据行副本摘录哈希在 ``official_evidence.detail_json`` 里的键名。
#:
#: ## 为什么放在 ``detail`` 而不是新列
#:
#: ``detail_json`` 本来就是证据行的自由扩展位（``store._official_evidence_from_row``
#: 直接 ``json.loads``）。把哈希放这里**不需要任何 DDL 变更、不需要历史迁移**，
#: 完全符合 R-08.2 的安全边界（不修改生产数据库结构）。
#:
#: ## 它保护什么、不保护什么
#:
#: * **保护**：证据行副本 ``evidence_excerpt`` 被单独改写（含 >400 字符之后的尾部）——
#:   重算哈希与写入时的值不符，直接拒绝。这是第 9 步"两侧一致"判据**看不到**的那一段。
#: * **不保护**：同时改写「副本 + 哈希」的攻击者。哈希本身不构成信任锚，
#:   那种情形仍由第 9 步（与受 L1 指纹 / L2 封签保护的通报原文比对）拦下。
#: * **不替代** L2 长期 HMAC：封签钉的是"核实当时那条**通报**长什么样"，
#:   哈希钉的是"这条**证据行**当时抄了什么"，两者对象不同、不可互相顶替。
EXCERPT_HASH_KEY = "evidence_excerpt_sha256"

#: 写入时副本摘录的字符数（与哈希同源，便于审计时一眼看出当时抄了多少）
EXCERPT_LEN_KEY = "evidence_excerpt_length"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def is_excerpt_hash(value: Any) -> bool:
    """是否为合法的摘录哈希（64 位小写十六进制）。"""
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def evidence_excerpt_sha256(text: Any) -> str:
    """证据行副本摘录的哈希（V4.2-A.4.4 / R-08.2）。

    ## 规范化：刻意什么都不做

    * **不做**空白折叠 —— 与 :func:`content_fingerprint` 的"去空白"口径**不同**，
      因为这里要回答的是"副本是不是写入时那串字节"，任何归一都会让
      "改一个空格/换行"变成不可见改动；
    * **不做** strip —— 理由同上，首尾空白也是内容；
    * **不截断** —— 入参多长就哈希多长，绝不在这里静默丢内容。

    编码固定为 UTF-8（与 :func:`notice_fingerprint` 的哈希材料一致）。

    ## 空值与空字符串

    * ``text is None`` 与 ``text == ""`` 都返回**空串的哈希**
      （``e3b0c442…``）—— 在 SQLite 里 ``NULL`` 与 ``''`` 经
      ``str(row[...] or "")`` 之后本就不可区分，硬造一个"None 专用哈希"
      只会制造无法验证的幽灵状态；
    * "没有记录哈希" 与 "哈希为空" 的区别由**字段是否存在**表达：
      键不存在 = 旧记录（如实报告缺失，不自动补写、不自动认定可信）；
      键存在但不是 64 位十六进制 = 被篡改/损坏，**直接拒绝**。
    """
    raw = "" if text is None else str(text)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------- 核实
#: 核实结果取值。除 ``VERIFIED`` 外**全部视为未通过**（失败关闭）。
RESULT_VERIFIED = "VERIFIED"
RESULT_NO_EVIDENCE = "NO_EVIDENCE"
RESULT_NO_ENTITY = "NO_ENTITY"
RESULT_ENTITY_MISMATCH = "ENTITY_MISMATCH"
RESULT_CLAIM_ESCALATED = "CLAIM_ESCALATED"
RESULT_CLAIM_MISMATCH = "CLAIM_MISMATCH"
RESULT_COUNT_UNVERIFIED = "COUNT_UNVERIFIED"
RESULT_TIME_MISMATCH = "TIME_MISMATCH"
RESULT_EXCERPT_MISSING = "EXCERPT_MISSING"
RESULT_REPUTED_UNVERIFIED = "REPUTED_UNVERIFIED"

#: 每个结果对应的规则码（供检查器直接产出 finding）
RESULT_CODES: Dict[str, str] = {
    RESULT_NO_EVIDENCE: "PUBLIC_EVENT_EVIDENCE_MISSING",
    RESULT_NO_ENTITY: "PUBLIC_EVENT_ENTITY_UNRESOLVED",
    RESULT_ENTITY_MISMATCH: "PUBLIC_EVENT_ENTITY_MISMATCH",
    RESULT_CLAIM_ESCALATED: "PUBLIC_EVENT_CLAIM_ESCALATED",
    RESULT_CLAIM_MISMATCH: "PUBLIC_EVENT_CLAIM_MISMATCH",
    RESULT_COUNT_UNVERIFIED: "PUBLIC_EVENT_COUNT_UNVERIFIED",
    RESULT_TIME_MISMATCH: "PUBLIC_EVENT_TIME_MISMATCH",
    RESULT_EXCERPT_MISSING: "PUBLIC_EVENT_EVIDENCE_NO_EXCERPT",
    RESULT_REPUTED_UNVERIFIED: "PUBLIC_EVENT_REPUTED_UNVERIFIED",
}

#: 结果的中文说明（用于 finding message 与报告）
RESULT_LABELS: Dict[str, str] = {
    RESULT_VERIFIED: "已由官方通报警实",
    RESULT_NO_EVIDENCE: "证据库中没有与该实体匹配的官方通报",
    RESULT_NO_ENTITY: "无法从文本中定位具体人员（无「职务+姓名」结构）",
    RESULT_ENTITY_MISMATCH: "官方通报中的人员与文本所指人员不一致",
    RESULT_CLAIM_ESCALATED: "文本的处置结论比官方通报更重（夸大事实）",
    RESULT_CLAIM_MISMATCH: "文本的具体指控与官方通报表述不一致",
    RESULT_COUNT_UNVERIFIED: "文本声称的人数无法用官方通报核对",
    RESULT_TIME_MISMATCH: "文本声称的时间晚于官方通报发布时间，通报无法支持",
    RESULT_EXCERPT_MISSING: "官方通报缺少可引用的原文摘录",
    RESULT_REPUTED_UNVERIFIED: "文本自称引自官方但证据库无对应通报",
}


@dataclass
class Verdict:
    """一次核实的完整结论。字段与 ``official_evidence`` 表一一对应。"""

    result: str
    entity: str = ""
    role: str = ""
    claim: str = ""
    claim_code: str = ""
    event_id: str = ""
    official_source: str = ""
    official_source_url: str = ""
    evidence_excerpt: str = ""
    reasons: List[str] = field(default_factory=list)

    @property
    def verified(self) -> bool:
        return self.result == RESULT_VERIFIED

    @property
    def code(self) -> str:
        return RESULT_CODES.get(self.result, "")

    def label(self) -> str:
        return RESULT_LABELS.get(self.result, self.result)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "result": self.result,
            "entity": self.entity,
            "role": self.role,
            "claim": self.claim,
            "claim_code": self.claim_code,
            "event_id": self.event_id,
            "official_source": self.official_source,
            "official_source_url": self.official_source_url,
            "evidence_excerpt": self.evidence_excerpt,
            "reasons": list(self.reasons),
        }


def verify_candidate(text: Any, notices: Sequence[Dict[str, Any]],
                     *, tolerate_days: int = 1) -> Verdict:
    """把一段文本对证据库里的官方通报做逐项核对。

    ``notices`` 是已经从库里查出来的候选通报（同一实体或同一批检索结果），
    本函数**不查库**。返回的第一个"通过"的通报即认定核实成功；若全部不通过，
    返回其中最能说明问题的那一个结论（优先级见 :func:`_pick`）。
    """
    raw = str(text or "")
    entities = extract_identities(raw)
    claim = classify_claim(raw)
    implied = has_implicit_accusation(raw)
    rumor = has_rumor_marker(raw)
    counts = extract_counts(raw)
    count_bind = extract_count_bindings(raw)
    dates = extract_dates(raw)

    if not entities:
        # 兜底：正文里没写职务时（"张三被查"），只要出现**恰好一个**通报里的
        # 涉案姓名，就按那个实体核对。出现多个则歧义 → 仍判无法定位（失败关闭）。
        fallback = _literal_entity(raw, notices)
        if fallback is None:
            return Verdict(
                result=RESULT_NO_ENTITY,
                claim=claim.code, claim_code=claim.code,
                reasons=["文本中没有「职务+姓名」结构，无法定位具体人员"],
            )
        entities = [fallback]

    primary = entities[0]

    if not notices:
        # 自称引自官方但证据库没有 → 单独给一个更严重的结论，
        # 因为这正是"伪造官方口径"的高风险形态。
        looks_official = _claims_official_in_text(raw)
        result = RESULT_REPUTED_UNVERIFIED if looks_official else RESULT_NO_EVIDENCE
        return Verdict(
            result=result,
            entity=primary.name, role=primary.role,
            claim="、".join(claim.terms), claim_code=claim.code,
            reasons=[RESULT_LABELS[result]],
        )

    verdicts: List[Verdict] = []
    for notice in notices:
        verdicts.append(_verify_one(raw, primary, claim, implied, rumor, counts,
                                    count_bind, dates, notice,
                                    tolerate_days=tolerate_days))

    for v in verdicts:
        if v.verified:
            return v
    return _pick(verdicts)


def _literal_entity(text: str, notices: Sequence[Dict[str, Any]]) -> Optional[Identity]:
    """正文没写职务时的兜底实体定位。

    要求：文本里**恰好出现一个**候选通报的涉案姓名。零个 → 无法定位；
    两个及以上 → 歧义，宁可失败关闭也不猜。
    """
    names = {str(n.get("involved_entity") or "") for n in notices or ()}
    hits = [n for n in names if n and n in text]
    if len(hits) != 1:
        return None
    return Identity(name=hits[0], source="literal_match")


def _claims_official_in_text(text: str) -> bool:
    """文本是否自称引自官方（"中央纪委通报""官方通报""据通报"等）。"""
    markers = ("中央纪委", "国家监委", "纪委监委", "官方通报", "据通报", "通报称",
               "公安机关通报", "检察院通报", "法院通报", "政府新闻办")
    return any(m in text for m in markers)


def _verify_one(candidate: str, primary: Identity, claim: Claim,
                implied: Sequence[str], rumor: Sequence[str],
                counts: Sequence[int], count_bind: Dict[int, str],
                dates: Sequence[date],
                notice: Dict[str, Any], *, tolerate_days: int) -> Verdict:
    """单条通报的逐项核对。顺序：实体 → 摘录 → 时间 → 数量 → 强度。"""
    n_url = str(notice.get("official_source_url") or notice.get("source_url") or "")
    n_title = str(notice.get("title") or "")
    n_excerpt = str(notice.get("evidence_excerpt") or notice.get("excerpt") or "")
    n_source = str(notice.get("official_source") or "")
    n_event = str(notice.get("event_id") or event_id_for(
        notice.get("adapter_key") or "", n_url))
    n_entity = str(notice.get("involved_entity") or "")
    if not n_entity:
        cand = extract_identities(n_title)
        n_entity = cand[0].name if cand else ""

    base = dict(
        entity=primary.name, role=primary.role,
        claim="、".join(claim.terms) or "、".join(list(implied)[:3]),
        claim_code=claim.code,
        event_id=n_event, official_source=n_source, official_source_url=n_url,
        # V4.2-A.4.4 / R-08.2：**不再截到 400**。
        #
        # 这里是 ``Verdict.evidence_excerpt`` 的唯一来源，而它会被 ``_bare_row``
        # 原样写进 ``official_evidence.evidence_excerpt``。旧实现截到 400，于是
        # 证据行副本永远比通报原文短，第 9 步的"两侧一致"判据在 400 以后
        # 变成比较"400 字副本 vs N 字原文"，只能靠截断掩平 —— 那正是 R-08.1
        # 登记的 a/b 两项风险的根因。现在两侧都是原文全量，可以直接全等比较。
        evidence_excerpt=n_excerpt,
    )

    # ---- 1) 实体 ----
    if n_entity and n_entity != primary.name:
        return Verdict(
            result=RESULT_ENTITY_MISMATCH, reasons=[
                f"文本指向「{primary.name}」，通报涉及「{n_entity}」"],
            **base)

    # ---- 2) 摘录（没有原文摘录就无法"核对原文是否支持指控"）----
    if not n_excerpt.strip():
        return Verdict(result=RESULT_EXCERPT_MISSING,
                       reasons=["该通报未保存原文摘录，无法逐项比对"], **base)

    # ---- 3) 时间 ----
    published = _parse_dt(notice.get("published_at"))
    if published and dates:
        limit = published.date() + timedelta(days=tolerate_days)
        late = [d for d in dates if d > limit]
        if late:
            return Verdict(
                result=RESULT_TIME_MISMATCH,
                reasons=[f"文本声称 {late[0].isoformat()}，"
                         f"晚于通报发布日 {published.date().isoformat()}"],
                **base)

    # ---- 4) 数量 ----
    #
    # V4.1.4 / P0-4：旧实现要求"正文有人数 **且** 通报有人数 **且** 两者无交集"
    # 三条同时成立才判不一致 —— 于是「正文说 9 人、通报一个数字都没有」时
    # 整个数量比对被**跳过**，直接靠后面的强度比对放行。审计实测：
    # 「某省属企业原董事长张三等 9 名高管被查」对一条只有"张三接受审查调查"
    # 的单人通报，判 VERIFIED。
    #
    # 现在只要正文给了人数，就必须在通报里找到对应人数：
    # 找不到 → 无法核对 → 失败关闭；找得到但数值不同 → 不一致；
    # 数值相同但绑到不同的人 → 不是同一批人，同样不能算核实通过。
    n_counts = extract_counts(n_title + " " + n_excerpt)
    if counts:
        if not n_counts:
            return Verdict(
                result=RESULT_COUNT_UNVERIFIED,
                reasons=[f"文本称 {counts} 人，通报未给出任何人数，无法核对"], **base)
        if not set(counts) & set(n_counts):
            return Verdict(
                result=RESULT_CLAIM_MISMATCH,
                reasons=[f"文本称 {counts} 人，通报为 {n_counts} 人"], **base)

        n_bind = extract_count_bindings(n_title + " " + n_excerpt)
        for value in sorted(set(counts) & set(n_counts)):
            mine, theirs = count_bind.get(value, ""), n_bind.get(value, "")
            if mine and theirs and mine != theirs:
                return Verdict(
                    result=RESULT_COUNT_UNVERIFIED,
                    reasons=[f"「{value} 人」在文本中指 {mine}，在通报中指 {theirs}，"
                             f"不是同一批人"], **base)

    # ---- 5) 强度（夸大事实）----
    n_claim = classify_claim(n_title + " " + n_excerpt)
    if claim.found and n_claim.found and claim.level > n_claim.level:
        return Verdict(
            result=RESULT_CLAIM_ESCALATED,
            reasons=[f"文本称「{claim.code}」(强度 {claim.level})，"
                     f"通报仅到「{n_claim.code}」(强度 {n_claim.level})"], **base)

    # ---- 6) 传闻口径：官方已通报的仍带"网传"，属表述不严谨，需复核 ----
    if rumor and not any(t in n_excerpt for t in rumor):
        return Verdict(
            result=RESULT_REPUTED_UNVERIFIED,
            reasons=["文本保留「网传/疑似」口径，但官方通报已给出确定表述"], **base)

    return Verdict(result=RESULT_VERIFIED, reasons=["实体、时间、数量、强度均与通报一致"],
                   **base)


#: 结论严重度排序：数字越小越"该优先报告"（因为更接近伪造/夸大）
_RESULT_PRIORITY = {
    RESULT_ENTITY_MISMATCH: 0,
    RESULT_CLAIM_ESCALATED: 1,
    RESULT_TIME_MISMATCH: 2,
    RESULT_CLAIM_MISMATCH: 3,
    RESULT_COUNT_UNVERIFIED: 4,
    RESULT_REPUTED_UNVERIFIED: 5,
    RESULT_EXCERPT_MISSING: 6,
    RESULT_NO_EVIDENCE: 7,
    RESULT_NO_ENTITY: 8,
    RESULT_VERIFIED: 9,
}


def _pick(verdicts: Sequence[Verdict]) -> Verdict:
    if not verdicts:
        return Verdict(result=RESULT_NO_EVIDENCE,
                       reasons=[RESULT_LABELS[RESULT_NO_EVIDENCE]])
    return sorted(verdicts, key=lambda v: _RESULT_PRIORITY.get(v.result, 99))[0]


def verdict_code(result: str) -> str:
    return RESULT_CODES.get(str(result or ""), "")


def is_verified(result: Any) -> bool:
    return str(result or "").upper() == RESULT_VERIFIED


__all__ = [
    "CLAIM_ORDER", "CLAIM_TERMS", "ROLE_TERMS", "IMPLICIT_TERMS", "ACCIDENT_TERMS",
    "RUMOR_TERMS", "DENIAL_TERMS",
    "Identity", "Claim", "Verdict",
    "extract_identities", "entity_names", "classify_claim",
    "has_implicit_accusation", "has_rumor_marker", "has_denial",
    "extract_counts", "extract_count_bindings", "extract_dates",
    "event_id_for", "notice_fingerprint", "notice_excerpt", "content_fingerprint",
    "FINGERPRINT_VERSION", "fingerprint_version", "is_current_fingerprint",
    "EXCERPT_HASH_KEY", "EXCERPT_LEN_KEY", "evidence_excerpt_sha256", "is_excerpt_hash",
    "verify_candidate", "verdict_code", "is_verified",
    "RESULT_VERIFIED", "RESULT_NO_EVIDENCE", "RESULT_NO_ENTITY",
    "RESULT_ENTITY_MISMATCH", "RESULT_CLAIM_ESCALATED", "RESULT_CLAIM_MISMATCH",
    "RESULT_COUNT_UNVERIFIED",
    "RESULT_TIME_MISMATCH", "RESULT_EXCERPT_MISSING", "RESULT_REPUTED_UNVERIFIED",
    "RESULT_CODES", "RESULT_LABELS",
]
