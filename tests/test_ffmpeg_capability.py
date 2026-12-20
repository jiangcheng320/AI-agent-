"""FFmpeg 能力探测与视频深度校验回归（B-001）。

要锁住的行为：
    * 没装 FFmpeg → 视频状态必须是 ``DEFERRED``，并把未完成的检查项逐条写明；
    * 装了 FFmpeg → 必须真的解析出时长/分辨率，状态才能是 ``VERIFIED``；
    * ffprobe 解析失败（假视频、坏文件）→ ``FAILED``，不许因为「有 FFmpeg」就放行；
    * 配置里填了错误路径 → 探测失败并给出原因，不许假装可用；
    * 探测全程不联网、不写死结论（有进程内缓存，但可重置）。
"""
from __future__ import annotations

import pytest

from ttauto.media import ffmpeg as ff
from ttauto.media.verify import DEFERRED, FAILED, VERIFIED, verify_bytes


# ======================================================================
# 1) 探测本身
# ======================================================================
def test_detect_reports_unavailable_when_missing(monkeypatch):
    """默认隔离下（autouse fixture）探测必须是不可用，且带原因。"""
    cap = ff.detect("", use_cache=False)
    assert cap.available is False
    assert cap.can_probe_video is False
    assert cap.error
    assert "FFmpeg 不可用" in cap.summary()


def test_detect_with_configured_bogus_path_does_not_pretend(tmp_path):
    """配置了一个不存在的路径 → 仍然不可用，不许因为「配置过」就算可用。"""
    bogus = tmp_path / "no_such_dir"
    cap = ff.detect(str(bogus), use_cache=False)
    assert cap.available is False
    assert cap.error


def test_detect_with_non_executable_file_is_honest(tmp_path):
    """目录里有个同名文件但不是可执行程序 → 执行失败，不得报 READY。"""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    exe_name = "ffmpeg.exe" if __import__("os").name == "nt" else "ffmpeg"
    (fake_bin / exe_name).write_bytes(b"not a real executable")

    cap = ff.detect(str(fake_bin), use_cache=False)
    assert cap.available is False, "跑不起来的文件不能算 FFmpeg 可用"
    assert cap.error


def test_capability_cache_can_be_reset(monkeypatch):
    calls = {"n": 0}

    def _detect(configured_path="", *, use_cache=True, timezone="Asia/Shanghai"):
        calls["n"] += 1
        return ff.FfmpegCapability(available=False, error="x")

    monkeypatch.setattr(ff, "detect", _detect)
    ff.detect("")
    ff.detect("")
    assert calls["n"] == 2
    ff.reset_cache()  # 只清内部缓存，不改变已 monkeypatch 的函数


def test_doctor_lines_give_install_command_when_missing():
    lines = ff.doctor_lines()
    text = "\n".join(lines)
    assert "不可用" in text
    assert "winget install --id Gyan.FFmpeg" in text
    assert "ffmpeg_path" in text, "必须告诉用户装完怎么让项目找到它"


# ======================================================================
# 2) 无 FFmpeg → DEFERRED（不得谎报已校验）
# ======================================================================
def test_video_is_deferred_without_ffmpeg(mp4_bytes):
    res = verify_bytes(mp4_bytes, filename="clip.mp4")
    assert res.status == DEFERRED
    assert res.ok is True
    assert res.deferred_checks, "必须列出未完成的检查项"
    assert any("时长" in c for c in res.deferred_checks)
    assert res.image_decoded is False


# ======================================================================
# 3) 有 FFmpeg → 真解析，通过才 VERIFIED
# ======================================================================
def test_video_verified_when_ffprobe_returns_real_metadata(mp4_bytes, fake_ffmpeg):
    fake_ffmpeg(duration_seconds=18.4, width=720, height=1280, video_codec="h264")
    res = verify_bytes(mp4_bytes, filename="clip.mp4")
    assert res.status == VERIFIED
    assert res.deferred_checks == []
    joined = " ".join(res.notes)
    assert "18.40s" in joined
    assert "720x1280" in joined
    assert "h264" in joined


