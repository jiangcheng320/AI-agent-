"""D-069（负责人 12-04 23:15）：成稿导出目录 ``out/<date>/<seq>/``。

- article：title.txt、body.txt、cover.png、manifest.json（与运维现行导出同口径）；
- weitoutiao：body.txt、cover.png、manifest.json（**不写 title.txt**），manifest.format=weitoutiao。

导出只是把已过闸的成稿落盘，**不替代任何闸门**；以下任一情况拒绝导出（失败关闭，不写任何文件）：
闸门结果缺失或不是 ok；正文不以「本文由AI生成。」收尾；没有已登记的配图文件；目标目录已存在且非空；
article 缺标题；weitoutiao 正文字数不在 300–800。
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Dict, Optional, Union

from ..timeutil import now_iso

AI_LABEL = "本文由AI生成。"
WTT_BODY_MIN = 300
WTT_BODY_MAX = 800


class BundleRefused(RuntimeError):
    """导出被拒绝（失败关闭）。"""


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def output_format_of(content: Dict[str, Any]) -> str:
    extra = (content or {}).get("extra") or {}
    fmt = str(extra.get("output_format") or "article") if isinstance(extra, dict) else "article"
    return fmt


def export_bundle(out_root: Union[str, Path], date: str, seq: Union[int, str], *,
                  task_id: str, content: Dict[str, Any], gate: Optional[Dict[str, Any]],
                  image_path: Union[str, Path, None], asset_id: str = "",
                  source: str = "", source_url: str = "", status: str = "",
                  timezone: str = "Asia/Shanghai") -> Dict[str, Any]:
    fmt = output_format_of(content)
    if fmt not in ("article", "weitoutiao"):
        raise BundleRefused(f"未知输出格式 {fmt!r}")
    if not isinstance(gate, dict) or gate.get("ok") is not True:
        raise BundleRefused("闸门结果缺失或未通过，拒绝导出")
    body = str((content or {}).get("body") or "")
    if not body.rstrip().endswith(AI_LABEL):
        raise BundleRefused(f"正文未以 {AI_LABEL!r} 收尾，拒绝导出")
    title = str((content or {}).get("title") or "").strip()
    if fmt == "article" and not title:
        raise BundleRefused("article 缺标题，拒绝导出")
    if fmt == "weitoutiao" and not (WTT_BODY_MIN <= len(body) <= WTT_BODY_MAX):
        raise BundleRefused(f"weitoutiao 正文 {len(body)} 字，不在 {WTT_BODY_MIN}–{WTT_BODY_MAX}，拒绝导出")
    src = Path(image_path) if image_path else None
    if src is None or not src.is_file():
        raise BundleRefused("没有已登记的配图文件，拒绝导出")
    seq_s = f"{int(seq):02d}" if str(seq).isdigit() else str(seq)
    dest = Path(out_root) / str(date) / seq_s
    if dest.exists() and any(dest.iterdir()):
        raise BundleRefused(f"目标目录已存在且非空：{dest}")
    dest.mkdir(parents=True, exist_ok=True)

    files: Dict[str, Any] = {}
    if fmt == "article":
        (dest / "title.txt").write_text(title + "\n", encoding="utf-8")
        files["title.txt"] = _sha_file(dest / "title.txt")
    (dest / "body.txt").write_text(body if body.endswith("\n") else body + "\n", encoding="utf-8")
    files["body.txt"] = _sha_file(dest / "body.txt")
    shutil.copy2(src, dest / "cover.png")
    files["cover.png"] = _sha_file(dest / "cover.png")
    files["body_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()

    manifest: Dict[str, Any] = {
        "task_id": task_id,
        "format": fmt,
        "char_count": len(body),
        "body_chars": len(body),
        "status": status,
        "sources": [{"kind": "news", "source": source, "source_url": source_url}],
        "image": {"asset_id": asset_id, "registered_image": str(src),
                  "registered_image_sha256": _sha_file(src)},
        "files": files,
        "gate": {
            "ok": True,
            "content_sha256": gate.get("content_sha256"),
            "review_version": gate.get("review_version"),
            "reasons": list(gate.get("reasons") or []),
        },
        "exported_at": now_iso(timezone),
    }
    if fmt == "article":
        manifest["title"] = title
    else:
        manifest["lead"] = title
    (dest / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["dir"] = str(dest)
    return manifest


__all__ = ["BundleRefused", "export_bundle", "output_format_of", "AI_LABEL"]
