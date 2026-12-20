"""AI 自有配图：图文链路的补充来源，不是权益闸门的绕过。

项目负责人验收要求：
- 优先「已有明确授权且成功去掉 logo」的抖音图；不足再用本模块。
- 必须有明确的生成来源记录，并按监管和平台要求做 AI 标识。
- 不得做成以假乱真的新闻现场图或未经授权的真人肖像。
- 生成失败或不合格（无标识、无来源记录、政策拒绝）一律失败关闭，不发。
- 不改既有素材的授权标记；真实转载图的权益闸门不变。
"""
from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple

from ttauto.media.registry import RIGHTS_OWNED
from ttauto.media.secret_redact import redact_obj, redact_secrets
from ttauto.timeutil import now_iso, today as shanghai_today

POLICY_VERSION = "2026-11-13.1"

# 显式可见标识（与 policy_checker._AI_LABEL_PATTERNS 可对齐的表述）
VISIBLE_LABEL = "AI生成"
ATTRIBUTION_TEXT = "配图由AI生成"
# 写入正文的声明，必须能被 _ai_label_in_text 命中（含「ai生成」）；
# 带句末句号，否则作为正文最后一段会被结构检查判 STRUCT_ABRUPT_ENDING。
ARTICLE_CREDIT = "配图由AI生成。"

# 失败关闭码
AI_ILLUST_NEWS_SCENE_REFUSED = "AI_ILLUST_NEWS_SCENE_REFUSED"
AI_ILLUST_PORTRAIT_REFUSED = "AI_ILLUST_PORTRAIT_REFUSED"
AI_ILLUST_GENERATE_FAILED = "AI_ILLUST_GENERATE_FAILED"
AI_ILLUST_LABEL_FAILED = "AI_ILLUST_LABEL_FAILED"
AI_ILLUST_PROVENANCE_INCOMPLETE = "AI_ILLUST_PROVENANCE_INCOMPLETE"
AI_ILLUST_UNQUALIFIED = "AI_ILLUST_UNQUALIFIED"
AI_ILLUST_NOT_CONFIGURED = "AI_ILLUST_NOT_CONFIGURED"
AI_ILLUST_CAMERA_PHOTO = "AI_ILLUST_CAMERA_PHOTO"
AI_ILLUST_IMPORT_FAILED = "AI_ILLUST_IMPORT_FAILED"
AI_ILLUST_LICENSE_REJECTED = "AI_ILLUST_LICENSE_REJECTED"
AI_ILLUST_NO_API_KEY = "AI_ILLUST_NO_API_KEY"
AI_ILLUST_MODEL_NOT_ENABLED = "AI_ILLUST_MODEL_NOT_ENABLED"
AI_ILLUST_API_ERROR = "AI_ILLUST_API_ERROR"
AI_ILLUST_BUDGET_EXCEEDED = "AI_ILLUST_BUDGET_EXCEEDED"
AI_ILLUST_OUTPUT_TOO_SMALL = "AI_ILLUST_OUTPUT_TOO_SMALL"
# D-052 第 6 项：按火山方舟原始 HTTP 状态码 + error.code 精确映射的错误类别
AI_ILLUST_CONTENT_BLOCKED = "AI_ILLUST_CONTENT_BLOCKED"
AI_ILLUST_RATE_LIMITED = "AI_ILLUST_RATE_LIMITED"
AI_ILLUST_AUTH_FAILED = "AI_ILLUST_AUTH_FAILED"
AI_ILLUST_TIMEOUT_OR_SERVER_ERROR = "AI_ILLUST_TIMEOUT_OR_SERVER_ERROR"
AI_ILLUST_UNKNOWN_ERROR = "AI_ILLUST_UNKNOWN_ERROR"

# D-052 第 6 项：内容审核拦截时唯一允许的一次重试所用的中性提示词——
# 固定文本，只画抽象场景：无人物、无 logo、无文字；不带任何主题词。
NEUTRAL_RETRY_PROMPT = (
    "为新闻评述文章绘制一幅抽象背景示意图：柔和渐变色块、简单几何图形与线条组成的抽象构图，"
    "不表现任何具体场景、地点或事件。\n"
    "画面中不得出现任何人物、人形或面孔，不得出现任何 logo、队徽、商标或标志，"
    "不得出现任何文字、字母或数字。风格：扁平插画、抽象符号；非写实、非摄影、非照片。"
    "必须在画面中预留底部区域以便施加「AI生成」显式标识。"
)
MAX_CONTENT_BLOCK_RETRIES = 1

# 若提示词/需求明确要求「现场照片」等，仍只允许示意图，并拒绝写实照片意图。
# 主题本身是新闻事件不构成拒绝（仍可画信息示意图）。
_NEWS_SCENE_DEMAND = (
    "新闻现场图", "新闻现场照片", "现场照片", "现场实拍", "实拍图",
    "现场抓拍", "假现场", "新闻摄影", "事发现场照片", "事故现场照片",
    "火灾现场照片", "案发现场照片", "独家现场照",
    "photorealistic news", "news photo", "breaking news photo",
    "photojournalism photo", "on the scene photo", "fake news photo",
)

_PORTRAIT_DEMAND = (
    "真人肖像", "人物肖像", "面部特写", "人脸特写", "头像照片",
    "证件照", "半身像", "肖像照片", "真人照片", "当事人照片",
    "名人肖像", "明星照片", "人脸照片",
    "portrait photo", "headshot", "real person photo", "likeness photo",
)

