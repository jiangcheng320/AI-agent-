# -*- coding: utf-8 -*-
"""S.6 视频合成：新增 media/producer.py 的专项验收。

覆盖：
    * 受控调用能产出 1 个 probe_video 可解析、scan_video_quality 无 black/freeze 的 mp4；
    * TTS 未配置失败关闭；
    * 合成逻辑不塞进 ffmpeg.py；
    * 不放宽 require_media_for；
    * 没有合格素材的视频不能进自动真实发布路径；
    * 权益/未知授权不改标、不放行。
既有断言不放宽。不打开运行开关，不接未授权 TTS 后端。
"""
from __future__ import annotations

import inspect
import subprocess
from pathlib import Path

import pytest

from ttauto.media import ffmpeg as ff
from ttauto.media.producer import (
    FailClosedSpeechSource,
    FFmpegRequiredError,
    LocalAudioSpeechSource,
    ProducerError,
    QualityFailedError,
    TTSNotConfiguredError,
    VideoProducer,
    main as producer_main,
    produce_video,
)
from ttauto.queue import QUALITY_PASSED, READY
from ttauto.writer import VIDEO


# 覆盖 conftest 的默认禁用：本模块部分用例必须用真实 FFmpeg。
# 需要「FFmpeg 不可用」的用例在测试内显式 stub detect。
@pytest.fixture(autouse=True)
def _no_real_ffmpeg():
    yield


def _ffmpeg_available() -> bool:
    try:
        ff.reset_cache()
        return bool(ff.detect("", use_cache=False).available)
    except Exception:  # noqa: BLE001
        return False


requires_ffmpeg = pytest.mark.skipif(
    not _ffmpeg_available(), reason="FFmpeg 不可用，S.6 真合成用例跳过（不是假装通过）"
)


def _cap():
    ff.reset_cache()
    cap = ff.detect("", use_cache=False)
    assert cap.available and cap.ffmpeg_path, cap.error or "FFmpeg 不可用"
    return cap


def _make_sine(dest: Path, duration: float = 2.5) -> Path:
    cap = _cap()
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        cap.ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration:.3f}",
        "-c:a", "aac", "-b:a", "96k",
        str(dest),
    ]
    kwargs = {"capture_output": True, "timeout": 30, "check": False}
    proc = subprocess.run(cmd, **kwargs)
    assert proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 100, (
        (proc.stderr or b"").decode("utf-8", errors="replace")[:400]
    )
    return dest


