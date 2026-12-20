"""FFmpeg 能力探测与视频深度校验（B-001）。

设计原则（对应总执行指令 §九）：

    * **没装就是没装**。探测失败一律返回 ``available=False`` 并写明原因，
      绝不假装视频已经做过时长/编码核验。
    * 装了就要真的用起来：拿到 ``ffprobe`` 后对视频做容器级之外的检查
      （时长、视频流、分辨率），把 ``DEFERRED`` 升级为 ``VERIFIED``。
    * 全程只调用本地可执行文件，不联网。
    * 探测结果带缓存（进程内），避免每次校验都 spawn 一次进程。

查找顺序：
    1. 显式配置 ``media.ffmpeg_path``（指向 ffmpeg 可执行文件或其所在目录）；
    2. ``PATH`` 中的 ``ffmpeg`` / ``ffprobe``；
    3. 常见安装位置（WinGet Links、Program Files、项目 tools 目录等）；
    4. Python 包 ``imageio-ffmpeg`` 自带的 ffmpeg 二进制（PyPI 可装，无需管理员权限）。

关于 ffprobe：若只有 ffmpeg 没有 ffprobe，则退化为解析 ``ffmpeg -i`` 的 stderr
（容器名 / 时长 / 分辨率 / 编码），**结论照样基于真实文件**，不是猜的。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .scan_guard import scan_command, scan_duration, scan_error

logger = logging.getLogger("ttauto.media.ffmpeg")

#: 探测超时（秒）。ffmpeg -version 正常在 1s 内返回。
PROBE_TIMEOUT = 8
#: ffprobe 解析视频的超时（秒）
FFPROBE_TIMEOUT = 20

_EXE = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
_PROBE_EXE = "ffprobe.exe" if os.name == "nt" else "ffprobe"

#: 常见安装位置（仅在本机实际存在时才用）
COMMON_DIRS: List[Path] = [
    Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links",
    Path("C:/Program Files/ffmpeg/bin"),
    Path("C:/ffmpeg/bin"),
    Path("C:/tools/ffmpeg/bin"),
    Path("D:/ffmpeg/bin"),
    Path("D:/tools/ffmpeg/bin"),
]


def _candidate_dirs(configured: str = "") -> List[Path]:
    dirs: List[Path] = []
    if configured:
        p = Path(configured).expanduser()
        dirs.append(p.parent if p.suffix else p)
        dirs.append(p)
    dirs.extend(COMMON_DIRS)
    # 项目内自带（人工放到这里也算）
    try:
        from ..paths import PROJECT_ROOT

        dirs.append(PROJECT_ROOT / "tools" / "ffmpeg" / "bin")
        dirs.append(PROJECT_ROOT / "tools" / "ffmpeg")
    except Exception:  # pragma: no cover
        pass
    return [d for d in dirs if d]


@dataclass
class FfmpegCapability:
    """FFmpeg / ffprobe 可用性。"""

    available: bool = False
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    version: str = ""
    version_line: str = ""
    source: str = ""              # configured | path | common_dir
    error: str = ""
    checked_at: str = ""

    @property
    def can_probe_video(self) -> bool:
        return self.available and bool(self.ffprobe_path or self.ffmpeg_path)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "ffmpeg_path": self.ffmpeg_path,
            "ffprobe_path": self.ffprobe_path,
            "version": self.version,
            "version_line": self.version_line,
            "source": self.source,
            "error": self.error,
            "checked_at": self.checked_at,
            "can_probe_video": self.can_probe_video,
        }

    def summary(self) -> str:
        if self.available:
            return f"FFmpeg 可用：{self.version}（{self.ffmpeg_path}）"
        return f"FFmpeg 不可用：{self.error}"


@dataclass
class VideoProbeResult:
    """ffprobe 对单个视频的解析结果。"""

    ok: bool
    duration_seconds: float = 0.0
    width: int = 0
    height: int = 0
    video_codec: str = ""
    audio_codec: str = ""
    has_video_stream: bool = False
    has_audio_stream: bool = False
    format_name: str = ""
    #: 平均帧率。V3.3 报告记过一笔："数据就在 ffmpeg -i 输出里，代码没取"。
    #: V3.3.1 补上：ffprobe 走 ``avg_frame_rate``，无 ffprobe 时从 stderr 的 ``30 fps`` 抓。
    fps: float = 0.0
    errors: List[str] = field(default_factory=list)
    raw_keys: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "duration_seconds": self.duration_seconds,
            "width": self.width,
            "height": self.height,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "has_video_stream": self.has_video_stream,
            "has_audio_stream": self.has_audio_stream,
            "format_name": self.format_name,
            "fps": self.fps,
            "errors": list(self.errors),
            "raw_keys": list(self.raw_keys),
        }


@dataclass
class VideoScanResult:
    """黑屏 / 静帧扫描结果（V3.3.1 新增）。

    为什么单独一个结构：``probe_video`` 只读容器元数据（快，不解码）；
    黑屏与静帧必须**逐帧解码**，慢一到两个数量级。两者混在一起会让
    "只看一下时长"这种调用也付解码代价。

    ``ran=False`` 时必须看 ``error``——不能把"没跑"当成"没问题"。
    """

    ran: bool
    ok: bool
    black_segments: List[Tuple[float, float]] = field(default_factory=list)
    freeze_segments: List[Tuple[float, float]] = field(default_factory=list)
    duration_seconds: float = 0.0
    error: str = ""

    @property
    def black_ratio(self) -> float:
        """黑屏总时长占全片比例。用于判断"整段黑"还是"片头片尾黑"。"""
        if not self.duration_seconds:
            return 0.0
        total = sum(max(0.0, e - s) for s, e in self.black_segments)
        return min(1.0, total / self.duration_seconds)

    @property
    def longest_freeze(self) -> float:
        if not self.freeze_segments:
            return 0.0
        return max(max(0.0, e - s) for s, e in self.freeze_segments)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ran": self.ran, "ok": self.ok,
            "black_segments": [list(x) for x in self.black_segments],
            "freeze_segments": [list(x) for x in self.freeze_segments],
            "black_ratio": round(self.black_ratio, 4),
            "longest_freeze_seconds": round(self.longest_freeze, 3),
            "duration_seconds": self.duration_seconds,
            "error": self.error,
        }


_capability_cache: Optional[FfmpegCapability] = None


def reset_cache() -> None:
    """清空探测缓存（安装完 FFmpeg 后调用，避免继续用旧结论）。"""
    global _capability_cache
    _capability_cache = None


def _run(cmd: List[str], timeout: int) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)  # noqa: S603 - 仅执行本地已定位的可执行文件


def _find(binary: str, configured: str) -> tuple[str, str]:
    """返回 (可执行文件绝对路径, 来源)。找不到返回 ("", "")。"""
    if configured:
        p = Path(configured).expanduser()
        if p.is_dir():
            cand = p / binary
            if cand.is_file():
                return str(cand), "configured"
        elif p.is_file() and p.name.lower() == binary.lower():
            return str(p), "configured"
    found = shutil.which(binary)
    if found:
        return found, "path"
    for d in _candidate_dirs(configured):
        cand = d / binary
        if cand.is_file():
            return str(cand), "common_dir"
    # imageio-ffmpeg 只带 ffmpeg，没有 ffprobe
    if binary == _EXE:
        pkg = _find_imageio_ffmpeg()
        if pkg:
            return pkg, "imageio_ffmpeg"
    return "", ""


def _find_imageio_ffmpeg() -> str:
    """从已安装的 ``imageio-ffmpeg`` 包里取 ffmpeg 二进制路径。

    这是个**真实的 ffmpeg 可执行文件**（不是模拟），只是由 pip 分发、
    不需要管理员权限、也不用改系统 PATH。
    """
    try:
        import imageio_ffmpeg  # type: ignore
    except Exception:  # pragma: no cover - 未安装时走这里
        return ""
    try:
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # pragma: no cover
        return ""
    return exe if exe and Path(exe).is_file() else ""


def detect(configured_path: str = "", *, use_cache: bool = True,
           timezone: str = "Asia/Shanghai") -> FfmpegCapability:
    """探测本机 FFmpeg / ffprobe，并实际运行 ``-version`` 验证可执行。"""
    global _capability_cache
    if use_cache and _capability_cache is not None and not configured_path:
        return _capability_cache

    from ..timeutil import now_iso

    cap = FfmpegCapability(checked_at=now_iso(timezone))
    ffmpeg_path, src = _find(_EXE, configured_path)
    ffprobe_path, probe_src = _find(_PROBE_EXE, configured_path)
    if not ffprobe_path and ffmpeg_path:
        # ffprobe 通常与 ffmpeg 同目录（手动解压的 release 包就是这样）
        cand = Path(ffmpeg_path).with_name(_PROBE_EXE)
        if cand.is_file():
            ffprobe_path, probe_src = str(cand), src
    cap.source = src or probe_src

    if not ffmpeg_path:
        cap.error = (
            "在 PATH、配置项 media.ffmpeg_path 与常见安装目录中均未找到 "
            f"{_EXE}；视频只能做容器级检查（魔数/大小/哈希）"
        )
        if use_cache and not configured_path:
            _capability_cache = cap
        return cap

    cap.ffmpeg_path = ffmpeg_path
    cap.ffprobe_path = ffprobe_path

    try:
        proc = _run([ffmpeg_path, "-version"], PROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        cap.error = f"无法执行 {ffmpeg_path}：{type(exc).__name__}: {exc}"
        if use_cache and not configured_path:
            _capability_cache = cap
        return cap

    out = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    cap.version_line = out.splitlines()[0] if out else ""
    if proc.returncode != 0 or not cap.version_line.startswith("ffmpeg version"):
        cap.error = (
            f"{ffmpeg_path} -version 执行失败（rc={proc.returncode}）："
            f"{(proc.stderr or b'').decode('utf-8', errors='replace')[:200]}"
        )
        if use_cache and not configured_path:
            _capability_cache = cap
        return cap

    # "ffmpeg version 7.1-full_build-www.gyan.dev Copyright ..."
    parts = cap.version_line.split()
    cap.version = parts[2] if len(parts) > 2 else ""
    cap.available = True
    if use_cache and not configured_path:
        _capability_cache = cap
    return cap


_RE_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_RE_VIDEO = re.compile(r"Stream #\d+:\d+.*?:\s*Video:\s*([A-Za-z0-9_]+)")
_RE_AUDIO = re.compile(r"Stream #\d+:\d+.*?:\s*Audio:\s*([A-Za-z0-9_]+)")
#: 帧率。V3.3 记过一笔"数据就在输出里、代码没取"，这里补上。
_RE_FPS = re.compile(r"(\d+(?:\.\d+)?)\s*fps")
_RE_BLACK = re.compile(r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)")
_RE_FREEZE_START = re.compile(r"freeze_start:\s*([\d.]+)")
_RE_FREEZE_END = re.compile(r"freeze_end:\s*([\d.]+)")
_RE_WH = re.compile(r"(\d{2,5})x(\d{2,5})(?=[\s,\[]|$)")
_RE_INPUT = re.compile(r"Input #0,\s*([^,]+(?:,[^,]+)*),\s*from")


def _probe_with_ffmpeg(ffmpeg_path: str, target: str) -> VideoProbeResult:
    """没有 ffprobe 时的兜底：解析 ``ffmpeg -i`` 的 stderr。

    ``ffmpeg -i <file>`` 不给输出文件时会以非 0 返回，但 stderr 里带完整的
    容器与流信息。这是真实解析，不是猜。
    """
    try:
        proc = _run([ffmpeg_path, "-hide_banner", "-i", target], FFPROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return VideoProbeResult(
            ok=False, errors=[f"ffmpeg 执行失败：{type(exc).__name__}: {exc}"]
        )

    text = (proc.stderr or b"").decode("utf-8", errors="replace")
    res = VideoProbeResult(ok=True, raw_keys=["ffmpeg -i"])

    m = _RE_INPUT.search(text)
    if m:
        res.format_name = m.group(1).strip()

    dm = _RE_DURATION.search(text)
    if dm:
        h, mi, sec = int(dm.group(1)), int(dm.group(2)), float(dm.group(3))
        res.duration_seconds = h * 3600 + mi * 60 + sec

    vm = _RE_VIDEO.search(text)
    if vm:
        res.has_video_stream = True
        res.video_codec = vm.group(1)
        # 分辨率在编码名之后（常隔着像素格式/SAR/DAR），取该行后续片段再匹配
        line = text[vm.start(): vm.start() + 240].splitlines()[0] if text else ""
        wm = _RE_WH.search(line)
        if wm:
            res.width, res.height = int(wm.group(1)), int(wm.group(2))
        fm = _RE_FPS.search(line)
        if fm:
            try:
                res.fps = float(fm.group(1))
            except ValueError:
                res.fps = 0.0
    am = _RE_AUDIO.search(text)
    if am:
        res.has_audio_stream = True
        res.audio_codec = am.group(1)

    if "Invalid data found" in text or "moov atom not found" in text:
        reason = "Invalid data found" if "Invalid data found" in text else "moov atom not found"
        return VideoProbeResult(ok=False, errors=[f"ffmpeg 无法解析该文件（{reason}）"])
    if not res.has_video_stream:
        return VideoProbeResult(
            ok=False, errors=["容器里没有视频流（可能只是音频或损坏文件）"],
            format_name=res.format_name,
        )
    if res.duration_seconds <= 0:
        return VideoProbeResult(ok=False, errors=["无法解析出有效时长（应为大于 0 的值）"],
                                format_name=res.format_name)
    return res


def probe_video(path: str | Path, *, timezone: str = "Asia/Shanghai",
                ffmpeg_path: str = "") -> VideoProbeResult:
    """用 ffprobe（没有就用 ffmpeg -i）解析视频的真实时长与流信息。"""
    cap = detect(ffmpeg_path, timezone=timezone)
    if not cap.can_probe_video:
        return VideoProbeResult(ok=False, errors=[cap.error or "FFmpeg 不可用"])

    target = str(Path(path))
    if not Path(target).is_file():
        return VideoProbeResult(ok=False, errors=[f"文件不存在：{target}"])

    import json as _json

    probe = cap.ffprobe_path
    if not probe:
        return _probe_with_ffmpeg(cap.ffmpeg_path, target)

    cmd = [probe, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", target]

    try:
        proc = _run(cmd, FFPROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return VideoProbeResult(
            ok=False, errors=[f"ffprobe 执行失败：{type(exc).__name__}: {exc}"]
        )

    if proc.returncode != 0:
        return VideoProbeResult(
            ok=False,
            errors=[f"ffprobe 返回 {proc.returncode}："
                    f"{(proc.stderr or b'').decode('utf-8', errors='replace')[:300]}"],
        )

    try:
        data = _json.loads((proc.stdout or b"{}").decode("utf-8", errors="replace"))
    except ValueError as exc:
        return VideoProbeResult(ok=False, errors=[f"ffprobe 输出不是合法 JSON：{exc}"])

    res = VideoProbeResult(ok=True)
    fmt = data.get("format") or {}
    res.format_name = str(fmt.get("format_name") or "")
    try:
        res.duration_seconds = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        res.duration_seconds = 0.0

    for stream in data.get("streams") or []:
        codec_type = str(stream.get("codec_type") or "")
        if codec_type == "video" and not res.has_video_stream:
            res.has_video_stream = True
            res.video_codec = str(stream.get("codec_name") or "")
            res.width = int(stream.get("width") or 0)
            res.height = int(stream.get("height") or 0)
            if not res.duration_seconds:
                try:
                    res.duration_seconds = float(stream.get("duration") or 0.0)
                except (TypeError, ValueError):
                    pass
        elif codec_type == "audio" and not res.has_audio_stream:
            res.has_audio_stream = True
            res.audio_codec = str(stream.get("codec_name") or "")
        if codec_type == "video" and res.has_video_stream and not res.fps:
            res.fps = _parse_ratio(stream.get("avg_frame_rate")) or _parse_ratio(
                stream.get("r_frame_rate"))

    res.raw_keys = sorted(fmt.keys())[:10]

    if not res.has_video_stream:
        res.ok = False
        res.errors.append("容器里没有视频流（可能只是音频或损坏文件）")
    if res.duration_seconds <= 0:
        res.ok = False
        res.errors.append("无法解析出有效时长（视频时长应大于 0）")
    return res


@dataclass
class AudioProbeResult:
    """ffprobe 对单个音频（配音/背景音乐）的解析结果。V4.0 新增。

    与 ``probe_video`` 分离：视频探针会把"没有视频流"判为失败，
    而纯音频（edge-tts 配音 MP3、背景音乐）本就没有视频流，需要用音频流判定。
    """

    ok: bool
    duration_seconds: float = 0.0
    audio_codec: str = ""
    has_audio_stream: bool = False
    format_name: str = ""
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "duration_seconds": self.duration_seconds,
            "audio_codec": self.audio_codec,
            "has_audio_stream": self.has_audio_stream,
            "format_name": self.format_name,
            "errors": list(self.errors),
        }


def probe_audio(path: str | Path, *, timezone: str = "Asia/Shanghai",
                ffmpeg_path: str = "") -> AudioProbeResult:
    """用 ffprobe（没有就用 ffmpeg -i）解析音频的真实时长与编码。

    本机离线可用；无 FFmpeg 时返回 ``ok=False`` 并写明原因，不假装核验过。
    """
    cap = detect(ffmpeg_path, timezone=timezone)
    if not cap.can_probe_video:
        return AudioProbeResult(ok=False, errors=[cap.error or "FFmpeg 不可用"])

    target = str(Path(path))
    if not Path(target).is_file():
        return AudioProbeResult(ok=False, errors=[f"文件不存在：{target}"])

    import json as _json

    if not cap.ffprobe_path:
        # 无 ffprobe 兜底：解析 ffmpeg -i 的 stderr 里的 Duration 与 Audio 流
        try:
            proc = _run([cap.ffmpeg_path, "-hide_banner", "-i", target],
                        FFPROBE_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AudioProbeResult(
                ok=False, errors=[f"ffmpeg 执行失败：{type(exc).__name__}: {exc}"])
        text = (proc.stderr or b"").decode("utf-8", errors="replace")
        res = AudioProbeResult(ok=True)
        dm = _RE_DURATION.search(text)
        if dm:
            h, mi, sec = int(dm.group(1)), int(dm.group(2)), float(dm.group(3))
            res.duration_seconds = h * 3600 + mi * 60 + sec
        am = _RE_AUDIO.search(text)
        if am:
            res.has_audio_stream = True
            res.audio_codec = am.group(1)
    else:
        cmd = [cap.ffprobe_path, "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", target]
        try:
            proc = _run(cmd, FFPROBE_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AudioProbeResult(
                ok=False, errors=[f"ffprobe 执行失败：{type(exc).__name__}: {exc}"])
        if proc.returncode != 0:
            return AudioProbeResult(
                ok=False,
                errors=[f"ffprobe 返回 {proc.returncode}："
                        f"{(proc.stderr or b'').decode('utf-8', errors='replace')[:300]}"])
        try:
            data = _json.loads((proc.stdout or b"{}").decode("utf-8", errors="replace"))
        except ValueError as exc:
            return AudioProbeResult(ok=False, errors=[f"ffprobe 输出不是合法 JSON：{exc}"])
        res = AudioProbeResult(ok=True)
        fmt = data.get("format") or {}
        res.format_name = str(fmt.get("format_name") or "")
        try:
            res.duration_seconds = float(fmt.get("duration") or 0.0)
        except (TypeError, ValueError):
            res.duration_seconds = 0.0
        for stream in data.get("streams") or []:
            if str(stream.get("codec_type") or "") == "audio" and not res.has_audio_stream:
                res.has_audio_stream = True
                res.audio_codec = str(stream.get("codec_name") or "")

    if not res.has_audio_stream:
        res.ok = False
        res.errors.append("容器里没有音频流（可能不是音频文件或已损坏）")
    if res.duration_seconds <= 0:
        res.ok = False
        res.errors.append("无法解析出有效时长（音频时长应大于 0）")
    return res


def _parse_ratio(value: Any) -> float:
    """把 ffprobe 的 ``"30000/1001"`` 这类分数帧率转成浮点。解析不了返回 0。"""
    text = str(value or "").strip()
    if not text or text in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            d = float(den)
            return round(float(num) / d, 3) if d else 0.0
        return round(float(text), 3)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def scan_video_quality(path: str | Path, *, ffmpeg_path: str = "",
                       timezone: str = "Asia/Shanghai",
                       max_seconds: float = 600.0) -> VideoScanResult:
    """用 FFmpeg 滤镜做黑屏与静帧检测（V3.3.1 新增）。

    为什么以前标"本环境不具备"是**错的**：``blackdetect`` 与 ``freezedetect``
    是 FFmpeg 自带滤镜，本机 FFmpeg 7.1 完全支持。代码没写，不等于做不到。
    这一项属于"代码能做却没做"，不是能力缺口。

    实现要点：
        * 逐帧解码，比 ``probe_video`` 慢一到两个数量级，所以默认**限制时长**
          （超过 ``max_seconds`` 就不解码，返回 ``ran=False`` 并写明原因，
          绝不把"没跑"当成"没问题"）；
        * 整段是黑屏与片头片尾偶然黑一下，必须区分——用 ``black_ratio``；
        * ``freezedetect`` 在一段冻到结尾时不输出 ``freeze_end``，
          这类"开放式"冻结按视频时长收尾，否则会被漏掉。
    """
    cap = detect(ffmpeg_path, timezone=timezone)
    if not cap.available or not cap.ffmpeg_path:
        return VideoScanResult(ran=False, ok=False,
                               error=cap.error or "FFmpeg 不可用，无法解码抽帧")

    target = str(Path(path))
    if not Path(target).is_file():
        return VideoScanResult(ran=False, ok=False, error=f"文件不存在：{target}")

    probe = probe_video(target, timezone=timezone, ffmpeg_path=ffmpeg_path)
    try:
        duration = scan_duration(probe, max_seconds)
    except ValueError as exc:
        return VideoScanResult(ran=False, ok=False, error=f"视频质检前置检查失败：{exc}")

    filters = "blackdetect=d=0.2:pix_th=0.10,freezedetect=n=0.001:d=0.5"
    cmd = scan_command(cap.ffmpeg_path, target, filters)
    timeout = int(min(300, 30 + duration * 3))
    try:
        proc = _run(cmd, timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return VideoScanResult(ran=False, ok=False, duration_seconds=duration,
                               error=f"解码失败：{type(exc).__name__}: {exc}")

    text = (proc.stderr or b"").decode("utf-8", errors="replace")
    black = [(float(a), float(b)) for a, b in _RE_BLACK.findall(text)]
    freeze = _pair_freeze(text, duration)

    # 非零退出、无完成标志或无实际视频帧，均不得记为扫描成功。
    error = scan_error(proc)
    return VideoScanResult(
        ran=True, ok=not error, duration_seconds=duration,
        black_segments=black, freeze_segments=freeze,
        error=error,
    )


def _pair_freeze(text: str, duration: float) -> List[Tuple[float, float]]:
    """把 ``freeze_start`` / ``freeze_end`` 配对；没有 end 的按视频时长收尾。"""
    starts = [float(x) for x in _RE_FREEZE_START.findall(text)]
    ends = [float(x) for x in _RE_FREEZE_END.findall(text)]
    out: List[Tuple[float, float]] = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else duration
        e = max(e, s)
        out.append((s, e))
    return out


def doctor_lines(configured_path: str = "", *, timezone: str = "Asia/Shanghai") -> List[str]:
    """给 ``check`` / 报告用的人读结论 + 安装指引。"""
    cap = detect(configured_path, use_cache=False, timezone=timezone)
    lines = [cap.summary()]
    if cap.available:
        if cap.ffprobe_path:
            lines.append(f"  ffprobe：{cap.ffprobe_path}（结构化解析）")
        else:
            lines.append("  ffprobe：未安装，改用 ffmpeg -i 解析（结论同样基于真实文件）")
        lines.append(f"  来源：{cap.source}")
        return lines
    lines += [
        "  影响：视频素材只能做容器级检查，校验状态为 DEFERRED（时长/编码未验证）",
        "  安装方式（任一）：",
        "    1) winget（推荐，普通用户权限即可）：",
        "       winget install --id Gyan.FFmpeg --exact "
        "--accept-package-agreements --accept-source-agreements",
        "    2) 手动：下载 https://www.gyan.dev/ffmpeg/builds/ 的 release-essentials zip，",
        "       解压到任意目录，把其中的 bin 目录填入 config.yaml 的 media.ffmpeg_path",
        "  安装后自检：python main.py check（应显示「FFmpeg 可用」）",
    ]
    return lines


__all__ = [
    "FfmpegCapability", "VideoProbeResult", "VideoScanResult", "AudioProbeResult",
    "detect", "probe_video", "probe_audio", "scan_video_quality",
    "reset_cache", "doctor_lines", "PROBE_TIMEOUT",
]
