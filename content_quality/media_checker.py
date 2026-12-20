"""§9（技术面）素材质量审核：图片清晰度、视频完整性、字幕/封面一致性。

**能力边界必须如实标注**，不许"看起来检查过了"：

| 检查项 | 本模块能不能做 | 做法 |
|---|---|---|
| 文件是否存在、能否解码 | ✅ | ``ttauto.media.verify_file`` |
| 分辨率 / 时长 / 编码 | ✅（音频/视频需 FFmpeg） | PIL + ``ffmpeg.probe_video`` |
| 重复素材（同一文件复用） | ✅ | sha256 |
| 视频黑帧 / 卡帧 / 音画同步 | ❌ 需抽帧分析 | 产出 ``NOT_VERIFIED``，**不假装通过** |
| 画面与正文是否一致 | ❌ 需视觉理解 | 产出 ``NOT_VERIFIED`` |
| 人脸/隐私/水印识别 | ❌ 需视觉模型 | 产出 ``NOT_VERIFIED`` |
| 字幕与口播是否一致 | ⚠️ 只能做文本对齐 | 由 structure_checker 做文本比对 |

``NOT_VERIFIED`` 的严重级是 **MAJOR**：它不直接否决，但会把内容推到
``NEEDS_HUMAN``（需要人工看图/看片）。这正是"不知道就不放行"的落地方式。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .config import ReviewConfig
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

CHECKER = "media_checker"

_IMAGE_KINDS = ("image",)
_VIDEO_KINDS = ("video",)
_AUDIO_KINDS = ("audio", "music")


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence, suggestion=suggestion,
                   basis=basis, checker=CHECKER)


@dataclass
class AssetVerdict:
    asset_id: str
    media_type: str
    present: bool
    verified_status: str
    technical_ok: bool
    detail: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "media_type": self.media_type,
            "present": self.present,
            "verified_status": self.verified_status,
            "technical_ok": self.technical_ok,
            "detail": self.detail,
        }


def _image_size(path: Path) -> Optional[tuple]:
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:
        return None


def _probe_video(path: Path, cfg: ReviewConfig) -> Dict[str, Any]:
    out: Dict[str, Any] = {"probed": False}
    try:
        from ttauto.media import ffmpeg as ff
        cap = ff.detect("")
        if not cap.can_probe_video:
            out["reason"] = f"FFmpeg 不可用：{cap.error or '未探测到'}"
            return out
        res = ff.probe_video(path, ffmpeg_path=cap.ffmpeg_path)
        out.update({
            "probed": True,
            "ok": bool(getattr(res, "ok", False)),
            "duration_seconds": float(getattr(res, "duration_seconds", 0) or 0),
            "width": int(getattr(res, "width", 0) or 0),
            "height": int(getattr(res, "height", 0) or 0),
            "video_codec": str(getattr(res, "video_codec", "") or ""),
            "has_video_stream": bool(getattr(res, "has_video_stream", False)),
            "error": str(getattr(res, "error", "") or ""),
        })
    except Exception as exc:               # 探测失败 = 未知，不是通过
        out["reason"] = f"{type(exc).__name__}: {exc}"
    return out


def _probe_audio(path: Path, cfg: ReviewConfig) -> Dict[str, Any]:
    """音频（配音/背景音乐）探测。V4.0 新增：真实解析时长与编码。"""
    out: Dict[str, Any] = {"probed": False}
    try:
        from ttauto.media import ffmpeg as ff
        cap = ff.detect("")
        if not cap.can_probe_video:
            out["reason"] = f"FFmpeg 不可用：{cap.error or '未探测到'}"
            return out
        res = ff.probe_audio(path, ffmpeg_path=cap.ffmpeg_path)
        out.update({
            "probed": True,
            "ok": bool(getattr(res, "ok", False)),
            "duration_seconds": float(getattr(res, "duration_seconds", 0) or 0),
            "audio_codec": str(getattr(res, "audio_codec", "") or ""),
            "has_audio_stream": bool(getattr(res, "has_audio_stream", False)),
            "error": str(getattr(res, "errors", [""])[0] if getattr(res, "errors", None) else ""),
        })
    except Exception as exc:               # 探测失败 = 未知，不是通过
        out["reason"] = f"{type(exc).__name__}: {exc}"
    return out


def _scan_video(path: Path, cfg: ReviewConfig) -> Dict[str, Any]:
    """黑屏 / 静帧扫描（V3.3.1）。

    为什么值得单独做：V3.3 报告把 ``video_black_frame`` 与 ``video_freeze``
    列进"本环境不具备，未执行"——**这是错的**。``blackdetect`` / ``freezedetect``
    是 FFmpeg 自带滤镜，本机 FFmpeg 7.1 完全支持（实测 ``black.mp4`` 检出全程
    2.97s 全黑、``static.mp4`` 检出 freeze、干净视频两项都不误报）。

    代码没写，不等于做不到。这一项从"能力缺口"降级为"已实现"。
    """
    out: Dict[str, Any] = {"ran": False}
    try:
        from ttauto.media import ffmpeg as ff
        cap = ff.detect("")
        if not cap.available or not cap.ffmpeg_path:
            out["error"] = f"FFmpeg 不可用：{cap.error or '未探测到'}"
            return out
        res = ff.scan_video_quality(path, ffmpeg_path=cap.ffmpeg_path)
        out.update(getattr(res, "to_dict", lambda: {})() or {})
        out["ran"] = bool(getattr(res, "ran", False))
    except Exception as exc:               # 扫描失败 = 未核验，不是通过
        out["ran"] = False
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None) -> CheckResult:
    cfg = config or ctx.config or ReviewConfig()
    assets = list(ctx.assets or [])
    # D-059 第 2 项：调用方（cq review / 晋级 / 修订）按 supersede.select_assets 核对稿件当前引用的素材，
    # 有问题（引用了 superseded 或找不到的素材）时放在 ctx.extra 里；这里一律记 BLOCKING，不随体裁降级。
    ref_problems = [str(x) for x in
                    ((getattr(ctx, "extra", None) or {}).get("media_reference_problems") or [])]

    # 不需要素材的体裁且确实没有素材 → 不适用
    if not ctx.media_required and not assets and not ref_problems:
        return CheckResult(
            checker=CHECKER, status=CHECK_NOT_APPLICABLE,
            data={"reason": f"{ctx.content_type} 不要求素材，且未登记素材"})

    findings: List[Finding] = []
    pending: List[Finding] = []
    minors: List[Finding] = []
    verdicts: List[AssetVerdict] = []
    #: 视频黑屏/静帧扫描的执行统计：只有**每条视频都真的扫过**，
    #: 才允许把这两项从"未执行"清单里摘掉（V3.3.1）。
    video_scan_total = 0
    video_scan_done = 0

    images = [a for a in assets if str(getattr(a, "media_type", "")) in _IMAGE_KINDS]
    videos = [a for a in assets if str(getattr(a, "media_type", "")) in _VIDEO_KINDS]
    audios = [a for a in assets if str(getattr(a, "media_type", "")) in _AUDIO_KINDS]

    need_image = ctx.requires_image or (ctx.media_required
                                        and getattr(cfg, "require_image_for_article", True)
                                        and ctx.content_type == "article")
    need_video = ctx.requires_video or (ctx.media_required
                                        and ctx.content_type == "video")

    # ---- 体裁层面的"有没有素材" ----
    if ctx.media_required and need_image and not images:
        findings.append(_finding(
            "MEDIA_IMAGE_MISSING", f"{ctx.content_type} 必须有图片素材，但一条都没登记",
            severity=SEVERITY_BLOCKING, location="assets", evidence="",
            suggestion="补充有授权证明的图片素材",
            basis="§9：article 必须有 VERIFIED 图片"))
    if ctx.media_required and need_video and not videos:
        findings.append(_finding(
            "MEDIA_VIDEO_MISSING", "video 必须有视频素材，但一条都没登记",
            severity=SEVERITY_BLOCKING, location="assets", evidence="",
            suggestion="补充有授权证明的视频素材",
            basis="§9：video 必须有 VERIFIED 视频"))

    if ctx.media_required and not assets:
        findings.append(_finding(
            "MEDIA_REQUIRED_MISSING",
            f"{ctx.content_type} 必须有素材，但该任务没有 trend_id 或未登记任何素材",
            severity=SEVERITY_BLOCKING, location="assets", evidence="",
            suggestion="补齐素材登记（不得因为缺 trend_id 就跳过素材审核）",
            basis="§9 末段：不得因为缺少 trend_id 而跳过检查"))

    # ---- 逐个素材做技术核验 ----
    usable = 0
    seen_sha: Dict[str, str] = {}
    for a in assets:
        aid = str(getattr(a, "asset_id", ""))
        mtype = str(getattr(a, "media_type", ""))
        local = getattr(a, "local_path", None)
        present = bool(local) and Path(str(local)).is_file()
        detail: Dict[str, Any] = {
            "source_url": str(getattr(a, "source_url", "")),
            "download_status": str(getattr(a, "download_status", "")),
            "rights_status": str(getattr(a, "rights_status", "")),
            "verification_status": str(getattr(a, "verification_status", "")),
            "sha256": str(getattr(a, "sha256", "") or ""),
        }
        ok = False

        if not present:
            # 只登记了链接、没下载文件 → 无法做技术核验
            pending.append(_finding(
                "MEDIA_NOT_DOWNLOADED",
                f"素材 {aid[:8]} 只有来源链接，没有本地文件，无法核验清晰度与完整性",
                severity=SEVERITY_MAJOR, location=f"asset:{aid[:8]}",
                evidence=detail["source_url"][:100],
                suggestion="下载到本地并完成校验，或由人工确认可用",
                basis="§9：素材必须可核验"))
            verdicts.append(AssetVerdict(aid, mtype, False, detail["verification_status"],
                                         False, detail))
            continue

        path = Path(str(local))
        try:
            from ttauto.media.verify import verify_file
            res = verify_file(path, declared_kind=mtype,
                              max_size_mb=int(cfg.genre_limits and 50 or 50))
            detail["verify"] = res.to_dict()
            ok = bool(res.ok) and res.status in ("VERIFIED", "DEFERRED")
            if not ok:
                findings.append(_finding(
                    "MEDIA_FILE_INVALID",
                    f"素材 {aid[:8]} 文件校验未通过：{'；'.join(res.errors[:2]) or res.status}",
                    severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                    evidence=path.name,
                    suggestion="更换素材文件",
                    basis="§9：素材必须完整、可解码"))
        except Exception as exc:
            pending.append(_finding(
                "MEDIA_VERIFY_ERROR", f"素材 {aid[:8]} 校验异常：{type(exc).__name__}: {exc}",
                severity=SEVERITY_MAJOR, location=f"asset:{aid[:8]}", evidence="",
                suggestion="修复校验链路后重试",
                basis="§15：校验失败默认不通过"))

        # 图片：分辨率与可解码
        if mtype in _IMAGE_KINDS:
            size = _image_size(path)
            detail["image_size"] = list(size) if size else None
            if size is None:
                findings.append(_finding(
                    "MEDIA_IMAGE_UNDECODABLE", f"图片 {aid[:8]} 无法解码",
                    severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                    evidence=path.name, suggestion="换一张可正常打开的图",
                    basis="§9：图片必须清晰可用"))
            else:
                w, h = size
                if w < cfg.image_min_width or h < cfg.image_min_height:
                    findings.append(_finding(
                        "MEDIA_IMAGE_LOW_RESOLUTION",
                        f"图片 {aid[:8]} 分辨率 {w}x{h}，低于 {cfg.image_min_width}x{cfg.image_min_height}",
                        severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                        evidence=f"{w}x{h}", suggestion="换用更高分辨率原图",
                        basis="§9：图片清晰度"))

        # 视频：时长/分辨率/编码
        if mtype in _VIDEO_KINDS:
            probe = _probe_video(path, cfg)
            detail["probe"] = probe
            if not probe.get("probed"):
                pending.append(_finding(
                    "MEDIA_VIDEO_NOT_PROBED",
                    f"视频 {aid[:8]} 未完成探测（{probe.get('reason') or '未知原因'}），"
                    "时长/分辨率/编码未核实",
                    severity=SEVERITY_MAJOR, location=f"asset:{aid[:8]}", evidence="",
                    suggestion="安装 FFmpeg 后重跑，或人工确认参数",
                    basis="§15：无法核验即不通过"))
            else:
                dur = float(probe.get("duration_seconds") or 0)
                w = int(probe.get("width") or 0)
                h = int(probe.get("height") or 0)
                if dur < cfg.video_min_seconds:
                    findings.append(_finding(
                        "MEDIA_VIDEO_TOO_SHORT",
                        f"视频 {aid[:8]} 时长 {dur:.1f}s，低于 {cfg.video_min_seconds}s",
                        severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                        evidence=f"{dur}s", suggestion="换用更完整的视频",
                        basis="§9：视频完整性"))
                if dur > cfg.video_max_seconds:
                    minors.append(_finding(
                        "MEDIA_VIDEO_TOO_LONG",
                        f"视频 {aid[:8]} 时长 {dur:.0f}s，超过 {cfg.video_max_seconds:.0f}s",
                        severity=SEVERITY_MINOR, location=f"asset:{aid[:8]}",
                        evidence=f"{dur}s", suggestion="剪辑缩短",
                        basis="§9：视频时长"))
                if w and h and (w < cfg.video_min_width or h < cfg.video_min_height):
                    findings.append(_finding(
                        "MEDIA_VIDEO_LOW_RESOLUTION",
                        f"视频 {aid[:8]} 分辨率 {w}x{h}，低于 "
                        f"{cfg.video_min_width}x{cfg.video_min_height}",
                        severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                        evidence=f"{w}x{h}", suggestion="换用高清源",
                        basis="§9：视频清晰度"))
                if not probe.get("has_video_stream"):
                    findings.append(_finding(
                        "MEDIA_VIDEO_NO_STREAM", f"视频 {aid[:8]} 不含视频流",
                        severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                        evidence=str(probe.get("error") or ""),
                        suggestion="换一个真正的视频文件",
                        basis="§9：视频完整性"))

                # 黑屏 / 静帧：真的解码抽帧去做，不再声称"本环境不具备"
                video_scan_total += 1
                scan = _scan_video(path, cfg)
                detail["scan"] = scan
                if scan.get("ran"):
                    video_scan_done += 1
                    ratio = float(scan.get("black_ratio") or 0.0)
                    if ratio >= 0.90:
                        findings.append(_finding(
                            "VIDEO_ALL_BLACK",
                            f"视频 {aid[:8]} {ratio:.0%} 的画面是黑屏，实为无效素材",
                            severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                            evidence=f"black_ratio={ratio:.3f} "
                                     f"segments={scan.get('black_segments')}",
                            suggestion="换用正常画面素材",
                            basis="§9：黑屏检测（FFmpeg blackdetect 实测）"))
                    elif ratio > 0.0:
                        minors.append(_finding(
                            "VIDEO_PARTIAL_BLACK",
                            f"视频 {aid[:8]} 有 {ratio:.0%} 的画面为黑场（片头片尾属常见）",
                            severity=SEVERITY_MINOR, location=f"asset:{aid[:8]}",
                            evidence=f"black_ratio={ratio:.3f}",
                            suggestion="确认黑场位置是否可接受",
                            basis="§9：黑屏检测（FFmpeg blackdetect 实测）"))
                    longest = float(scan.get("longest_freeze_seconds") or 0.0)
                    if longest >= 2.0:
                        # 刻意用 MINOR 而不是 BLOCKING：静态画面（口播、图表）
                        # 在真实内容里很常见，直接阻断会制造大量误拦。
                        # 这里只提示人看一眼，不替人下结论。
                        minors.append(_finding(
                            "VIDEO_FROZEN",
                            f"视频 {aid[:8]} 有 {longest:.1f}s 画面无变化，疑似静帧",
                            severity=SEVERITY_MINOR, location=f"asset:{aid[:8]}",
                            evidence=f"longest_freeze={longest:.2f}s "
                                     f"segments={scan.get('freeze_segments')}",
                            suggestion="确认是静态镜头还是素材卡住",
                            basis="§9：静帧检测（FFmpeg freezedetect 实测）"))

        # 音频（配音/背景音乐）：时长/编码（V4.0 新增，12 项第 7 项音乐版权）
        if mtype in _AUDIO_KINDS:
            aprobe = _probe_audio(path, cfg)
            detail["audio_probe"] = aprobe
            if not aprobe.get("probed"):
                pending.append(_finding(
                    "MEDIA_AUDIO_NOT_PROBED",
                    f"音频 {aid[:8]} 未完成探测（{aprobe.get('reason') or '未知原因'}），"
                    "时长/编码未核实",
                    severity=SEVERITY_MAJOR, location=f"asset:{aid[:8]}", evidence="",
                    suggestion="安装 FFmpeg 后重跑，或人工确认参数",
                    basis="§15：无法核验即不通过"))
            elif not aprobe.get("has_audio_stream"):
                findings.append(_finding(
                    "MEDIA_AUDIO_NO_STREAM", f"音频 {aid[:8]} 不含音频流",
                    severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                    evidence=str(aprobe.get("error") or ""),
                    suggestion="换一个真正的音频文件",
                    basis="§9：音频完整性"))
            else:
                adur = float(aprobe.get("duration_seconds") or 0)
                if adur <= 0:
                    findings.append(_finding(
                        "MEDIA_AUDIO_ZERO_DURATION",
                        f"音频 {aid[:8]} 无法解析出有效时长",
                        severity=SEVERITY_BLOCKING, location=f"asset:{aid[:8]}",
                        evidence=str(aprobe.get("error") or ""),
                        suggestion="换一个有效的音频文件",
                        basis="§9：音频完整性"))
                elif adur > cfg.video_max_seconds:
                    minors.append(_finding(
                        "MEDIA_AUDIO_TOO_LONG",
                        f"音频 {aid[:8]} 时长 {adur:.0f}s，超过 {cfg.video_max_seconds:.0f}s",
                        severity=SEVERITY_MINOR, location=f"asset:{aid[:8]}",
                        evidence=f"{adur}s", suggestion="剪辑缩短",
                        basis="§9：音频时长"))

        # 重复素材
        sha = detail.get("sha256") or ""
        if sha:
            if sha in seen_sha:
                minors.append(_finding(
                    "MEDIA_DUPLICATE_SHA",
                    f"素材 {aid[:8]} 与 {seen_sha[sha][:8]} 哈希相同，属重复素材",
                    severity=SEVERITY_MINOR, location=f"asset:{aid[:8]}",
                    evidence=sha[:16], suggestion="去重后再用",
                    basis="§9：重复素材"))
            else:
                seen_sha[sha] = aid

        if ok:
            usable += 1
        verdicts.append(AssetVerdict(aid, mtype, present,
                                     detail["verification_status"], ok, detail))

    # ---- D-052 第 2 项：视觉后端核验图片（隐私/水印/画面-主题一致）----
    # 只有注入了视觉后端（ctx.vision）才调用；未注入维持原状：这三项照记「未执行」→ FAIL_CLOSED。
    # 任一风险字段为 true / 与主题不符 → 阻断；解析失败、缺字段、无密钥、超时、HTTP 错误、
    # 预算用尽 → 照记未执行并附原因（失败关闭）。全部图片都通过视觉检查，才把三项从未执行清单摘掉。
    vision = getattr(ctx, "vision", None)
    vision_results: List[Dict[str, Any]] = []
    vision_all_ok = False
    image_paths = {
        str(getattr(a, "asset_id", "")): getattr(a, "local_path", None) for a in images
    }
    image_verdicts = [v for v in verdicts if v.media_type in _IMAGE_KINDS]
    if vision is not None and image_verdicts:
        topic = ctx.topic if isinstance(ctx.topic, dict) else {}
        topic_text = "；".join(x for x in (
            ctx.title or str(topic.get("title") or ""),
            str(getattr(ctx.draft, "summary", "") or topic.get("summary") or ""),
        ) if x)[:300]
        all_ok = True
        for v in image_verdicts:
            local = image_paths.get(v.asset_id)
            if not v.present or not local:
                all_ok = False
                continue
            try:
                vv = vision.check_image(local, topic_text=topic_text)
                vdict = vv.to_dict()
            except Exception as exc:          # 视觉后端异常 = 未核验，不是通过
                vdict = {"ok": False, "code": "VISION_EXCEPTION",
                         "reason": f"视觉后端异常，失败关闭：{type(exc).__name__}"}
            vdict["asset_id"] = v.asset_id
            vision_results.append(vdict)
            if vdict.get("ok") is True:
                continue
            all_ok = False
            if vdict.get("code") in ("VISION_RISK", "VISION_OFF_TOPIC"):
                findings.append(_finding(
                    "MEDIA_VISION_REJECTED",
                    f"图片 {v.asset_id[:8]} 视觉检查不通过：{vdict.get('reason') or ''}",
                    severity=SEVERITY_BLOCKING, location=f"asset:{v.asset_id[:8]}",
                    evidence=str(vdict.get("code") or ""),
                    suggestion="更换配图（不得出现真人/人脸、logo、商标、队徽、文字、不当内容，且须贴合主题）",
                    basis="§9：图片隐私/水印/画面-正文一致；D-052 第 2 项"))
            else:
                pending.append(_finding(
                    "MEDIA_VISION_UNAVAILABLE",
                    f"图片 {v.asset_id[:8]} 视觉检查未完成：{vdict.get('reason') or ''}",
                    severity=SEVERITY_MAJOR, location=f"asset:{v.asset_id[:8]}",
                    evidence=str(vdict.get("code") or ""),
                    suggestion="排除视觉后端故障后重跑，或人工看图",
                    basis="§15：不能假装完成；D-052 第 2 项"))
        vision_all_ok = all_ok and len(vision_results) == len(image_verdicts)

    # ---- 本模块做不到的检查：如实标注，不假装通过 ----
    unverifiable = []
    if any(v for v in verdicts if v.media_type in _VIDEO_KINDS):
        # 黑屏/静帧只有在"每条视频都真的扫过"时才算已覆盖；
        # 有任一条没扫成（FFmpeg 缺失、文件不存在、超长未解码），就照实保留。
        video_cov = ["video_av_sync", "video_cover_consistency"]
        if video_scan_total == 0 or video_scan_done < video_scan_total:
            video_cov = ["video_black_frame", "video_freeze"] + video_cov
        unverifiable += video_cov
    if any(v for v in verdicts if v.media_type in _IMAGE_KINDS) and not vision_all_ok:
        unverifiable += ["image_privacy", "image_watermark",
                         "image_content_consistency"]
    if any(v for v in verdicts if v.media_type in _AUDIO_KINDS):
        # 配音实际内容 vs 口播脚本的语义一致性需 ASR，本环境不具备
        unverifiable += ["audio_content_consistency"]
    if unverifiable:
        pending.append(_finding(
            "MEDIA_DEEP_CHECK_UNVERIFIED",
            "以下检查需要抽帧/视觉理解，本环境不具备，未执行："
            + "、".join(unverifiable),
            severity=SEVERITY_MAJOR, location="assets", evidence="",
            suggestion="人工逐项看图/看片，或接入视觉模型后重跑",
            basis="§9：黑帧/卡帧/音画同步/隐私/水印需视觉分析；§15：不能假装完成"))

    # 体裁既不要求素材、也不要求图片/视频（典型是微头条）时，这些素材不会
    # 随内容一起发布，它们的技术问题也就不构成"内容不合格"。但**不能悄悄跳过**：
    # 逐条降级成 minor 并打上「不得随文发布」标记，人工一眼能看到"有素材被挂起了"。
    downgraded = False
    if (not ctx.media_required and not ctx.requires_image
            and not ctx.requires_video and (findings or pending)):
        restyled: List[Finding] = []
        for f in findings + pending:
            restyled.append(Finding(
                code=f.code,
                message="[该素材不得随文发布] " + f.message,
                severity=SEVERITY_MINOR, location=f.location, evidence=f.evidence,
                suggestion=f.suggestion, basis=f.basis,
                auto_fixable=f.auto_fixable, checker=CHECKER))
        minors = restyled + minors
        findings = []
        pending = []
        downgraded = True

    for msg in ref_problems:
        findings.append(_finding(
            "MEDIA_REFERENCE_INVALID", msg,
            severity=SEVERITY_BLOCKING, location="assets", evidence="",
            suggestion="核对稿件引用的素材：须存在于本稿素材键下且未被替换（superseded）",
            basis="D-059 第 2 项：引用 superseded 或找不到的素材一律失败关闭"))

    data = {
        "content_type": ctx.content_type,
        "media_required": ctx.media_required,
        "asset_count": len(assets),
        "image_count": len(images),
        "video_count": len(videos),
        "audio_count": len(audios),
        "usable_count": usable,
        "verdicts": [v.to_dict() for v in verdicts],
        "unverifiable_checks": unverifiable,
        "vision": {"configured": vision is not None, "all_ok": vision_all_ok,
                   "results": vision_results},
        "video_scan": {"total": video_scan_total, "done": video_scan_done},
        "downgraded_because_not_required": downgraded,
        "capability_note": (
            "已实现：黑屏（blackdetect）、静帧（freezedetect）、视频时长/分辨率/编码/音轨、"
            "音频时长/编码（V4.0 新增 probe_audio）。"
            "仍未实现：音画同步（需解析音频包时间轴）、封面一致、隐私、水印、"
            "画面-正文一致（需视觉模型）、配音内容-脚本一致（需 ASR）。"),
    }

    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + pending + minors, data=data)
    if pending:
        return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                           findings=pending + minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


__all__ = ["check", "AssetVerdict", "CHECKER"]