def test_video_failed_when_ffprobe_cannot_parse(mp4_bytes, fake_ffmpeg):
    """假 mp4 在真 ffprobe 下会解析失败 → 必须 FAILED，不得因为装了 FFmpeg 就放行。"""
    fake_ffmpeg(ok=False, errors=["moov atom not found"])
    res = verify_bytes(mp4_bytes, filename="clip.mp4")
    assert res.status == FAILED
    assert res.ok is False
    assert any("moov atom not found" in e for e in res.errors)


def test_video_without_video_stream_is_failed(mp4_bytes, fake_ffmpeg):
    fake_ffmpeg(ok=False, has_video_stream=False,
                errors=["容器里没有视频流（可能只是音频或损坏文件）"])
    res = verify_bytes(mp4_bytes, filename="clip.mp4")
    assert res.status == FAILED
    assert any("没有视频流" in e for e in res.errors)


def test_short_video_gets_human_review_note(mp4_bytes, fake_ffmpeg):
    fake_ffmpeg(duration_seconds=0.4)
    res = verify_bytes(mp4_bytes, filename="clip.mp4")
    assert res.status == VERIFIED
    assert any("时长偏短" in n for n in res.notes), "过短视频要提示人工确认"


def test_ffmpeg_path_is_passed_through(mp4_bytes, fake_ffmpeg, monkeypatch):
    """显式配置的 ffmpeg_path 必须传到探测层，不能悄悄忽略。"""
    seen = {}

    def _detect(configured_path="", *, use_cache=True, timezone="Asia/Shanghai"):
        seen["path"] = configured_path
        return ff.FfmpegCapability(
            available=True, ffmpeg_path="D:/x/ffmpeg.exe",
            ffprobe_path="D:/x/ffprobe.exe", version="9.0.0",
            version_line="ffmpeg version 9.0.0", source="configured",
        )

    monkeypatch.setattr(ff, "detect", _detect)
    monkeypatch.setattr(ff, "probe_video", lambda *a, **k: ff.VideoProbeResult(
        ok=True, duration_seconds=5.0, width=640, height=360,
        video_codec="h264", has_video_stream=True))

    verify_bytes(mp4_bytes, filename="clip.mp4", ffmpeg_path="D:/x")
    assert seen["path"] == "D:/x"


# ======================================================================
# 4) 图片/其它类型不受 FFmpeg 影响
# ======================================================================
def test_image_still_verified_with_ffmpeg_present(png_bytes, fake_ffmpeg):
    fake_ffmpeg()
    res = verify_bytes(png_bytes, filename="pic.png")
    assert res.status == VERIFIED
    assert res.image_decoded is True


