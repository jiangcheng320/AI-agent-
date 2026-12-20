"""V3.3.1 §四/§八：视频黑屏 / 静帧 / 帧率的真实检测。

背景：V3.3 报告把这四项列进"本环境不具备，未执行"——
其中**两项是错的**。``blackdetect`` 与 ``freezedetect`` 是 FFmpeg 自带滤镜，
本机 FFmpeg 7.1 完全支持；帧率也一直写在 ``ffmpeg -i`` 的输出里，只是没取。

这组测试锁三件事：
    1. 帧率真的被读出来了（不是 0，也不是写死的默认值）；
    2. 全黑视频与静帧视频真的被检出（反证：拿干净视频不误报）；
    3. ``unverifiable_checks`` 只在**真的扫过**时才缩水——
       没扫成还从清单里去掉，就是假装做过了。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from content_quality.media_checker import check as media_check
from content_quality.models import ReviewContext
from ttauto.writer import ContentDraft

VIDEO_DIR = Path(__file__).resolve().parents[1] / "data" / "_v33_video"

pytestmark = pytest.mark.skipif(
    not (VIDEO_DIR / "ok.mp4").exists(),
    reason="测试视频未生成（先跑 scripts/verify_video_capability_v33.py）",
)


@pytest.fixture(autouse=True)
def _no_real_ffmpeg():
    """**覆盖** conftest 里的同名 fixture：本模块必须用真实 FFmpeg。

    conftest 默认禁掉真实 FFmpeg，理由是"装了 FFmpeg 的机器结论会变，测试不可复现"。
    这个理由对绝大多数用例成立，但对这一组**不成立**：

        这里要验证的恰恰是"FFmpeg 真的能检测出黑屏/静帧"。
        用假 FFmpeg 去测，等于把断言写在自己的桩上，什么也证明不了。

    保证可复现的方式不是禁掉工具，而是：
        * 测试素材是 lavfi 合成的固定文件（`data/_v33_video/`，带 SHA256 清单）；
        * 没有 FFmpeg 的机器整组 skip（见上面的 pytestmark / requires_ffmpeg），
          不是"假装通过"。
    """
    yield


def _ffmpeg_available() -> bool:
    try:
        from ttauto.media import ffmpeg as ff
        return bool(ff.detect("").available)
    except Exception:                       # noqa: BLE001
        return False


requires_ffmpeg = pytest.mark.skipif(not _ffmpeg_available(), reason="FFmpeg 不可用")


def _ctx(path: Path, media_type: str = "video") -> ReviewContext:
    d = ContentDraft(content_type="video", title="一二三四五六七八九十",
                     body="口播内容" * 40)
    try:
        size = path.stat().st_size
    except OSError:                    # 「文件不存在」本身也是被测场景之一
        size = 0
    asset = SimpleNamespace(
        asset_id="a" * 8, media_type=media_type, local_path=str(path),
        sha256="b" * 64, size_bytes=size, source_url="",
        rights_status="owned", verification_status="VERIFIED",
        usage_restrictions="")
    return ReviewContext(
        content_id="c-v331-video", content_type="video", version=1, draft=d,
        topic={}, generation={}, assets=[asset],
        media_required=True, media_ready=True, requires_video=True,
        extra={"ai_label_applied": True})


def _codes(res) -> list[str]:
    return [f.code for f in res.findings]


# ---------------------------------------------------------------------------
# 帧率：V3.3 明确记过"数据就在眼前，代码没伸手"
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_v331_probe_reads_real_frame_rate():
    from ttauto.media import ffmpeg as ff
    res = ff.probe_video(VIDEO_DIR / "ok.mp4")
    assert res.ok is True
    assert res.fps > 0, "帧率没读出来——这就是 V3.3 记的那一笔"
    assert res.fps == pytest.approx(30.0, abs=0.5)

    res25 = ff.probe_video(VIDEO_DIR / "noaudio.mp4")
    assert res25.fps == pytest.approx(25.0, abs=0.5), "不同帧率要读出不同值，不能是常数"


# ---------------------------------------------------------------------------
# 全黑视频：V3.3 时 probe.ok=True 且零警告 —— 等于没检测
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_v331_all_black_video_is_detected():
    res = media_check(_ctx(VIDEO_DIR / "black.mp4"))
    codes = _codes(res)
    assert "VIDEO_ALL_BLACK" in codes, f"全黑视频没被检出：{codes}"

    scan = res.data["video_scan"]
    assert scan["done"] == scan["total"] == 1


@requires_ffmpeg
def test_v331_static_video_is_flagged_as_frozen():
    res = media_check(_ctx(VIDEO_DIR / "static.mp4"))
    codes = _codes(res)
    assert "VIDEO_FROZEN" in codes, f"静帧视频没被检出：{codes}"
    # 静帧刻意只给 MINOR：静态镜头在真实内容里很常见，不该直接阻断
    sev = {f.code: f.severity for f in res.findings}
    assert sev["VIDEO_FROZEN"] == "minor"


# ---------------------------------------------------------------------------
# 反证：干净视频不能误报
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_v331_clean_video_has_no_black_or_freeze_finding():
    res = media_check(_ctx(VIDEO_DIR / "ok720.mp4"))
    codes = _codes(res)
    assert "VIDEO_ALL_BLACK" not in codes
    assert "VIDEO_PARTIAL_BLACK" not in codes
    assert "VIDEO_FROZEN" not in codes, f"干净视频被判静帧，说明阈值有问题：{codes}"


# ---------------------------------------------------------------------------
# 清单诚实性：扫过才缩水，没扫就该留着
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_v331_unverifiable_list_shrinks_only_after_real_scan():
    res = media_check(_ctx(VIDEO_DIR / "ok720.mp4"))
    unver = res.data["unverifiable_checks"]
    assert "video_black_frame" not in unver, "已经真的扫过了，不该再报未执行"
    assert "video_freeze" not in unver
    assert "video_av_sync" in unver, "音画同步确实没做，必须保留"
    assert "video_cover_consistency" in unver


def test_v331_missing_file_keeps_black_freeze_in_unverifiable():
    """文件不存在 → 没扫成 → 黑屏/静帧必须仍然出现在"未执行"清单里。"""
    res = media_check(_ctx(VIDEO_DIR / "no-such-file.mp4"))
    unver = res.data["unverifiable_checks"]
    assert "video_black_frame" in unver
    assert "video_freeze" in unver
    assert res.data["video_scan"]["done"] == 0
