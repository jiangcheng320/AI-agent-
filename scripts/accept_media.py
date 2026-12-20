"""素材验收脚本：FFmpeg 深度校验 + 权益闸门（§九 B-001 / B-003）。

做两件互相对照的事，用**真实视频文件**跑，不用假数据：

    1. ``rights=unknown``（平台 CDN 抓到的素材）→ 只登记来源，不落盘、不进候选；
    2. ``rights=licensed`` + 授权依据 → 落盘 + FFmpeg 深度校验 → 状态 VERIFIED。

用法：

    python scripts/accept_media.py                # 自动用 FFmpeg 生成一段测试视频
    python scripts/accept_media.py --video x.mp4  # 用你自己的视频文件

全程在临时目录里跑，不碰 data/tasks.db、不碰 data/media。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ttauto.media import MediaRegistry, MediaService          # noqa: E402
from ttauto.media import ffmpeg as ffmpeg_probe               # noqa: E402


def _make_test_video(dest: Path, seconds: int = 3) -> Path:
    """用检测到的 ffmpeg 现场生成一段带音轨的 mp4。"""
    cap = ffmpeg_probe.detect("", use_cache=False)
    if not cap.available:
        raise SystemExit("FFmpeg 不可用，无法生成测试视频：\n" + "\n".join(
            ffmpeg_probe.doctor_lines()))
    cmd = [
        cap.ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc=size=360x640:rate=15:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=180)
    if proc.returncode != 0:
        raise SystemExit("生成测试视频失败："
                         + (proc.stderr or b"").decode("utf-8", "replace")[:400])
    return dest


def _row(name: str, result) -> dict:
    rec = result.record
    return {
        "scene": name,
        "asset_id": rec.asset_id,
        "rights": rec.rights_status,
        "download_status": rec.download_status,
        "verification_status": rec.verification_status,
        "saved_file": result.saved_file,
        "publish_candidate": rec.publish_candidate,
        "block_reason": rec.failure_reason or "",
        "notes": rec.verification_notes or "",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="素材验收：FFmpeg + 权益闸门")
    ap.add_argument("--video", default=None, help="待测试的视频文件（默认自动生成）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="ttauto_media_accept_"))
    media_dir = work / "media"
    media_dir.mkdir(parents=True, exist_ok=True)

    registry = MediaRegistry(work / "media.db", timezone="Asia/Shanghai")
    registry.init_db()
    service = MediaService(
        registry, media_dir=media_dir,
        max_file_size_mb=50, timezone="Asia/Shanghai",
    )

    video = Path(args.video) if args.video else _make_test_video(work / "accept_clip.mp4")
    if not video.is_file():
        raise SystemExit(f"视频文件不存在：{video}")

    cap = ffmpeg_probe.detect("", use_cache=False)

    rows = []
    # ① 平台 CDN 素材：publicly accessible ≠ licensed
    r1 = service.import_asset(
        source_url="https://p3-sign.toutiaoimg.com/example/clip.mp4",
        media_type="video", trend_id="accept-trend-1",
        rights_status="unknown", source_platform="toutiao_cdn",
        local_file=video, filename=video.name,
    )
    rows.append(_row("rights=unknown（平台 CDN）", r1))

    # ② 有授权依据的素材：允许落盘 + 深度校验
    r2 = service.import_asset(
        source_url="https://example.com/licensed/clip.mp4",
        media_type="video", trend_id="accept-trend-1",
        rights_status="licensed",
        license_evidence="CC BY 4.0，授权书编号 ACCEPT-2026-001（验收用假夹具）",
        usage_restrictions="署名后可商用",
        source_platform="user_provided",
        local_file=video, filename=video.name,
    )
    rows.append(_row("rights=licensed + 授权依据", r2))

    readiness = service.readiness("accept-trend-1")
    payload = {
        "ffmpeg": cap.to_dict(),
        "rows": rows,
        "readiness": readiness.to_dict(),
        "media_dir_files": sorted(p.name for p in media_dir.rglob("*") if p.is_file()),
        "work_dir": str(work),
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("== FFmpeg ==")
        print(cap.summary())
        print(f"来源：{cap.source}    ffprobe：{cap.ffprobe_path or '（无，改用 ffmpeg -i 解析）'}")
        print("\n== 素材登记与校验 ==")
        for r in rows:
            print(f"[{r['scene']}]")
            print(f"  rights={r['rights']}  download={r['download_status']}  "
                  f"verify={r['verification_status'] or '-'}  "
                  f"saved_file={r['saved_file']}  candidate={r['publish_candidate']}")
            if r["notes"]:
                print(f"  校验说明：{r['notes'][:160]}")
            if r["block_reason"]:
                print(f"  阻塞原因：{r['block_reason'][:120]}")
        print(f"\n可发布候选：{readiness.to_dict()['candidate_count']} / "
              f"共 {readiness.to_dict()['total']} 条")
        print(f"落盘文件：{len(payload['media_dir_files'])} 个")
        print(f"\n临时工作目录（可删）：{work}")

    # ---- 断言：这才是「验收」而不是「打印日志」 ----
    problems = []
    if not cap.available:
        problems.append("FFmpeg 不可用，视频深度校验无法完成")
    if rows[0]["saved_file"] or rows[0]["publish_candidate"]:
        problems.append("rights=unknown 的素材竟然落盘/进入候选")
    if rows[0]["rights"] != "unknown":
        problems.append("rights=unknown 未被如实记录")
    if not rows[1]["saved_file"]:
        problems.append("有授权依据的素材没有落盘")
    if cap.available and rows[1]["verification_status"] != "VERIFIED":
        problems.append(f"有 FFmpeg 时视频校验应为 VERIFIED，实际 {rows[1]['verification_status']}")
    if not cap.available and rows[1]["verification_status"] != "DEFERRED":
        problems.append("没有 FFmpeg 时视频状态必须是 DEFERRED")
    if not rows[1]["publish_candidate"]:
        problems.append("有授权的合格视频没有进入发布候选")

    registry.close()
    if problems:
        print("\n验收未通过：")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("\n验收通过：权益闸门与 FFmpeg 深度校验都按规则工作。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
