"""本地草稿导出。逐条复用可信复核，导出不占名额、不发布、不修改任务。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .paths import ensure_dir
from .queue import READY, TaskQueue
from .reports.atomic_files import atomic_write_text
from .timeutil import now_iso
from .writer import ARTICLE, MICRO_POST, VIDEO

#: 导出的草稿一律带这个抬头，避免被误当成"已发布"
DRAFT_BANNER = (
    "> **草稿（未发布）** — 本文由本地生成，尚未提交到任何平台。\n"
    "> 仅供本地查看，文件不能作为发布授权。提交前须再次核验当前版本、资质及额度。\n"
)


@dataclass
class DraftExport:
    task_id: str
    content_type: str
    title: str
    path: str
    revision_id: str
    snapshot_sha256: str
    draft_sha256: str
    exported_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {"task_id": self.task_id, "content_type": self.content_type,
                "title": self.title, "path": self.path,
                "revision_id": self.revision_id, "snapshot_sha256": self.snapshot_sha256,
                "draft_sha256": self.draft_sha256, "exported_at": self.exported_at}


def _front_matter(task: Any, payload: Dict[str, Any]) -> List[str]:
    gen = payload.get("generation") or {}
    content = payload.get("content") or {}
    return [
        f"- 任务 ID：`{task.task_id}`",
        f"- 体裁：`{content.get('content_type') or task.content_type or ''}`",
        f"- 来源平台：{task.source or '（未知）'}",
        f"- 来源链接：{task.source_url or '（缺失）'}",
        f"- 热点 ID：{task.trend_id or '（缺失）'}",
        f"- 生成时间：{gen.get('generated_at') or '（缺失）'}",
        f"- 模型：{gen.get('model') or '（缺失）'}｜提示词版本：{gen.get('prompt_version') or '（缺失）'}",
        f"- 任务状态：`{task.status}`（READY = 本地可用，**不等于已发布**）",
        f"- 导出时间：{now_iso()}",
        "",
    ]


def _render_article(content: Dict[str, Any]) -> List[str]:
    lines = [f"# {content.get('title') or '（无标题）'}", ""]
    summary = str(content.get("summary") or "").strip()
    if summary:
        lines += [f"**摘要**：{summary}", ""]
    body = str(content.get("body") or "")
    for para in body.split("\n\n"):
        if para.strip():
            lines += [para.strip(), ""]
    subs = content.get("subheadings") or []
    if subs:
        lines += ["## 小标题与要点", ""]
        for item in subs:
            if not isinstance(item, dict):
                continue
            lines.append(f"### {item.get('heading') or ''}")
            for p in (item.get("points") or []):
                lines.append(f"- {p}")
            lines.append("")
    tags = content.get("tags") or []
    if tags:
        lines += ["标签：" + "、".join(str(t) for t in tags), ""]
    cover = str(content.get("cover_requirement") or "").strip()
    if cover:
        lines += [f"封面要求：{cover}", ""]
    return lines


def _render_micro_post(content: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    opening = str(content.get("opening") or "").strip()
    if opening:
        lines += [opening, ""]
    body = str(content.get("body") or "")
    for para in body.split("\n\n"):
        if para.strip():
            lines += [para.strip(), ""]
    tags = content.get("tags") or []
    if tags:
        lines += ["标签：" + "、".join(str(t) for t in tags), ""]
    return lines


def _render_video(content: Dict[str, Any]) -> List[str]:
    lines = [f"# {content.get('title') or '（无标题）'}", ""]
    caption = str(content.get("caption") or "").strip()
    if caption:
        lines += [f"**发布配文**：{caption}", ""]
    script = str(content.get("script") or "")
    if script:
        lines += ["## 口播/解说脚本", ""]
        for para in script.split("\n\n"):
            if para.strip():
                lines += [para.strip(), ""]
    shots = content.get("shots") or []
    if shots:
        lines += ["## 镜头脚本", "", "| # | 镜头 | 解说 |", "|---|---|---|"]
        for s in shots:
            if not isinstance(s, dict):
                continue
            lines.append(f"| {s.get('index', '')} | {s.get('shot', '')} | "
                         f"{s.get('narration', '')} |")
        lines.append("")
    subs = content.get("subtitles") or []
    if subs:
        lines += ["## 字幕", ""] + [f"{i + 1}. {s}" for i, s in enumerate(subs)] + [""]
    reqs = content.get("material_requirements") or []
    if reqs:
        lines += ["## 所需素材", ""] + [f"- {r}" for r in reqs] + [""]
    return lines


_RENDERERS = {
    ARTICLE: _render_article,
    MICRO_POST: _render_micro_post,
    VIDEO: _render_video,
}


def render_draft(task: Any) -> str:
    """只负责排版，不作放行判断。"""
    payload = getattr(task, "payload", None) or {}
    content = payload.get("content") or {}
    content_type = str(content.get("content_type") or task.content_type or "")
    renderer = _RENDERERS.get(content_type, _render_micro_post)

    lines = ["# 本地草稿", "", DRAFT_BANNER, ""]
    lines += _front_matter(task, payload)
    lines += ["---", ""]
    lines += renderer(content)

    readiness = payload.get("media_readiness") or {}
    if readiness:
        blocked = readiness.get("blocked") or []
        if blocked:
            lines += ["## 素材与授权提示", "",
                      "以下素材**未获授权**，不得随文发布（仅记录来源）：", ""]
            for b in blocked:
                lines.append(f"- `{str(b.get('asset_id'))[:8]}` "
                             f"rights={b.get('rights_status')}：{b.get('reason') or ''}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def export_ready_drafts(
    queue: TaskQueue,
    out_dir: str | Path,
    *,
    content_types: Optional[Sequence[str]] = None,
    limit: int = 50,
    task_id: Optional[str] = None,
    gate: Any,
) -> Dict[str, Any]:
    """导出所有 READY 任务为草稿文件，返回清单。

    **不修改任何任务状态**，也不写 `payload.publish`——导出不等于发布。
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be positive")
    if gate is None or gate.task_queue is not queue:
        raise ValueError("export requires the queue's release gate")
    wanted = set(content_types or _RENDERERS)
    if not wanted.issubset(_RENDERERS):
        raise ValueError("unsupported draft type")
    # Separate each invocation so a refused re-export cannot expose a stale file
    # in the current batch. Count actual exports, not rejected candidates.
    out = Path(tempfile.mkdtemp(prefix="batch-", dir=ensure_dir(Path(out_dir))))
    exported: List[DraftExport] = []
    skipped: List[Dict[str, str]] = []
    offset = 0
    while len(exported) < limit:
        tasks = queue.list_tasks(status=READY, limit=100, offset=offset)
        if not tasks:
            break
        offset += len(tasks)
        for task in tasks:
            if len(exported) >= limit:
                break
            tid = task.task_id
            if task_id is not None and tid != task_id:
                continue
            content = task.payload.get("content")
            ctype = task.content_type
            if (not isinstance(content, dict) or ctype not in wanted
                    or content.get("content_type") != ctype):
                skipped.append({"task_id": tid, "reason": "体裁不匹配或内容缺失"})
                continue
            revision = queue.get_content_revision(tid)
            result = gate.check_by_task_id(tid)
            if result.trusted is not True or result.ok is not True or result.content_id != tid:
                reason = ", ".join(result.failed_check_names()) or "REVIEW_NOT_VERIFIED"
                skipped.append({"task_id": tid, "reason": reason})
                continue
            current = queue.get_task(tid)
            if (not revision or not current or current.to_dict() != task.to_dict()
                    or queue.get_content_revision(tid) != revision):
                skipped.append({"task_id": tid, "reason": "TASK_CHANGED"})
                continue
            stem = hashlib.sha256(tid.encode()).hexdigest()[:24]
            path = out / f"{ctype}-{stem}.md"
            rendered = render_draft(current)
            atomic_write_text(path, rendered)
            exported.append(DraftExport(task_id=tid, content_type=ctype,
                                        title=str(current.title or ""), path=str(path),
                                        revision_id=revision.revision_id,
                                        snapshot_sha256=revision.snapshot_sha256,
                                        draft_sha256=hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
                                        exported_at=now_iso()))
        if len(tasks) < 100:
            break

    index = [
        "# 本地草稿清单",
        "",
        f"- 导出时间：{now_iso()}",
        f"- 输出目录：`{out}`",
        f"- 条数：{len(exported)}",
        "- **本批仅供查看，未执行发布，也未占用发布名额。**",
        "",
    ]
    if exported:
        index += ["| 体裁 | 任务 | 标题 | 文件 |", "|---|---|---|---|"]
        for item in exported:
            index.append(f"| {item.content_type} | `{item.task_id[:8]}` | "
                         f"{item.title} | `{Path(item.path).name}` |")
    else:
        index.append("（当前没有可导出的 READY 任务）")
    if skipped:
        index += ["", "## 已跳过", ""] + [
            f"- `{s['task_id'][:8]}`：{s['reason']}" for s in skipped
        ]
    index_path = out / "index.md"
    atomic_write_text(index_path, "\n".join(index) + "\n")

    # Persist the local handoff identity for subsequent manual work accounting.
    # A digest is not proof of platform receipt, nor permission to publish.
    manifest_path = None
    if exported:
        manifest_path = out / "draft-manifest.json"
        items = []
        for item in exported:
            entry = item.to_dict()
            entry["file_name"] = Path(entry.pop("path")).name
            items.append(entry)
        manifest = {"schema": "draft-export-v1", "count": len(items),
                    "items": items, "real_publish_executed": False}
        atomic_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    return {
        "out_dir": str(out),
        "count": len(exported),
        "items": [e.to_dict() for e in exported],
        "skipped": skipped,
        "index": str(index_path),
        "manifest": str(manifest_path) if manifest_path else None,
        "real_publish_executed": False,
    }


__all__ = ["DraftExport", "render_draft", "export_ready_drafts", "DRAFT_BANNER"]
