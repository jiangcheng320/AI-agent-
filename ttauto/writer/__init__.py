"""文案生成模块。

包含三部分：
    * :class:`ContentDraft` —— 统一的结构化输出契约（三类内容共用）；
    * :class:`TemplateWriter` —— 确定性模板生成，**明确标注非 AI**，
      且 :mod:`ttauto.validator` 会以 ``PLACEHOLDER_CONTENT`` 拦截其进入发布；
    * :class:`LLMWriter` / :class:`ContentGenerationService` —— 真实模型生成路径，
      见 :mod:`ttauto.writer.service` 与 :mod:`ttauto.writer.model_client`。
"""
from __future__ import annotations

import abc
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

ARTICLE = "article"
MICRO_POST = "micro_post"
VIDEO = "video"
CONTENT_TYPES = (ARTICLE, MICRO_POST, VIDEO)

#: D-069（负责人 12-04 23:15）：article 体裁下的输出格式。默认 article；weitoutiao = 无标题短图文
#: （300–800 字、2–4 段、首句事实导语、1 张图、末段「本文由AI生成。」）。内容类型仍是 article，
#: 所以素材/配图/C2/C3/复审/revise/时效/去重/视觉/license/封签闸门全部照常执行。
FORMAT_ARTICLE = "article"
FORMAT_WEITOUTIAO = "weitoutiao"
OUTPUT_FORMATS = (FORMAT_ARTICLE, FORMAT_WEITOUTIAO)

CONTENT_TYPE_LABELS = {
    ARTICLE: "今日头条文章",
    MICRO_POST: "今日头条微头条",
    VIDEO: "今日头条视频",
}


class WriterError(Exception):
    """文案生成错误。"""


class WriterNotConfigured(WriterError):
    """未配置可用的生成模型。"""


class DraftValidationError(WriterError):
    """模型返回的结构不满足契约。"""


@dataclass
class ContentDraft:
    """统一文案草稿。"""

    content_type: str
    title: str
    body: str
    summary: str = ""
    tags: List[str] = field(default_factory=list)
    video_caption: str = ""
    generated_by: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    # ---- 阶段 3 扩展字段 ----
    opening: str = ""                              # 微头条开头句
    subheadings: List[Dict[str, Any]] = field(default_factory=list)   # 文章小标题
    facts: List[Dict[str, Any]] = field(default_factory=list)         # 可核验事实依据
    shots: List[Dict[str, Any]] = field(default_factory=list)         # 镜头对应建议
    subtitles: List[str] = field(default_factory=list)                # 字幕文本
    material_requirements: List[str] = field(default_factory=list)    # 素材需求
    cover_requirement: str = ""                    # 封面需求
    source_url: str = ""                           # 来源链接

    def text_for_review(self) -> str:
        """用于质量 / 事实 / 重复检查的聚合文本。

        必须覆盖**所有会被受众看到/听到的内容**：正文、标题、小标题、事实依据、
        字幕，以及视频的镜头解说词（``shots[].narration``，即口播文本）与画面建议
        （``shots[].shot``）。V4.1.1 修复：原实现遗漏 ``shots``，导致视频口播文本
        逃逸政策/事实/原创性审核 —— 这是"体裁继承新闻风险"的漏洞。
        """
        parts = [self.title, self.opening, self.summary, self.body,
                 self.video_caption, " ".join(self.tags)]
        for sh in self.subheadings:
            parts.append(str(sh.get("heading") or ""))
            pts = sh.get("points")
            if isinstance(pts, list):
                parts.extend(str(p) for p in pts)
        for f in self.facts:
            parts.append(str(f.get("claim") or ""))
            parts.append(str(f.get("evidence") or ""))
        for sh in self.shots:
            if isinstance(sh, dict):
                parts.append(str(sh.get("shot") or ""))
                parts.append(str(sh.get("narration") or ""))
            else:
                parts.append(str(sh))
        parts.extend(self.subtitles)
        return "\n".join(p for p in parts if p)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content_type": self.content_type,
            "title": self.title,
            "body": self.body,
            "summary": self.summary,
            "tags": list(self.tags),
            "video_caption": self.video_caption,
            "generated_by": self.generated_by,
            "opening": self.opening,
            "subheadings": list(self.subheadings),
            "facts": list(self.facts),
            "shots": list(self.shots),
            "subtitles": list(self.subtitles),
            "material_requirements": list(self.material_requirements),
            "cover_requirement": self.cover_requirement,
            "source_url": self.source_url,
            "extra": dict(self.extra),
        }


class BaseWriter(abc.ABC):
    name: str = "base"
    is_ai: bool = False

    @abc.abstractmethod
    def write(self, hotspot: Dict[str, Any], content_type: str) -> ContentDraft:
        """基于热点内容生成一份文案草稿。"""