def _make_black_clip(dest: Path, duration: float = 2.0) -> Path:
    cap = _cap()
    dest = Path(dest)
    cmd = [
        cap.ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=black:s=720x1280:r=30:d={duration:.3f}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-an",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
    assert proc.returncode == 0 and dest.is_file()
    return dest


# ======================================================================
# 1) 验收：受控调用产出可解析且无 black/freeze 的 mp4
# ======================================================================
@requires_ffmpeg
def test_produce_controlled_mp4_probe_ok_no_black_freeze(tmp_path):
    audio = _make_sine(tmp_path / "voice.m4a", duration=2.5)
    out = tmp_path / "s6_accept.mp4"
    cover = tmp_path / "s6_accept.jpg"
    result = produce_video(
        "阶段S6视频合成验收口播",
        out,
        work_dir=tmp_path / "work",
        speech_source=LocalAudioSpeechSource(audio),
        cover_output=cover,
        diagnostic_only=True,
    )
    assert result.ok is True
    assert result.diagnostic_only is True
    assert result.to_dict()["publish_authorized"] is False
    assert Path(result.video_path).is_file()
    assert Path(result.video_path).stat().st_size > 1000
    assert out.is_file()

    probe = ff.probe_video(out)
    assert probe.ok is True, probe.errors
    assert probe.has_video_stream is True
    assert probe.duration_seconds > 1.0
    assert probe.width > 0 and probe.height > 0

    scan = ff.scan_video_quality(out)
    assert scan.ran is True and scan.ok is True, scan.error
    assert scan.black_segments == [], f"不应有黑屏：{scan.to_dict()}"
    assert scan.freeze_segments == [], f"不应有静帧：{scan.to_dict()}"
    assert result.scan.get("black_segments") == []
    assert result.scan.get("freeze_segments") == []

    assert Path(result.cover_path).is_file()
    assert Path(result.cover_path).stat().st_size > 100
    assert Path(result.subtitle_path).is_file()
    assert result.subtitle_timing_mode == "estimated_character_weighted"
    assert result.subtitle_cue_count >= 1
    assert result.to_dict()["speech_alignment_verified"] is False


@requires_ffmpeg
def test_produce_with_clip_editing_also_passes_quality(tmp_path):
    """剪辑路径：用 lavfi 动态素材作为输入剪辑，同样必须通过质检。"""
    cap = _cap()
    clip = tmp_path / "clip.mp4"
    cmd = [
        cap.ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=640x480:rate=25:duration=2.0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-an",
        str(clip),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
    assert proc.returncode == 0, (proc.stderr or b"").decode("utf-8", errors="replace")[:400]
    audio = _make_sine(tmp_path / "voice.m4a", duration=2.2)
    out = tmp_path / "s6_edit.mp4"
    result = produce_video(
        "剪辑路径口播",
        out,
        work_dir=tmp_path / "work",
        speech_source=LocalAudioSpeechSource(audio),
        clips=[clip],
        diagnostic_only=True,
    )
    assert result.ok is True
    probe = ff.probe_video(out)
    assert probe.ok is True
    scan = ff.scan_video_quality(out)
    assert scan.ran is True and not scan.black_segments and not scan.freeze_segments


# ======================================================================
# 2) TTS 未配置 / 工具缺失：失败关闭
# ======================================================================
def test_tts_unconfigured_fails_closed(tmp_path):
    with pytest.raises(TTSNotConfiguredError, match="TTS 未配置"):
        produce_video(
            "未配置不得合成",
            tmp_path / "no.mp4",
            work_dir=tmp_path / "work",
        )
    assert not (tmp_path / "no.mp4").exists()


def test_default_producer_uses_fail_closed_speech_source():
    producer = VideoProducer()
    assert isinstance(producer.speech_source, FailClosedSpeechSource)
    with pytest.raises(TTSNotConfiguredError):
        producer.speech_source.render("x", Path("unused.m4a"))


def test_cli_without_tts_audio_fails_closed(tmp_path):
    rc = producer_main([
        "--text", "未配置应失败",
        "--out", str(tmp_path / "cli.mp4"),
        "--work-dir", str(tmp_path / "work"),
    ])
    assert rc != 0
    assert not (tmp_path / "cli.mp4").exists()


def test_ffmpeg_missing_fails_closed(tmp_path, monkeypatch):
    audio = tmp_path / "voice.m4a"
    audio.write_bytes(b"not-a-real-audio")

    def _unavailable(configured_path="", *, use_cache=True, timezone="Asia/Shanghai"):
        return ff.FfmpegCapability(available=False, error="测试：FFmpeg 不可用")

    monkeypatch.setattr(ff, "detect", _unavailable)
    monkeypatch.setattr(
        ff,
        "probe_audio",
        lambda *a, **k: ff.AudioProbeResult(
            ok=True, duration_seconds=2.5, has_audio_stream=True, audio_codec="aac"
        ),
    )
    with pytest.raises((FFmpegRequiredError, ProducerError), match="FFmpeg"):
        produce_video(
            "无工具不得合成",
            tmp_path / "no.mp4",
            work_dir=tmp_path / "work",
            speech_source=LocalAudioSpeechSource(audio),
            diagnostic_only=True,
        )


@requires_ffmpeg
def test_black_clip_is_rejected_by_quality_gate(tmp_path):
    """不得用黑屏混过质检：输入全黑素材时必须失败关闭。"""
    black = _make_black_clip(tmp_path / "black.mp4", duration=2.0)
    audio = _make_sine(tmp_path / "voice.m4a", duration=2.0)
    with pytest.raises((QualityFailedError, ProducerError)):
        produce_video(
            "黑屏应被拒绝",
            tmp_path / "bad.mp4",
            work_dir=tmp_path / "work",
            speech_source=LocalAudioSpeechSource(audio),
            clips=[black],
            diagnostic_only=True,
        )


# ======================================================================
# 3) 合成逻辑不塞进 ffmpeg.py；不接入调度器 / Publisher
# ======================================================================
def test_composition_logic_not_in_ffmpeg_py():
    src = inspect.getsource(ff)
    # 现有探测/质检可以出现 blackdetect；合成语义不得出现。
    assert "def produce" not in src
    assert "def produce_video" not in src
    assert "filter_complex" not in src
    assert "subtitles=" not in src
    assert "testsrc2" not in src
    assert "libx264" not in src
    assert "edge_tts" not in src
    producer_src = inspect.getsource(VideoProducer)
    assert "subtitles=" in producer_src or "subtitles" in producer_src
    assert "libx264" in producer_src


def test_producer_not_wired_into_scheduler_or_publisher():
    root = Path(__file__).resolve().parents[1]
    needles = (
        "ttauto.media.producer",
        "media.producer",
        "VideoProducer",
        "produce_video",
        "render_video_order",
        "LocalAudioSpeechSource",
    )
    targets = []
    for rel in ("ttauto",):
        base = root / rel
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if path.name == "producer.py":
                continue
            if "media" in path.parts and path.name == "producer.py":
                continue
            targets.append(path)
    hits = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        if path == root / "ttauto" / "media" / "video_order.py":
            # Only the explicit reviewed work-order entry may invoke the renderer.
            import ast
            tree = ast.parse(text)
            entry, = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                      and n.name == "render_video_order"]
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                     and isinstance(n.func, ast.Name) and n.func.id == "produce_video"]
            assert len(calls) == 1 and calls[0] in list(ast.walk(entry))
            tree.body.remove(entry)
            text = ast.unparse(tree)
        for needle in needles:
            if needle in text:
                hits.append(f"{path.relative_to(root)}:{needle}")
    assert hits == [], f"不得把合成接到调度器/发布/其它模块：{hits}"