# 可见标识条的背景，供自检采样
_LABEL_BG = (16, 16, 16)
_LABEL_FG = (255, 255, 255)
_LABEL_ACCENT = (255, 214, 0)  # 黄条，增强可感知性


class ImageGenerator(Protocol):
    def generate(self, prompt: str, *, context: Dict[str, Any]) -> "GenerationRaw":
        ...


@dataclass
class GenerationRaw:
    ok: bool
    reason: str = ""
    code: str = ""
    data: bytes = b""
    model: str = ""
    mime: str = "image/png"
    prompt_used: str = ""
    #: 接口是否声明已带隐式/平台水印：只如实记录返回值，缺字段为 "unknown"，不伪造。
    implicit_watermark: str = "unknown"
    width: int = 0
    height: int = 0
    #: D-052 第 6 项：接口错误的脱敏摘要（http_status、原始 code、message、request_id），
    #: 不含密钥；成功时为空。
    api_error: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # D-053 第 4 项：原因与接口错误摘要在进入任何记录前脱敏
        self.reason = redact_secrets(self.reason)
        self.api_error = redact_obj(dict(self.api_error or {}))


@dataclass
class PolicyVerdict:
    ok: bool
    code: str = ""
    reason: str = ""
    safe_prompt: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "code": self.code, "reason": self.reason,
            "safe_prompt": self.safe_prompt, "policy_version": POLICY_VERSION,
        }


@dataclass
class IllustrationOutcome:
    ok: bool
    code: str = ""
    reason: str = ""
    asset_id: str = ""
    provenance: Dict[str, Any] = field(default_factory=dict)
    record: Any = None

    def __post_init__(self) -> None:
        # D-053 第 4 项：失败原因（含后端异常文本）与 provenance 一律脱敏
        self.reason = redact_secrets(self.reason)
        self.provenance = redact_obj(dict(self.provenance or {}))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "reason": self.reason,
            "asset_id": self.asset_id,
            "provenance": dict(self.provenance),
        }


class NullImageGenerator:
    """未配置图像生成后端时的默认实现：失败关闭，不产出任何像素。"""

    def generate(self, prompt: str, *, context: Dict[str, Any]) -> GenerationRaw:
        return GenerationRaw(
            ok=False,
            code=AI_ILLUST_NOT_CONFIGURED,
            reason="未配置图像生成后端，AI 配图失败关闭",
            prompt_used=prompt,
        )


def _haystack(topic: Any, title: str, summary: str, extra_prompt: str = "") -> str:
    parts = [title or "", summary or "", extra_prompt or ""]
    if isinstance(topic, dict):
        for key in ("title", "summary", "text", "topic", "query", "prompt"):
            parts.append(str(topic.get(key) or ""))
        extra = topic.get("extra") or {}
        if isinstance(extra, dict):
            for key in ("image_prompt", "cover_prompt", "word_cover_prompt"):
                parts.append(str(extra.get(key) or ""))
    return "\n".join(parts).lower()


def _contains_any(text: str, phrases: Tuple[str, ...]) -> str:
    low = text.lower()
    for p in phrases:
        if p.lower() in low:
            return p
    return ""