class TemplateWriter(BaseWriter):
    """模板生成器（非 AI，仅用于流程验证）。"""

    name = "template"
    is_ai = False

    def write(self, hotspot: Dict[str, Any], content_type: str) -> ContentDraft:
        if content_type not in CONTENT_TYPES:
            raise WriterError(f"未知内容类型：{content_type}")
        title = str(hotspot.get("title") or "").strip()
        if not title:
            raise WriterError("热点标题为空，无法生成文案")
        source = hotspot.get("source") or "未知来源"
        hot_value = hotspot.get("hot_value")
        source_url = hotspot.get("source_url") or ""

        tag_seed = title.replace(" ", "")
        tags = [f"#{tag_seed[:12]}", "#热点"]

        if content_type == ARTICLE:
            body = (
                f"{title}\n\n"
                f"【热点背景】该话题来自 {source} 热榜"
                + (f"，热度值 {hot_value}" if hot_value is not None else "")
                + f"。\n\n【核心信息】围绕“{title}”这一话题，可展开事件经过、相关数据与影响面。\n\n"
                f"【来源】{source_url}\n\n"
                "（说明：本段为模板占位内容，需由 AI 生成正式稿件后方可发布。）"
            )
            summary = f"{title}——来源 {source} 的热点话题。"
            return ContentDraft(ARTICLE, title, body, summary, tags, "", "template:non-ai",
                                {"source_url": source_url, "placeholder": True},
                                source_url=source_url)

        if content_type == MICRO_POST:
            body = f"{title}。来源：{source}。本文为模板占位内容，待 AI 生成后替换。"
            return ContentDraft(MICRO_POST, title, body, title, tags, "", "template:non-ai",
                                {"source_url": source_url, "placeholder": True},
                                opening=title, source_url=source_url)

        caption = f"{title} #热点"
        body = f"视频文案占位：{title}（来源：{source}）。"
        return ContentDraft(VIDEO, title, body, title, tags, caption, "template:non-ai",
                            {"source_url": source_url, "placeholder": True},
                            source_url=source_url)


class LLMWriter(BaseWriter):
    """AI 文案生成器（基于 :class:`~ttauto.writer.model_client.BaseModelClient`）。

    推荐直接用 :class:`~ttauto.writer.service.ContentGenerationService`
    （它会附带结构化校验与元数据记录）。本类保留为轻量封装。
    """

    name = "llm"
    is_ai = True

    def __init__(
        self,
        client: Optional[Any] = None,
        complete: Optional[Callable[[str], str]] = None,
    ) -> None:
        self._client = client
        self._complete = complete

    @property
    def available(self) -> bool:
        if self._client is not None:
            return True
        return self._complete is not None

    def build_prompt(self, hotspot: Dict[str, Any], content_type: str) -> str:
        return (
            "你是今日头条内容编辑。请基于以下热点事实撰写内容，不得编造事实。\n"
            f"内容类型：{CONTENT_TYPE_LABELS.get(content_type, content_type)}\n"
            f"热点标题：{hotspot.get('title')}\n"
            f"来源：{hotspot.get('source')} {hotspot.get('source_url')}\n"
            f"热度：{hotspot.get('hot_value')}\n"
            "输出 JSON：{title, body, summary, tags, video_caption}"
        )

    def write(self, hotspot: Dict[str, Any], content_type: str) -> ContentDraft:
        if not self.available:
            raise WriterNotConfigured(
                "未注入模型客户端或 complete 函数（需要接入实际模型后才能生成 AI 文案）"
            )
        prompt = self.build_prompt(hotspot, content_type)

        if self._client is not None:
            result = self._client.chat(
                "你是严谨的中文内容编辑，只输出 JSON。", prompt, json_mode=True
            )
            raw = result.text
        else:
            raw = self._complete(prompt)  # type: ignore[misc]

        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise DraftValidationError(f"模型返回不是合法 JSON：{str(raw)[:200]!r}") from exc
        if not isinstance(data, dict):
            raise DraftValidationError("模型返回的 JSON 顶层必须是对象")
        return ContentDraft(
            content_type=content_type,
            title=str(data.get("title") or hotspot.get("title") or ""),
            body=str(data.get("body") or ""),
            summary=str(data.get("summary") or ""),
            tags=list(data.get("tags") or []),
            video_caption=str(data.get("video_caption") or ""),
            generated_by="llm",
        )


from .model_client import (  # noqa: E402
    BaseModelClient,
    ModelError,
    build_model_client,
)

__all__ = [
    "ARTICLE", "MICRO_POST", "VIDEO", "CONTENT_TYPES", "CONTENT_TYPE_LABELS",
    "FORMAT_ARTICLE", "FORMAT_WEITOUTIAO", "OUTPUT_FORMATS",
    "ContentDraft", "BaseWriter", "TemplateWriter", "LLMWriter",
    "WriterError", "WriterNotConfigured", "DraftValidationError",
    "BaseModelClient", "ModelError", "build_model_client",
]