def test_producer_does_not_import_unauthorized_tts():
    import ast
    from ttauto.media import producer as producer_mod

    tree = ast.parse(Path(producer_mod.__file__).read_text(encoding="utf-8"))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module.split(".")[0])
    forbidden = {"edge_tts", "elevenlabs", "azure", "boto3", "openai"}
    assert not (forbidden & set(imported)), imported


# ======================================================================
# 4) 不放宽 require_media_for；无合格素材的视频不得进入真实发布路径
# ======================================================================
def test_require_media_for_not_relaxed(media_service, pipeline_env):
    assert list(media_service.require_media_for) == ["article", "video"]
    assert media_service.requires_media("article") is True
    assert media_service.requires_media("video") is True
    env = pipeline_env
    assert list(env["media"].require_media_for) == ["article", "video"]
    assert env["media"].requires_media("video") is True
    cfg = env["config"]
    media_cfg = getattr(cfg, "media", cfg)
    require = list(getattr(media_cfg, "require_media_for", ["article", "video"]))
    # 临时 fixture 配置可能省略该项而走 MediaService 默认值；默认仍必须是二者。
    assert "article" in require or list(env["media"].require_media_for) == ["article", "video"]
    assert "video" in list(env["media"].require_media_for)
    assert bool(getattr(media_cfg, "download_enabled", False)) is False
    pub = getattr(cfg, "publisher", None)
    assert bool(getattr(pub, "enabled", False)) is False
    app = getattr(cfg, "app", None)
    assert str(getattr(app, "mode", "dry_run")) == "dry_run"