# ======================================================================
# 5) 只有 ffmpeg、没有 ffprobe 时的 stderr 解析（真实样本）
# ======================================================================
FFMPEG_STDERR_SAMPLE = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mp4':
  Metadata:
    major_brand     : isom
    encoder         : Lavf61.1.100
  Duration: 00:00:18.40, start: 0.000000, bitrate: 1206 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv, bt709), 720x1280 [SAR 1:1 DAR 9:16], 1102 kb/s, 30 fps, 30 tbr, 15360 tbn
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 128 kb/s
At least one output file must be specified
"""

FFMPEG_STDERR_INVALID = """\
clip.mp4: Invalid data found when processing input
"""


class _FakeProc:
    def __init__(self, stderr: str, returncode: int = 1):
        self.stdout = b""
        self.stderr = stderr.encode("utf-8")
        self.returncode = returncode


def test_ffmpeg_stderr_parsing_extracts_metadata(monkeypatch):
    monkeypatch.setattr(ff, "_run", lambda cmd, timeout: _FakeProc(FFMPEG_STDERR_SAMPLE))
    res = ff._probe_with_ffmpeg("C:/fake/ffmpeg.exe", "clip.mp4")
    assert res.ok is True
    assert res.duration_seconds == pytest.approx(18.4, abs=0.01)
    assert (res.width, res.height) == (720, 1280)
    assert res.video_codec == "h264"
    assert res.has_audio_stream is True
    assert res.audio_codec == "aac"
    assert "mp4" in res.format_name


def test_ffmpeg_stderr_invalid_data_is_failure(monkeypatch):
    monkeypatch.setattr(ff, "_run", lambda cmd, timeout: _FakeProc(FFMPEG_STDERR_INVALID))
    res = ff._probe_with_ffmpeg("C:/fake/ffmpeg.exe", "clip.mp4")
    assert res.ok is False
    assert any("Invalid data found" in e for e in res.errors)


def test_ffmpeg_stderr_without_video_stream_is_failure(monkeypatch):
    text = (
        "Input #0, mp3, from 'a.mp3':\n"
        "  Duration: 00:00:05.00, start: 0.000000, bitrate: 128 kb/s\n"
        "  Stream #0:0: Audio: mp3, 44100 Hz, mono, fltp, 128 kb/s\n"
    )
    monkeypatch.setattr(ff, "_run", lambda cmd, timeout: _FakeProc(text))
    res = ff._probe_with_ffmpeg("C:/fake/ffmpeg.exe", "a.mp3")
    assert res.ok is False
    assert any("没有视频流" in e for e in res.errors)


# ======================================================================
# 5) 只有 ffmpeg、没有 ffprobe 时的 stderr 解析（真实样本）
# ======================================================================
FFMPEG_STDERR_SAMPLE = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mp4':
  Metadata:
    major_brand     : isom
    encoder         : Lavf61.1.100
  Duration: 00:00:18.40, start: 0.000000, bitrate: 1206 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv, bt709), 720x1280 [SAR 1:1 DAR 9:16], 1102 kb/s, 30 fps, 30 tbr, 15360 tbn
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 128 kb/s
At least one output file must be specified
"""

FFMPEG_STDERR_INVALID = """\
clip.mp4: Invalid data found when processing input
"""


class _FakeProc:
    def __init__(self, stderr: str, returncode: int = 1):
        self.stdout = b""
        self.stderr = stderr.encode("utf-8")
        self.returncode = returncode


def test_ffmpeg_stderr_parsing_extracts_metadata(monkeypatch):
    monkeypatch.setattr(ff, "_run", lambda cmd, timeout: _FakeProc(FFMPEG_STDERR_SAMPLE))
    res = ff._probe_with_ffmpeg("C:/fake/ffmpeg.exe", "clip.mp4")
    assert res.ok is True
    assert res.duration_seconds == pytest.approx(18.4, abs=0.01)
    assert (res.width, res.height) == (720, 1280)
    assert res.video_codec == "h264"
    assert res.has_audio_stream is True
    assert res.audio_codec == "aac"
    assert "mp4" in res.format_name


def test_ffmpeg_stderr_invalid_data_is_failure(monkeypatch):
    monkeypatch.setattr(ff, "_run", lambda cmd, timeout: _FakeProc(FFMPEG_STDERR_INVALID))
    res = ff._probe_with_ffmpeg("C:/fake/ffmpeg.exe", "clip.mp4")
    assert res.ok is False
    assert any("Invalid data found" in e for e in res.errors)


def test_ffmpeg_stderr_without_video_stream_is_failure(monkeypatch):
    text = (
        "Input #0, mp3, from 'a.mp3':\n"
        "  Duration: 00:00:05.00, start: 0.000000, bitrate: 128 kb/s\n"
        "  Stream #0:0: Audio: mp3, 44100 Hz, mono, fltp, 128 kb/s\n"
    )
    monkeypatch.setattr(ff, "_run", lambda cmd, timeout: _FakeProc(text))
    res = ff._probe_with_ffmpeg("C:/fake/ffmpeg.exe", "a.mp3")
    assert res.ok is False
    assert any("没有视频流" in e for e in res.errors)