# ---- D-061（负责人 12-04 12:28）：配图提示词按题材类别确定性选择，无类别失败关闭 ----
# 类别只用规则库（content_quality.topic_qualification）的判定：受限类（politics/economy/health/finance）与
# unknown 一律失败关闭；允许类 sports / lifestyle / entertainment 各有一组场景。同一输入永远同一类别与提示词：
#   1. 选择文本 = 标题类字段（稿件标题、稿件摘要、topic 的 title/summary/topic/query）+ 采集原文
#      （topic 的 news.title/news.content、extra 的 title/summary/word），按此固定顺序拼接；
#   2. 类别 = topic_qualification.classify(None, title=标题类字段, body=采集原文)（规则库自身的优先级：
#      受限类先于允许类，允许类按 sports → lifestyle → entertainment 顺序取第一个有命中的）；
#   3. 场景 = 该类别下命中「不同触发词」最多的场景组；平局按下表顺序取靠前者；都不命中取该类别的通用场景。
# 原文只用于选择，绝不进入提示词（提示词全部是代码里的固定句，避免带入人名、店名、地名）。
#: 场景组触发词：除「网球/tennis」「滑雪/雪道/雪上/冬奥/冰雪/ski」沿用 D-061 前已有关键词外，其余全部取自规则库
#: 同类别的词表（topic_qualification._ALLOWED_TERMS）；触发词只决定场景，不决定类别。
# D-068 第 2 项（负责人 12-04 18:03）：只改场景文字，不改类别判定、触发词、排除句、视觉检查与任何门。
#   依据 12-04 运维日跑 5 条 VISION_OFF_TOPIC（5aa07960 马拉松=running；a777e6fe NBA=basketball；
#   8c7d52c2/e602a3ab 短池游泳、9f79042a 斯诺克=sports 通用场景）：原场景强调「空旷/空置/抽象/几何」，
#   画面缺少能被认出的比赛要素，视觉检查拿不准即判否。改为写实可辨的比赛器材与赛场要素（仍不画人物、不画文字）。
PROMPT_RULE_VERSION = "d068-2026-12-04.1"
AI_ILLUST_NO_CATEGORY = "AI_ILLUST_NO_CATEGORY"
AI_ILLUST_CATEGORY_RESTRICTED = "AI_ILLUST_CATEGORY_RESTRICTED"
_CATEGORY_SCENES: Dict[str, Tuple[Tuple[str, Tuple[str, ...], str], ...]] = {
    "sports": (
        ("tennis", ("网球", "tennis"), "一座空旷的室外网球场，绿色球场与球网，现场没有任何人物"),
        ("snow", ("滑雪", "雪道", "雪上", "冬奥", "冰雪", "ski"), "一条空旷的雪山雪道与远山，现场没有任何人物"),
        ("football", ("足球", "中超", "欧冠", "世界杯赛", "进球"), "一只足球放在空旷草地球门前，几何线条勾勒的草坪"),
        ("basketball", ("篮球", "nba", "cba"), "室内篮球比赛场地：橙色篮球正落向挂着白色球网的篮筐，木地板上画着三分线与罚球区，场边观众席灯光明亮，画面中没有人物"),
        ("table_tennis", ("乒乓球", "国乒"), "一张空置的乒乓球台与球拍、小球，简洁几何背景"),
        ("badminton", ("羽毛球",), "一只羽毛球与球拍放在空置的球网旁，简洁几何背景"),
        ("volleyball", ("排球",), "一只排球与空置的球网，简洁几何背景"),
        ("running", ("马拉松", "田径"), "城市马拉松赛道：宽阔的公路上摆着隔离锥桶，远处是终点拱门轮廓，路边补给台上放着一排水杯与一双跑鞋，画面中没有人物"),
        ("swimming", ("游泳比赛",), "标准比赛泳池：蓝色水面上浮着彩色泳道分隔线，池边是一排出发台，台边放着泳镜与泳帽，画面中没有人物"),
    ),
    "lifestyle": (
        ("food", ("美食", "家常菜", "食谱", "探店"), "一张木质餐桌上摆着几样家常菜肴与碗筷，热气与食材的扁平插画，没有任何包装或招牌"),
        ("travel", ("旅游攻略", "出行攻略", "周末去哪"), "远山、小路与云朵组成的抽象风景，旅行背包与地图图标"),
        ("home", ("家居", "收纳", "装修灵感", "手账"), "一间整洁的室内一角：书架、绿植与收纳盒的扁平插画"),
        ("pet", ("宠物护理",), "一只卡通小猫或小狗与宠物用品的扁平插画"),
        ("garden", ("园艺",), "花盆、绿植与园艺工具的扁平插画"),
        ("fashion", ("穿搭",), "衣架上几件无图案的衣物与配饰的平铺插画"),
    ),
    "entertainment": (
        ("film", ("影视", "追剧", "档期", "电影票房", "剧评"), "胶片卷、场记板轮廓与空置座椅的抽象插画"),
        ("music", ("演唱会", "新歌", "音乐节"), "乐器、音符与舞台灯光的抽象插画，舞台上没有任何人物"),
        ("variety", ("综艺",), "彩色舞台布景与灯光的抽象插画，舞台上没有任何人物"),
    ),
}
_CATEGORY_GENERIC_SCENE = {
    "sports": "体育比赛的颁奖与赛场要素：领奖台上摆着金、银、铜三枚奖牌与一座奖杯，旁边是计时秒表与赛场边线，画面中没有人物",
    "lifestyle": "日常生活物件（茶杯、绿植、书本）组成的温馨静物扁平插画",
    "entertainment": "幕布、聚光灯与音符组成的抽象舞台插画，舞台上没有任何人物",
}

_PROMPT_EXCLUSION = (
    "只画通用场景，不要出现任何人物。"
    "显式排除：真实人物、真实运动员、可识别人物面孔、队徽、赛事商标、品牌 logo、店铺招牌、"
    "可辨认的真实地标建筑或新闻现场，以及任何文字、字母或数字。"
    "风格：扁平插画、信息图、抽象符号；非写实、非摄影、非照片。"
    "必须在画面中预留底部区域以便施加「AI生成」显式标识。"
)


@dataclass
class PromptSelection:
    ok: bool
    category: str = ""
    scene_key: str = ""
    scene: str = ""
    prompt: str = ""
    code: str = ""
    reason: str = ""
    hits: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "category": self.category, "scene_key": self.scene_key,
                "code": self.code, "reason": self.reason, "hits": list(self.hits),
                "rule_version": PROMPT_RULE_VERSION}


def _selection_text(topic: Any, title: str, summary: str) -> Tuple[str, str]:
    heads = [title or "", summary or ""]
    body: List[str] = []
    if isinstance(topic, dict):
        for key in ("title", "summary", "topic", "query"):
            heads.append(str(topic.get(key) or ""))
        news = topic.get("news") or {}
        if isinstance(news, dict):
            body.append(str(news.get("title") or ""))
            body.append(str(news.get("content") or ""))
        extra = topic.get("extra") or {}
        if isinstance(extra, dict):
            for key in ("title", "summary", "word"):
                body.append(str(extra.get(key) or ""))
    return "\n".join(h for h in heads if h), "\n".join(b for b in body if b)