def test_video_without_qualified_media_not_ready_for_real_publish(pipeline_env, seed):
    env = pipeline_env
    assert env["media"].requires_media("video") is True
    task = seed(env["queue"], trend_id="t-s6-video-blocked")
    outcome = env["pipeline"].run_for_task(task.task_id, VIDEO)
    stored = env["queue"].get_task(task.task_id)
    assert outcome.ok is False
    assert outcome.final_status != READY
    assert stored.status != READY
    assert stored.status != "published"
    assert env["media"].readiness("t-s6-video-blocked").has_candidate is False
    # 若走过质量闸门，应停在 QUALITY_PASSED（等素材），不得放行真实发布。
    if outcome.stage == "media":
        assert outcome.final_status == QUALITY_PASSED
        assert stored.status == QUALITY_PASSED
    pub = getattr(env["config"], "publisher", None)
    assert bool(getattr(pub, "enabled", False)) is False


# ======================================================================
# 5) 权益闸门：未知授权不改标、不放行；平台图只登记链接
# ======================================================================
def test_unknown_rights_not_relabeled_or_released(media_service, png_bytes, tmp_path):
    result = media_service.import_asset(
        source_url="https://cdn.example.com/hot-unknown.jpg",
        media_type="image",
        trend_id="t-s6-unknown",
        rights_status="unknown",
        data=png_bytes,
        filename="hot-unknown.jpg",
    )
    assert result.saved_file is False
    assert result.record.rights_status == "unknown"
    assert result.record.local_path is None
    assert result.record.publish_candidate is False
    media_dir = tmp_path / "media"
    assert not media_dir.exists() or not any(p.is_file() for p in media_dir.rglob("*"))


def test_five_unknown_hot_images_stay_blocked(media_service, png_bytes, tmp_path):
    """库存形态：5 张 rights=unknown 的热榜图不得被改标记、不得被放行。"""
    for i in range(5):
        result = media_service.import_asset(
            source_url=f"https://p3-sign.toutiaoimg.com/hot-{i}.jpeg",
            media_type="image",
            trend_id="t-s6-hot5",
            rights_status="unknown",
            data=png_bytes,
            filename=f"hot-{i}.jpeg",
        )
        assert result.record.rights_status == "unknown"
        assert result.record.publish_candidate is False
        assert result.saved_file is False
        assert result.record.local_path is None
    readiness = media_service.readiness("t-s6-hot5")
    assert readiness.has_candidate is False
    assert all(a.rights_status == "unknown" for a in readiness.blocked)
    assert not any(getattr(a, "publish_candidate", False) for a in readiness.blocked)
    media_dir = tmp_path / "media"
    assert not media_dir.exists() or not any(p.is_file() for p in media_dir.rglob("*"))


def test_platform_cover_still_link_only_for_video_task(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"], trend_id="t-s6-platform")
    env["pipeline"].run_for_task(task.task_id, VIDEO)
    assets = env["registry"].list_by_trend("t-s6-platform")
    assert assets
    for asset in assets:
        assert asset.rights_status == "unknown"
        assert asset.local_path is None
        assert asset.publish_candidate is False


@requires_ffmpeg
def test_no_implicit_test_pattern_v2(tmp_path):
    audio = _make_sine(tmp_path / "voice.m4a")
    out = tmp_path / "draft.mp4"
    with pytest.raises(ProducerError, match="explicit clip review and registry required"):
        produce_video("无素材不得回退", out, work_dir=tmp_path / "work",
                      speech_source=LocalAudioSpeechSource(audio))
    assert not out.exists()


def test_existing_output_not_overwritten_v2(tmp_path):
    out = tmp_path / "draft.mp4"
    out.write_bytes(b"keep")
    with pytest.raises(ProducerError, match="must be new"):
        produce_video("不得覆盖", out, work_dir=tmp_path / "work")
    assert out.read_bytes() == b"keep"


def test_espeak_diagnostic_gate_v2(tmp_path):
    from ttauto.media.offline_speech import LocalEspeakSpeechSource
    engine = tmp_path / "engine"
    engine.touch()
    out = tmp_path / "draft.mp4"
    with pytest.raises(ProducerError, match="诊断模式"):
        produce_video("测试", out, work_dir=tmp_path / "work",
                      speech_source=LocalEspeakSpeechSource(engine))
    assert not out.exists()
    assert not (tmp_path / "work" / "speech.wav").exists()
