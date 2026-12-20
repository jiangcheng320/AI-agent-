# -*- coding: utf-8 -*-
"""S.6 视频合成：TTS + 剪辑 + 字幕烧录 + 封面。

探测与质检复用 ``ttauto.media.ffmpeg`` 的 ``detect`` / ``probe_video`` /
``probe_audio`` / ``scan_video_quality``。合成所调用的 ffmpeg 进程放在本模块，
不往 ``ffmpeg.py`` 里塞合成逻辑（保持「探测归探测、生产归生产」）。

失败关闭（不得伪造成功）：
    * TTS / 语音源未配置；
    * FFmpeg 不可用或合成失败；
    * 产出无法被 ``probe_video`` 解析，或 ``scan_video_quality`` 检出
      black / freeze —— 不得输出黑屏或静帧以混过质检。

本模块不接未授权的真实 TTS 后端：不调用收费/云端 TTS，不导入 ``edge_tts``。
测试或受控调用可用 lavfi / 本地音频或视频夹具作为语音源替身。

本模块不接入调度器或 Publisher，也不打开任何运行开关。
受控 CLI：``python -m ttauto.media.producer``（未给 ``--tts-audio`` 时失败关闭）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence

from .production_guard import STREAM_MAP, new_paths, require_visual_input, validate_narration, validate_output
from .subtitles import write_subtitles
from .output_audio_guard import inspect_output_audio
from .video_binding import bind_video_clips
from .offline_speech import LocalEspeakSpeechSource, OfflineSpeechError


class ProducerError(Exception):
    """视频合成失败（失败关闭）。"""


class TTSNotConfiguredError(ProducerError):
    """TTS / 语音源未配置，失败关闭。"""


class FFmpegRequiredError(ProducerError):
    """合成所需的 FFmpeg 不可用，失败关闭。"""


class QualityFailedError(ProducerError):
    """产出未通过探测或黑屏/静帧质检，失败关闭。"""


class SpeechSource(Protocol):
    """口播语音源。默认实现未配置，必须失败关闭。"""

    def render(self, text: str, dest: Path) -> Path:
        ...


class FailClosedSpeechSource:
    """默认语音源：未配置可授权的 TTS 后端，一律失败关闭。

    不得假装已配音，也不得为过关接入 edge_tts 或其它未授权真实后端。
    测试夹具注入本地音频替身；真实 TTS 需另行授权接入。
    """

    def render(self, text: str, dest: Path) -> Path:
        raise TTSNotConfiguredError(
            "TTS 未配置：未授权接入真实 TTS 后端，失败关闭。"
            "不得调用收费/云端 TTS，也不得接入 edge_tts"
        )


class LocalAudioSpeechSource:
    """受控替身：使用已有的本地音频文件作为口播轨道，不是 TTS 引擎。"""

    def __init__(self, audio_path: str | Path) -> None:
        self.audio_path = Path(audio_path)

    def render(self, text: str, dest: Path) -> Path:
        if not self.audio_path.is_file():
            raise ProducerError(f"本地口播音频不存在：{self.audio_path}")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.audio_path.resolve() != dest.resolve():
            shutil.copy2(self.audio_path, dest)
        return dest


@dataclass
class ProduceResult:
    """一次受控合成的结果。``ok=True`` 时视频必须可探测且无 black/freeze。"""

    ok: bool
    video_path: str = ""
    cover_path: str = ""
    subtitle_path: str = ""
    audio_path: str = ""
    duration_seconds: float = 0.0
    probe: Dict[str, Any] = field(default_factory=dict)
    scan: Dict[str, Any] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    diagnostic_only: bool = True
    subtitle_timing_mode: str = "unknown"
    subtitle_cue_count: int = 0
    speech_diagnostics: Dict[str, Any] = field(default_factory=dict)
    output_audio_diagnostics: Dict[str, Any] = field(default_factory=dict)
    clip_bindings: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "video_path": self.video_path,
            "cover_path": self.cover_path,
            "subtitle_path": self.subtitle_path,
            "audio_path": self.audio_path,
            "duration_seconds": self.duration_seconds,
            "probe": dict(self.probe),
            "scan": dict(self.scan),
            "errors": list(self.errors),
            "diagnostic_only": self.diagnostic_only,
            "subtitle_timing_mode": self.subtitle_timing_mode,
            "subtitle_cue_count": self.subtitle_cue_count,
            "speech_diagnostics": dict(self.speech_diagnostics),
            "output_audio_diagnostics": dict(self.output_audio_diagnostics),
            "clip_bindings": [dict(item) for item in self.clip_bindings],
            "speech_alignment_verified": False,
            "publish_authorized": False,
        }


def _run_ffmpeg(
    cmd: List[str],
    *,
    timeout: int,
    cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "timeout": timeout,
        "check": False,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)  # noqa: S603 - 仅执行已定位的本地 ffmpeg


def _decode(data: Optional[bytes]) -> str:
    return (data or b"").decode("utf-8", errors="replace")


def _require_ffmpeg(configured_path: str = "", *, timezone: str = "Asia/Shanghai"):
    from .ffmpeg import detect

    cap = detect(configured_path, use_cache=False, timezone=timezone)
    if not cap.available or not cap.ffmpeg_path:
        raise FFmpegRequiredError(
            cap.error or "FFmpeg 不可用，无法进行视频合成，失败关闭"
        )
    return cap


def _write_srt(path: Path, text: str, duration: float) -> Dict[str, Any]:
    """生成按文字长度估算的分段字幕，不声称语音对齐。"""
    try:
        return write_subtitles(path, text, duration)
    except (ValueError, OSError) as exc:
        raise ProducerError(f"字幕生成拒绝：{exc}") from exc


def _fail_if_black_or_freeze(scan) -> Optional[str]:
    if not getattr(scan, "ran", False) or not getattr(scan, "ok", False):
        return scan.error or "scan_video_quality 未跑完或失败，不得把「没跑」当成「没问题」"
    if scan.black_segments:
        return f"质检出黑屏片段：{list(scan.black_segments)}"
    if scan.freeze_segments:
        return f"质检出静帧片段：{list(scan.freeze_segments)}"
    return None



def _stage_fonts(work: Path) -> Optional[str]:
    """把本机字体拷到工作目录，避免 Windows 盘符冒号把 subtitles 滤镜拆断。

    返回相对目录名（无冒号）；找不到字体则返回 None，仍尝试烧录（可能缺 CJK 字形）。
    """
    candidates = [
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\simsun.ttc"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
        Path(r"C:\Windows\Fonts\calibri.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ]
    src = next((c for c in candidates if c.is_file()), None)
    if src is None:
        return None
    dest_dir = work / "fonts"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if not dest.exists():
        shutil.copy2(src, dest)
    return "fonts"


class VideoProducer:
    """受控视频合成器。默认未配置 TTS，调用必须失败关闭。"""

    def __init__(
        self,
        *,
        speech_source: Optional[SpeechSource] = None,
        ffmpeg_path: str = "",
        timezone: str = "Asia/Shanghai",
    ) -> None:
        self.speech_source: SpeechSource = speech_source or FailClosedSpeechSource()
        self.ffmpeg_path = ffmpeg_path
        self.timezone = timezone

    def produce(
        self,
        text: str,
        output_mp4: str | Path,
        *,
        work_dir: str | Path,
        clips: Optional[Sequence[str | Path]] = None,
        cover_output: Optional[str | Path] = None,
        width: int = 720,
        height: int = 1280,
        fps: int = 30,
        diagnostic_only: bool = False,
        clip_registry: Any = None,
        clip_asset_ids: Optional[Sequence[str]] = None,
        trend_id: str = "",
        clip_reviewed: bool = False,
    ) -> ProduceResult:
        errors: List[str] = []
        script = " ".join(str(text or "").split())
        if not script:
            raise ProducerError("口播文本为空，拒绝合成")

        output_mp4 = Path(output_mp4)
        cover_output = Path(cover_output) if cover_output else output_mp4.with_suffix(".jpg")
        try:
            work, output_mp4, cover_output = new_paths(work_dir, output_mp4, cover_output)
        except ValueError as exc:
            raise ProducerError(str(exc)) from exc
        work.mkdir(parents=True, exist_ok=False)
        output_mp4.parent.mkdir(parents=True, exist_ok=True)
        cover_output.parent.mkdir(parents=True, exist_ok=True)

        # TTS 未配置必须先失败关闭，不得先产出画面再假装成功。
        if isinstance(self.speech_source, LocalEspeakSpeechSource) and diagnostic_only is not True:
            raise ProducerError("本地eSpeak仅允许显式诊断模式，未验收正式配音")
        bindings = []
        try:
            if type(diagnostic_only) is not bool:
                raise ValueError("diagnostic_only must be a boolean")
            if diagnostic_only:
                if clip_registry is not None or clip_asset_ids is not None or trend_id or clip_reviewed:
                    raise ValueError("diagnostic clips cannot claim registry binding")
            elif type(self.speech_source) is not FailClosedSpeechSource:
                if clips:
                    raise ValueError("raw clip paths forbidden for non-diagnostic drafts")
                bindings = bind_video_clips(clip_registry, clip_asset_ids, trend_id,
                                            timezone=self.timezone, reviewed=clip_reviewed)
                clips = [item["path"] for item in bindings]
        except ValueError as exc:
            raise ProducerError(str(exc)) from exc
        try:
            audio_path = self.speech_source.render(script, work / "speech.m4a")
        except OfflineSpeechError as exc:
            raise ProducerError(f"本地配音失败：{exc}") from exc
        audio_path = Path(audio_path)
        if not audio_path.is_file():
            raise ProducerError("语音源未写出音频文件，失败关闭")

        cap = _require_ffmpeg(self.ffmpeg_path, timezone=self.timezone)

        from .ffmpeg import probe_audio, probe_video, scan_video_quality

        try:
            require_visual_input(clips, diagnostic_only)
            audio = probe_audio(audio_path, timezone=self.timezone, ffmpeg_path=self.ffmpeg_path)
            duration = validate_narration(audio)
        except ValueError as exc:
            raise ProducerError(str(exc)) from exc
        if duration < 1.0:
            raise ProducerError(
                f"口播音频过短（{duration:.3f}s），不足以完成可核验合成，失败关闭"
            )

        sub_path = work / "subs.srt"
        subtitle_plan = _write_srt(sub_path, script, duration)

        clip_paths = [Path(c).resolve() for c in (clips or [])]
        for clip in clip_paths:
            if not clip.is_file():
                raise ProducerError(f"剪辑素材不存在：{clip}")

        staged = work / "composed.mp4"
        self._compose(
            cap,
            work=work,
            audio_path=audio_path,
            sub_path=sub_path,
            clips=clip_paths,
            dest=staged,
            duration=duration,
            width=width,
            height=height,
            fps=fps,
            diagnostic_only=diagnostic_only,
        )

        probe = probe_video(staged, timezone=self.timezone, ffmpeg_path=self.ffmpeg_path)
        try:
            validate_output(probe, duration, fps)
            output_audio = inspect_output_audio(staged, ffmpeg=cap.ffmpeg_path,
                                                ffprobe=cap.ffprobe_path, expected=duration, fps=fps)
        except ValueError as exc:
            raise QualityFailedError(str(exc)) from exc

        scan = scan_video_quality(
            staged, timezone=self.timezone, ffmpeg_path=self.ffmpeg_path
        )
        quality_err = _fail_if_black_or_freeze(scan)
        if quality_err:
            raise QualityFailedError(
                f"scan_video_quality 未通过，失败关闭（不得用黑屏/静帧混过质检）：{quality_err}"
            )

        if bindings:
            try:
                if bind_video_clips(clip_registry, clip_asset_ids, trend_id,
                                    timezone=self.timezone, reviewed=clip_reviewed) != bindings:
                    raise ValueError("clip binding changed during synthesis")
            except ValueError as exc:
                raise QualityFailedError(str(exc)) from exc
        self._extract_cover(cap, staged, cover_output, duration)

        if staged.resolve() != output_mp4.resolve():
            shutil.copy2(staged, output_mp4)

        return ProduceResult(
            ok=True,
            video_path=str(output_mp4),
            cover_path=str(cover_output),
            subtitle_path=str(sub_path),
            audio_path=str(audio_path),
            duration_seconds=float(probe.duration_seconds or duration),
            probe=probe.to_dict(),
            scan=scan.to_dict(),
            errors=errors,
            diagnostic_only=diagnostic_only,
            subtitle_timing_mode=subtitle_plan["timing_mode"],
            subtitle_cue_count=len(subtitle_plan["cues"]),
            speech_diagnostics=dict(self.speech_source.last_report or {}) if isinstance(self.speech_source, LocalEspeakSpeechSource) else {},
            output_audio_diagnostics=output_audio,
            clip_bindings=bindings,
        )

    def _compose(
        self,
        cap: Any,
        *,
        work: Path,
        audio_path: Path,
        sub_path: Path,
        clips: List[Path],
        dest: Path,
        duration: float,
        width: int,
        height: int,
        fps: int,
        diagnostic_only: bool = False,
    ) -> None:
        # 输入尽量用 work 目录下的相对名，便于 subtitles 滤镜在 Windows 上解析路径。
        audio_rel = audio_path.name if audio_path.parent.resolve() == work.resolve() else str(audio_path)
        if audio_path.parent.resolve() != work.resolve():
            copied = work / audio_path.name
            if copied.resolve() != audio_path.resolve():
                shutil.copy2(audio_path, copied)
            audio_rel = copied.name

        sub_rel = sub_path.name
        dur = f"{duration:.3f}"
        # 画面必须有运动、不能是黑场，否则质检会失败关闭。
        # 仅显式诊断模式允许 lavfi testsrc2；不能作为普通草稿素材。
        # fontsdir 只用工作目录下的相对路径，避免 Windows 盘符冒号拆坏滤镜图。
        sub_filter = f"subtitles={sub_rel}"
        fonts_rel = _stage_fonts(work)
        if fonts_rel:
            sub_filter = f"subtitles={sub_rel}:fontsdir={fonts_rel}"
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={fps},"
            f"{sub_filter},"
            "format=yuv420p"
        )
        cmd: List[str] = [cap.ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error"]
        if clips:
            # 剪辑路径：循环/拼接素材直至覆盖口播时长，再烧字幕、混音。
            if len(clips) == 1:
                cmd += ["-stream_loop", "-1", "-i", str(clips[0])]
            else:
                list_file = work / "clips.txt"
                lines = []
                for clip in clips:
                    # concat demuxer 需要单引号路径
                    posix = clip.resolve().as_posix()
                    if any(ord(ch) < 32 or ord(ch) == 127 for ch in posix):
                        raise ProducerError("concat path contains control characters")
                    posix = posix.replace("'", r"'\''")
                    lines.append(f"file '{posix}'")
                list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
                cmd += ["-f", "concat", "-safe", "0", "-stream_loop", "-1", "-i", str(list_file)]
        elif diagnostic_only is True:
            cmd += [
                "-f", "lavfi",
                "-i",
                f"testsrc2=size={width}x{height}:rate={fps}:duration={dur}",
            ]
        else:
            raise ProducerError("缺少剪辑素材，禁止测试图案回退")
        cmd += [
            "-i", audio_rel,
            *STREAM_MAP,
            "-t", dur,
            "-vf", vf,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "128k",
            "-shortest",
            "-movflags", "+faststart",
            dest.name,
        ]
        self._run_or_raise(cmd, timeout=int(min(180, 30 + duration * 4)), cwd=work, label="合成")
        if not dest.is_file() or dest.stat().st_size < 1000:
            raise ProducerError("ffmpeg 未写出有效的 mp4，失败关闭")

    def _extract_cover(self, cap: Any, video: Path, cover: Path, duration: float) -> None:
        ss = 0.5 if duration >= 1.0 else max(0.0, duration * 0.4)
        dest = cover
        # 先写到视频同目录再拷贝，避免中文路径编码问题
        tmp = video.parent / "cover_tmp.jpg"
        cmd = [
            cap.ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{ss:.3f}", "-i", video.name if video.parent == tmp.parent else str(video),
            "-frames:v", "1",
            tmp.name,
        ]
        self._run_or_raise(cmd, timeout=30, cwd=video.parent, label="封面提取")
        if not tmp.is_file() or tmp.stat().st_size < 100:
            raise ProducerError("封面提取失败，失败关闭")
        if tmp.resolve() != Path(dest).resolve():
            shutil.copy2(tmp, dest)

    def _run_or_raise(
        self,
        cmd: List[str],
        *,
        timeout: int,
        cwd: Optional[Path],
        label: str,
    ) -> None:
        try:
            proc = _run_ffmpeg(cmd, timeout=timeout, cwd=cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProducerError(
                f"{label}失败：{type(exc).__name__}: {exc}"
            ) from exc
        if proc.returncode != 0:
            err = (_decode(proc.stderr) or _decode(proc.stdout)).strip()
            raise ProducerError(
                f"{label}失败（rc={proc.returncode}）：{err[:500]}"
            )


def produce_video(
    text: str,
    output_mp4: str | Path,
    *,
    work_dir: str | Path,
    speech_source: Optional[SpeechSource] = None,
    clips: Optional[Sequence[str | Path]] = None,
    cover_output: Optional[str | Path] = None,
    ffmpeg_path: str = "",
    timezone: str = "Asia/Shanghai",
    width: int = 720,
    height: int = 1280,
    fps: int = 30,
    diagnostic_only: bool = False,
    clip_registry: Any = None,
    clip_asset_ids: Optional[Sequence[str]] = None,
    trend_id: str = "",
    clip_reviewed: bool = False,
) -> ProduceResult:
    """受控合成入口。未传入 ``speech_source`` 时失败关闭。"""
    producer = VideoProducer(
        speech_source=speech_source,
        ffmpeg_path=ffmpeg_path,
        timezone=timezone,
    )
    return producer.produce(
        text,
        output_mp4,
        work_dir=work_dir,
        clips=clips,
        cover_output=cover_output,
        width=width,
        height=height,
        fps=fps,
        diagnostic_only=diagnostic_only,
        clip_registry=clip_registry,
        clip_asset_ids=clip_asset_ids,
        trend_id=trend_id,
        clip_reviewed=clip_reviewed,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """受控 CLI。未提供 ``--tts-audio`` 时失败关闭；不打开调度或发布通道。"""
    parser = argparse.ArgumentParser(
        prog="ttauto.media.producer",
        description="S.6 受控视频合成（TTS 未配置则失败关闭；不接入调度器/发布）",
    )
    parser.add_argument("--text", required=True, help="口播文本")
    parser.add_argument("--out", required=True, help="输出 mp4 路径")
    parser.add_argument("--work-dir", required=True, help="工作目录")
    speech_args = parser.add_mutually_exclusive_group()
    speech_args.add_argument(
        "--tts-audio",
        default="",
        help="本地口播音频替身（不是 TTS 引擎）。省略则失败关闭",
    )
    speech_args.add_argument("--local-espeak", default="", help="仅诊断：可信本地eSpeak可执行文件绝对路径")
    parser.add_argument("--clip", action="append", default=[], help="剪辑用本地视频（可重复）")
    parser.add_argument("--diagnostic-only", action="store_true", help="仅诊断：允许测试画面，不授权发布")
    parser.add_argument("--cover", default="", help="封面输出路径（默认与 mp4 同名 .jpg）")
    parser.add_argument("--ffmpeg-path", default="", help="可选，显式 ffmpeg 路径")
    args = parser.parse_args(list(argv) if argv is not None else None)

    speech: Optional[SpeechSource]
    try:
        if args.local_espeak:
            if args.diagnostic_only is not True:
                raise ProducerError("--local-espeak 必须同时指定 --diagnostic-only")
            speech = LocalEspeakSpeechSource(args.local_espeak)
        elif args.tts_audio:
            speech = LocalAudioSpeechSource(args.tts_audio)
        else:
            speech = FailClosedSpeechSource()
        result = produce_video(
            args.text,
            args.out,
            work_dir=args.work_dir,
            speech_source=speech,
            clips=args.clip or None,
            cover_output=args.cover or None,
            ffmpeg_path=args.ffmpeg_path,
            diagnostic_only=args.diagnostic_only,
        )
    except TTSNotConfiguredError as exc:
        print(f"FAIL_CLOSED: {exc}", file=sys.stderr)
        return 2
    except (ProducerError, OfflineSpeechError) as exc:
        print(f"FAIL_CLOSED: {exc}", file=sys.stderr)
        return 1

    print(
        f"OK video={result.video_path} cover={result.cover_path} "
        f"duration={result.duration_seconds:.3f}s "
        f"diagnostic_only={result.diagnostic_only} "
        f"subtitle_timing={result.subtitle_timing_mode} "
        f"subtitle_cues={result.subtitle_cue_count} "
        "speech_alignment_verified=false publish_authorized=false"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