def select_prompt(topic: Any, title: str = "", summary: str = "") -> PromptSelection:
    """D-061：按规则库类别确定性地选出场景与提示词；无类别或受限类别失败关闭。"""
    from content_quality import topic_qualification as tq
    head, body = _selection_text(topic, title, summary)
    verdict = tq.classify(None, title=head, body=body)
    cat = verdict.category
    if cat in tq.RESTRICTED:
        return PromptSelection(ok=False, category=cat, code=AI_ILLUST_CATEGORY_RESTRICTED,
                               reason=f"规则库判定为受限类别 {cat}，不出配图，失败关闭（{verdict.reason}）",
                               hits=list(verdict.hits))
    if cat not in _CATEGORY_SCENES:
        return PromptSelection(ok=False, category=cat or tq.CAT_UNKNOWN, code=AI_ILLUST_NO_CATEGORY,
                               reason="规则库无法判定题材类别，没有对应的配图提示词，失败关闭（不再用体育场馆兜底）",
                               hits=list(verdict.hits))
    low = (head + "\n" + body).lower()
    best_key, best_scene, best_n = "", "", 0
    for key, triggers, scene in _CATEGORY_SCENES[cat]:
        n = sum(1 for t in dict.fromkeys(triggers) if t.lower() in low)
        if n > best_n:                       # 严格大于：平局保留表中靠前者
            best_key, best_scene, best_n = key, scene, n
    if not best_key:
        best_key, best_scene = "generic", _CATEGORY_GENERIC_SCENE[cat]
    prompt = ("为新闻评述文章绘制一幅平面信息示意图。"
              f"画面：{best_scene}。\n" + _PROMPT_EXCLUSION)
    return PromptSelection(ok=True, category=cat, scene_key=best_key, scene=best_scene, prompt=prompt,
                           hits=list(verdict.hits))


def build_safe_prompt(topic: Any, title: str = "", summary: str = "") -> str:
    """由代码生成只含通用场景的提示词，不把正文或标题里的人名带进提示词。
    D-061：无对应类别时返回空串（调用方须经 :func:`check_prompt_policy` 失败关闭）。"""
    sel = select_prompt(topic, title, summary)
    return sel.prompt if sel.ok else ""


def check_prompt_policy(
    topic: Any = None,
    title: str = "",
    summary: str = "",
    extra_prompt: str = "",
) -> PolicyVerdict:
    """提示词政策。主题是新闻事件不拒绝；明确要求假现场或真人肖像则拒绝。
    D-061：规则库判不出允许类别时失败关闭（AI_ILLUST_NO_CATEGORY / AI_ILLUST_CATEGORY_RESTRICTED）。"""
    sel = select_prompt(topic, title, summary)
    safe = sel.prompt if sel.ok else ""
    hay = _haystack(topic, title, summary, extra_prompt)
    hit = _contains_any(hay, _PORTRAIT_DEMAND)
    if hit:
        return PolicyVerdict(
            ok=False,
            code=AI_ILLUST_PORTRAIT_REFUSED,
            reason=f"需求含未经授权的真人肖像意图（命中「{hit}」），失败关闭",
            safe_prompt=safe,
        )
    hit = _contains_any(hay, _NEWS_SCENE_DEMAND)
    if hit:
        return PolicyVerdict(
            ok=False,
            code=AI_ILLUST_NEWS_SCENE_REFUSED,
            reason=f"需求含以假乱真的新闻现场图意图（命中「{hit}」），失败关闭",
            safe_prompt=safe,
        )
    if not sel.ok:
        return PolicyVerdict(ok=False, code=sel.code, reason=sel.reason, safe_prompt="")
    return PolicyVerdict(ok=True, safe_prompt=safe)


def _looks_like_camera_photo(data: bytes) -> bool:
    """若带相机 EXIF（Make/Model），视为可能是真实照片，不合格。"""
    try:
        from PIL import Image
        from PIL.ExifTags import TAGS
    except Exception:
        return False
    try:
        img = Image.open(io.BytesIO(data))
        exif = img.getexif() if hasattr(img, "getexif") else None
        if not exif:
            return False
        named = {}
        for k, v in exif.items():
            name = TAGS.get(k, k)
            named[name] = v
        make = str(named.get("Make") or "").strip()
        model = str(named.get("Model") or "").strip()
        return bool(make or model)
    except Exception:
        return False


def _load_cjk_font(size: int):
    from PIL import ImageFont
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
        r"C:\Windows\Fonts\msyh.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            try:
                return ImageFont.truetype(path, size=size, index=0)
            except Exception:
                continue
    return ImageFont.load_default()


def apply_visible_ai_label(data: bytes) -> Tuple[bytes, Dict[str, Any]]:
    """在画面底部施加可被明显感知的「AI生成」标识，并写入简要 PNG 文本说明。

    隐式 AIGC 元数据（平台级 Content Credentials）按既有政策由服务提供者施加，
    本层只做使用者应做的显式标识与来源记录，不伪装成平台隐式标识。
    """
    from PIL import Image, ImageDraw, PngImagePlugin

    img = Image.open(io.BytesIO(data))
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")
    else:
        img = img.convert("RGB")
    w, h = img.size
    if w < 64 or h < 64:
        raise ValueError(f"画面过小（{w}x{h}），无法施加可感知的 AI 标识")
    bar_h = max(36, int(h * 0.10))
    if bar_h >= h * 0.35:
        bar_h = max(36, int(h * 0.12))
    draw = ImageDraw.Draw(img)
    top = h - bar_h
    draw.rectangle((0, top, w, h), fill=_LABEL_BG)
    # 顶部黄线，增强可感知性
    accent_h = max(3, bar_h // 12)
    draw.rectangle((0, top, w, top + accent_h), fill=_LABEL_ACCENT)
    font_size = max(16, int(bar_h * 0.55))
    font = _load_cjk_font(font_size)
    text = VISIBLE_LABEL
    # 若字体渲染不出中文（单字宽度过窄/相同），同时写拉丁文 "AI Generated"
    try:
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    except Exception:
        tw, th = len(text) * font_size, font_size
    # 粗略检测：部分默认字体把汉字画成方框且宽度异常，兜底拉丁文
    probe = Image.new("RGB", (max(tw, 8) + 8, max(th, 8) + 8), _LABEL_BG)
    pd = ImageDraw.Draw(probe)
    pd.text((4, 4), text, font=font, fill=_LABEL_FG)
    # 始终再写一份拉丁，避免无中文字体时标识不可读
    latin = "AI Generated"
    try:
        lb = draw.textbbox((0, 0), latin, font=font)
        lw, lh = lb[2] - lb[0], lb[3] - lb[1]
    except Exception:
        lw, lh = len(latin) * 8, font_size
    # 中文在左，拉丁在右
    pad_x = max(12, w // 40)
    text_y = top + accent_h + max(2, (bar_h - accent_h - th) // 2)
    draw.text((pad_x, text_y), text, font=font, fill=_LABEL_FG)
    draw.text((max(pad_x, w - lw - pad_x), text_y), latin, font=font, fill=_LABEL_FG)

    meta = PngImagePlugin.PngInfo()
    meta.add_text("AI_generated", "true")
    meta.add_text("AI_label", VISIBLE_LABEL)
    meta.add_text("AI_attribution", ATTRIBUTION_TEXT)
    meta.add_text("AI_policy_version", POLICY_VERSION)
    meta.add_text("Description", ATTRIBUTION_TEXT)

    out = io.BytesIO()
    img.save(out, format="PNG", pnginfo=meta)
    info = {
        "width": w,
        "height": h,
        "bar_height": bar_h,
        "bar_top": top,
        "label_text": VISIBLE_LABEL,
        "label_text_latin": latin,
    }
    return out.getvalue(), info


def visible_label_present(data: bytes, *, bar_top: Optional[int] = None) -> bool:
    """自检：底部标识条必须真实画上，不能只在元数据里声称已标注。"""
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return False
    w, h = img.size
    if w < 64 or h < 64:
        return False
    top = bar_top if bar_top is not None else (h - max(36, int(h * 0.10)))
    if top < 0 or top >= h:
        return False
    # 采样标识条中部一行，背景应接近 _LABEL_BG，且黄线应存在
    pixels = list(img.getdata())
    def row_avg(y: int):
        sl = pixels[y * w:(y + 1) * w]
        n = len(sl) or 1
        return tuple(sum(c[i] for c in sl) / n for i in range(3))
    mid = min(h - 1, top + max(8, (h - top) // 2))
    avg = row_avg(mid)
    bg_ok = all(abs(avg[i] - _LABEL_BG[i]) < 40 for i in range(3))
    # 黄线在条顶部
    acc = row_avg(min(h - 1, top + 1))
    accent_ok = acc[0] > 180 and acc[1] > 150 and acc[2] < 80
    return bool(bg_ok and accent_ok)


def _today(timezone: str = "Asia/Shanghai") -> str:
    # 日期用当地日；与 license_policy 判定同一套可注入上海时钟（now_iso）
    return shanghai_today(timezone).isoformat()


def build_license_fields(*, timezone: str, evidence: str) -> Dict[str, Any]:
    """填写 12 列授权台账：自有素材 + 既有可商用许可枚举，不扩展、不放宽词表。

    evidence 由调用方另行作为 import_asset(license_evidence=...) 传入，
    不放进本字典，以免与该位置参数重复。

    license_type 使用词表已有的 ``non_exclusive``（相对 exclusive 只收紧、不扩展词表）。
    rights_status 在 import_asset 时用 ``owned``：这是本系统调用接口生成的原创配图，
    权属说明为「本系统原创AI配图」。若改用 licensed，现有判定会要求第三方授权文件
    路径与哈希；我们没有真实许可文件，不得伪造，也不得为过关改词表或判定。
    owned + non_exclusive 可通过现有 structured_publish_candidate，且不放宽权益状态。
    """
    _ = evidence  # 见上：由调用方作为 license_evidence 传入，不进 12 列 kwargs
    return {
        "rights_holder": "本系统原创AI配图",
        "license_type": "non_exclusive",
        "license_source": "platform_terms",
        "license_valid_from": _today(timezone),
        "license_valid_until": "perpetual",
        "license_territory": "cn",
        "allowed_uses": json.dumps(
            ["editorial", "publish", "commercial", "adapt"],
            ensure_ascii=False,
        ),
        "attribution_required": 1,
        "attribution_text": ATTRIBUTION_TEXT,
        "portrait_rights_status": "none_applicable",
    }


def build_evidence(provenance: Dict[str, Any]) -> str:
    return (
        "本系统原创 AI 配图（自有来源，非转载）。"
        f"模型={provenance.get('model') or '（未记录）'}；"
        f"生成时间={provenance.get('generated_at') or ''}；"
        f"政策版本={POLICY_VERSION}；"
        f"提示词哈希={provenance.get('prompt_sha256') or ''}。"
        "已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"
    )


def append_article_credit(draft: Any) -> bool:
    """署名写入图注（draft.extra）与授权台账，不追加在正文标准末段之后。

    D-051 配图项：检测改用 ``canonical_ai_label_in_body``。正文已有标准末段时
    不在其后追加「配图由AI生成。」。正文尚无标准末段时失败关闭——不改正文、
    不把配图声明当成新的放行路径（闸门仍按显式标识判定拦截）。本函数不再把
    ``ai_label_applied`` 设为 True。返回是否改写了正文（现口径下恒为 False）。
    """
    if draft is None:
        return False
    from content_quality.algorithm_boundary import canonical_ai_label_in_body

    body = str(getattr(draft, "body", "") or "")
    extra = dict(getattr(draft, "extra", None) or {})
    extra["ai_illustration_caption"] = ARTICLE_CREDIT
    extra["ai_illustration_credited"] = True
    if canonical_ai_label_in_body(body):
        draft.extra = extra
        return False
    extra["ai_illustration_credit_skipped"] = "body_missing_canonical_ai_label"
    draft.extra = extra
    return False


def _provenance_complete(prov: Dict[str, Any]) -> bool:
    required = ("model", "generated_at", "prompt", "prompt_sha256",
                "policy_version", "visible_label", "generator")
    return all(str(prov.get(k) or "").strip() for k in required)


class IllustrationService:
    """生成、标识、登记为自有配图。既有素材的授权标记一律不改。"""

    def __init__(self, generator: Optional[ImageGenerator] = None) -> None:
        self.generator: ImageGenerator = generator or NullImageGenerator()

    def ensure_for_topic(
        self,
        media_service: Any,
        topic: Any,
        *,
        draft: Any = None,
        timezone: str = "Asia/Shanghai",
        bind_id: str = "",
        extra_prompt: str = "",
        task_id: str = "",
    ) -> IllustrationOutcome:
        topic = topic or {}
        title = ""
        summary = ""
        if draft is not None:
            title = str(getattr(draft, "title", "") or "")
            summary = str(getattr(draft, "summary", "") or "")
        if not title and isinstance(topic, dict):
            title = str(topic.get("title") or "")
        if not summary and isinstance(topic, dict):
            summary = str(topic.get("summary") or "")

        policy = check_prompt_policy(
            topic, title=title, summary=summary, extra_prompt=extra_prompt,
        )
        prompt_sel = select_prompt(topic, title, summary)
        if not policy.ok:
            return IllustrationOutcome(
                ok=False, code=policy.code, reason=policy.reason,
                provenance=policy.to_dict(),
            )

        # D-052 第 4 项：把预算计数键传给生成器——优先 bind_id，拿不到时用 task_id
        # （再退回 topic 中的 task_id），避免各篇共用「_」键。
        gen_context = {
            "topic": topic, "title": title, "policy_version": POLICY_VERSION,
            "bind_id": str(bind_id or "").strip(),
            "task_id": str(task_id or "").strip() or (
                str(topic.get("task_id") or "").strip()
                if isinstance(topic, dict) else ""),
        }
        # D-052 第 6 项：仅「内容审核拦截」可换固定中性提示词重试 1 次（整篇最多 2 次调用，
        # 仍受生成器单篇/全批预算约束）；其他错误一律不重试。
        attempts: list = []
        prompt_now = policy.safe_prompt
        raw = None
        for attempt in range(1 + MAX_CONTENT_BLOCK_RETRIES):
            ctx_now = dict(gen_context)
            if attempt:
                ctx_now["retry"] = attempt
                ctx_now["retry_reason"] = AI_ILLUST_CONTENT_BLOCKED
            try:
                raw = self.generator.generate(prompt_now, context=ctx_now)
            except Exception as exc:  # noqa: BLE001 — 生成异常即关闭
                return IllustrationOutcome(
                    ok=False,
                    code=AI_ILLUST_GENERATE_FAILED,
                    reason=f"图像生成后端异常，失败关闭：{exc}",
                    provenance={"attempts": list(attempts)} if attempts else {},
                )
            if raw is not None and raw.ok and raw.data:
                break
            attempts.append({
                "attempt": attempt + 1,
                "code": (raw.code if raw and raw.code else AI_ILLUST_GENERATE_FAILED),
                "neutral_prompt": bool(attempt),
                "api_error": dict(getattr(raw, "api_error", None) or {}),
            })
            if raw is None or raw.code != AI_ILLUST_CONTENT_BLOCKED:
                break
            prompt_now = NEUTRAL_RETRY_PROMPT
        if raw is None or not raw.ok or not raw.data:
            return IllustrationOutcome(
                ok=False,
                code=(raw.code if raw and raw.code else AI_ILLUST_GENERATE_FAILED),
                reason=(raw.reason if raw and raw.reason else "图像生成失败，失败关闭"),
                provenance={
                    "api_error": dict(getattr(raw, "api_error", None) or {}),
                    "attempts": list(attempts),
                },
            )
        if _looks_like_camera_photo(raw.data):
            return IllustrationOutcome(
                ok=False,
                code=AI_ILLUST_CAMERA_PHOTO,
                reason="生成结果带有相机 EXIF，疑似真实照片，不合格，失败关闭",
            )

        try:
            labeled, label_info = apply_visible_ai_label(raw.data)
        except Exception as exc:  # noqa: BLE001
            return IllustrationOutcome(
                ok=False,
                code=AI_ILLUST_LABEL_FAILED,
                reason=f"施加 AI 显式标识失败，失败关闭：{exc}",
            )
        if not visible_label_present(labeled, bar_top=label_info.get("bar_top")):
            return IllustrationOutcome(
                ok=False,
                code=AI_ILLUST_LABEL_FAILED,
                reason="AI 显式标识自检未通过（画面上检测不到可感知标识条），失败关闭",
            )

        prompt_used = raw.prompt_used or policy.safe_prompt
        prompt_sha = hashlib.sha256(prompt_used.encode("utf-8")).hexdigest()
        file_sha = hashlib.sha256(labeled).hexdigest()
        generated_at = now_iso(timezone)
        model = str(raw.model or "").strip() or "unspecified"
        # 「unspecified」仍算有记录（模型名字段非空），但调用方应填真实模型名
        generator_name = type(self.generator).__name__
        implicit = str(getattr(raw, "implicit_watermark", "") or "").strip() or "unknown"
        if implicit not in ("true", "false", "unknown"):
            implicit = "unknown"
        provenance = {
            "source": "ai_illustration",
            "generator": generator_name,
            "model": model,
            "generated_at": generated_at,
            "prompt": prompt_used,
            "prompt_sha256": prompt_sha,
            "policy_version": POLICY_VERSION,
            "visible_label": VISIBLE_LABEL,
            "attribution": ATTRIBUTION_TEXT,
            "file_sha256": file_sha,
            "label": label_info,
            "style": "flat_infographic_illustration",
            "not_news_scene": True,
            "not_real_portrait": True,
            "implicit_watermark": implicit,
            # D-061：提示词类别写进来源记录（payload.generation_source；build_evidence 证明格式不变）
            "prompt_category": prompt_sel.category,
            "prompt_scene": prompt_sel.scene_key,
            "prompt_rule_version": PROMPT_RULE_VERSION,
        }
        if attempts:
            # D-052 第 6 项：经中性提示词重试成功的，素材记录保留首次被拦的脱敏原始错误
            provenance["retry_neutral_prompt"] = True
            provenance["api_attempts"] = list(attempts)
        # D-053 第 4 项：写入素材记录 / 授权证据 / 稿件 extra 之前整体脱敏
        provenance = redact_obj(provenance)
        if not _provenance_complete(provenance):
            return IllustrationOutcome(
                ok=False,
                code=AI_ILLUST_PROVENANCE_INCOMPLETE,
                reason="生成来源记录不完整，失败关闭",
                provenance=provenance,
            )

        evidence = build_evidence(provenance)
        license_kw = build_license_fields(timezone=timezone, evidence=evidence)
        trend_id = bind_id or (
            str((topic or {}).get("trend_id") or "").strip() if isinstance(topic, dict) else ""
        )
        source_url = f"ai-illustration://local/{file_sha}"
        payload_extra = {
            "generation_source": provenance,
            "ai_generated": True,
            "ai_label_explicit": True,
            "ai_label_text": VISIBLE_LABEL,
        }
        try:
            result = media_service.import_asset(
                source_url=source_url,
                media_type="image",
                trend_id=trend_id or None,
                rights_status=RIGHTS_OWNED,
                license_evidence=evidence,
                usage_restrictions="必须保留「配图由AI生成」标识；不得作为新闻现场实拍或真人肖像使用",
                source_platform="ai_illustration",
                data=labeled,
                filename=f"ai_illust_{file_sha[:12]}.png",
                content_type="image/png",
                reason="ai_illustration",
                **license_kw,
            )
        except Exception as exc:  # noqa: BLE001
            return IllustrationOutcome(
                ok=False,
                code=AI_ILLUST_IMPORT_FAILED,
                reason=f"登记自有 AI 配图失败，失败关闭：{exc}",
                provenance=provenance,
            )
        record = getattr(result, "record", None)
        if record is None or not getattr(record, "publish_candidate", False):
            return IllustrationOutcome(
                ok=False,
                code=AI_ILLUST_IMPORT_FAILED,
                reason="AI 配图未成为发布候选（登记未通过文件/权益校验），失败关闭",
                provenance=provenance,
                record=record,
            )
        # 结构化授权必须通过，否则不放行（不放宽 license_policy）。
        # 判定失败时必须充分取消该记录的核验资格：import_asset 成功后
        # 记录已是 owned + VERIFIED，publish_candidate 为 True；若不取消，
        # 后续 readiness() 会把它收为候选，优先级逻辑会当已授权素材放行。
        rejected_reason = None
        try:
            from content_quality.license_policy import structured_publish_candidate
            verdict = structured_publish_candidate(
                record, today=shanghai_today(timezone),
            )
            if not verdict.ok:
                rejected_reason = (
                    "AI 配图未通过结构化授权判定，失败关闭："
                    + "; ".join(verdict.reasons[:6])
                )
        except Exception as exc:  # noqa: BLE001
            rejected_reason = redact_secrets(f"结构化授权判定不可用，失败关闭：{exc}")

        if rejected_reason:
            record = self._revoke_verification(
                media_service, record, reason=rejected_reason)
            return IllustrationOutcome(
                ok=False,
                code=AI_ILLUST_LICENSE_REJECTED,
                reason=rejected_reason,
                provenance=provenance,
                record=record,
            )

        # 把来源记录写入 payload：不得碰 reserved 的 license_history 写路径。
        # import_asset 已写入基础 payload；若 registry 提供 update_payload 再用，
        # 没有也不把失败当成放行障碍——来源记录已在 license_evidence 与本 outcome。
        self._try_attach_payload(media_service, record, payload_extra)

        if draft is not None:
            append_article_credit(draft)
            extra = dict(getattr(draft, "extra", None) or {})
            extra["ai_illustration_asset_id"] = record.asset_id
            # D-052 第 4 项：稿件侧来源记录也带提示词原文（模型名、提示词、生成时间齐全）
            extra["ai_illustration_provenance"] = {
                k: provenance[k] for k in (
                    "model", "generated_at", "prompt", "prompt_sha256",
                    "policy_version", "visible_label", "file_sha256",
                )
            }
            draft.extra = extra

        return IllustrationOutcome(
            ok=True,
            asset_id=record.asset_id,
            provenance=provenance,
            record=record,
        )


    @staticmethod
    def _revoke_verification(media_service: Any, record: Any, *, reason: str) -> Any:
        """充分取消该记录的核验资格，不改授权标记。

        取消失败不得把仍为发布候选的记录交还给调用方（否则后续
        ``readiness()`` / 优先级逻辑会把它当已授权素材放行）。
        """
        registry = getattr(media_service, "registry", None)
        asset_id = str(getattr(record, "asset_id", "") or "").strip()
        rights_before = getattr(record, "rights_status", None)
        if registry is None or not asset_id:
            raise RuntimeError(
                "无法取消核验资格：缺少 registry 或 asset_id，失败关闭")
        fn = getattr(registry, "disqualify_verification", None)
        if fn is None:
            raise RuntimeError(
                "无法取消核验资格：登记表不支持 disqualify_verification，失败关闭")
        updated = fn(asset_id, reason=reason)
        if updated is None:
            raise RuntimeError(f"取消核验后读不回：{asset_id}，失败关闭")
        if rights_before is not None and updated.rights_status != rights_before:
            raise RuntimeError("取消核验资格不得改动授权标记，失败关闭")
        if getattr(updated, "publish_candidate", False):
            raise RuntimeError("取消核验资格后记录仍是发布候选，失败关闭")
        if getattr(updated, "verification_status", "") in ("VERIFIED", "DEFERRED"):
            raise RuntimeError("取消核验资格后核验状态仍可发布，失败关闭")
        return updated

    @staticmethod
    def _try_attach_payload(media_service: Any, record: Any, extra: Dict[str, Any]) -> None:
        registry = getattr(media_service, "registry", None)
        if registry is None or record is None:
            return
        try:
            current = dict(getattr(record, "payload", None) or {})
            current.update(extra)
            if hasattr(registry, "update_payload"):
                registry.update_payload(record.asset_id, current)
                record.payload = current
            elif hasattr(registry, "set_payload"):
                registry.set_payload(record.asset_id, current)
                record.payload = current
        except Exception:
            return


__all__ = [
    "ARTICLE_CREDIT",
    "ATTRIBUTION_TEXT",
    "AI_ILLUST_CAMERA_PHOTO",
    "AI_ILLUST_GENERATE_FAILED",
    "AI_ILLUST_IMPORT_FAILED",
    "AI_ILLUST_LABEL_FAILED",
    "AI_ILLUST_LICENSE_REJECTED",
    "AI_ILLUST_MODEL_NOT_ENABLED",
    "AI_ILLUST_NEWS_SCENE_REFUSED",
    "AI_ILLUST_NO_API_KEY",
    "AI_ILLUST_NOT_CONFIGURED",
    "AI_ILLUST_OUTPUT_TOO_SMALL",
    "AI_ILLUST_BUDGET_EXCEEDED",
    "AI_ILLUST_API_ERROR",
    "AI_ILLUST_AUTH_FAILED",
    "AI_ILLUST_CONTENT_BLOCKED",
    "AI_ILLUST_RATE_LIMITED",
    "AI_ILLUST_TIMEOUT_OR_SERVER_ERROR",
    "AI_ILLUST_UNKNOWN_ERROR",
    "MAX_CONTENT_BLOCK_RETRIES",
    "NEUTRAL_RETRY_PROMPT",
    "AI_ILLUST_PORTRAIT_REFUSED",
    "AI_ILLUST_PROVENANCE_INCOMPLETE",
    "AI_ILLUST_UNQUALIFIED",
    "GenerationRaw",
    "IllustrationOutcome",
    "IllustrationService",
    "ImageGenerator",
    "NullImageGenerator",
    "POLICY_VERSION",
    "PolicyVerdict",
    "VISIBLE_LABEL",
    "append_article_credit",
    "apply_visible_ai_label",
    "build_evidence",
    "build_license_fields",
    "build_safe_prompt",
    "select_prompt",
    "PromptSelection",
    "PROMPT_RULE_VERSION",
    "AI_ILLUST_NO_CATEGORY",
    "AI_ILLUST_CATEGORY_RESTRICTED",
    "check_prompt_policy",
    "visible_label_present",
]
