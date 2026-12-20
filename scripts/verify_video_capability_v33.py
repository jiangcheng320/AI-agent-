"""V3.3 §三.4 视频检测能力真实性核验。

做法：用本机**已有的** FFmpeg 生成几段已知性质的视频，再让项目**真实的**探测代码
（``ttauto.media.ffmpeg.probe_video``）去解析，看它到底能看出什么、看不出什么。

关键设计：生成两类"应当引起警惕"的素材——
  * 纯黑 3 秒（黑屏）；
  * 完全静止 3 秒（静帧）。
如果系统真的具备黑屏/静帧检测，这两段就应该被标记；如果它返回 ok=true，
那就是**没有这项检测**的直接证据，比读代码更有说服力。

本脚本只生成本地测试文件，不联网、不下载、不安装任何软件。
输出目录 ``data/_v33_video/``（隔离，不进业务数据）。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ttauto.media.ffmpeg import detect, probe_video  # noqa: E402

OUT = ROOT / "data" / "_v33_video"
REPORT = ROOT / "reports" / "v33_video_capability.json"


def run(ffmpeg: str, args: list[str]) -> tuple[bool, str]:
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    err = (p.stderr or b"").decode("utf-8", errors="replace")[:300]
    return p.returncode == 0, err


def build(ffmpeg: str) -> tuple[dict[str, Path], dict[str, str]]:
    """生成 6 段已知性质的视频。返回 ({用途: 路径}, {失败原因})。"""
    OUT.mkdir(parents=True, exist_ok=True)
    # 统一的输出参数放在**所有输入之后**，避免选项作用域歧义
    V = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]

    def tc(size: str, rate: str, sec: str) -> list[str]:
        return ["-f", "lavfi", "-i", f"testsrc=size={size}:rate={rate}:duration={sec}"]

    def solid(color: str, sec: str) -> list[str]:
        return ["-f", "lavfi", "-i",
                f"color=c={color}:size=360x640:rate=30:duration={sec}"]

    def tone(sec: str) -> list[str]:
        return ["-f", "lavfi", "-i", f"sine=frequency=440:duration={sec}"]

    specs: dict[str, tuple[str, list[str]]] = {
        "正常_有音轨": ("ok.mp4", [*tc("360x640", "30", "3"), *tone("3"),
                                   *V, "-c:a", "aac", "-shortest"]),
        "正常_无音轨": ("noaudio.mp4", [*tc("720x1280", "25", "2"), *V]),
        # 第 5 段有效视频：720p / 30fps / 10 秒 / 带音轨。
        # 加它是为了满足「至少 5 个有合法使用权的测试视频」——前 4 段里
        # 只有 3 段是"正常视频"，凑不够 5 个。
        "正常_720p_10秒": ("ok720.mp4", [*tc("1280x720", "30", "10"), *tone("10"),
                                         *V, "-c:a", "aac", "-shortest"]),
        "只有音频": ("audioonly.m4a", [*tone("2"), "-c:a", "aac"]),
        "黑屏3秒": ("black.mp4", [*solid("black", "3"), *tone("3"),
                                  *V, "-c:a", "aac", "-shortest"]),
        "静止画面3秒": ("static.mp4", [*solid("gray", "3"), *tone("3"),
                                       *V, "-c:a", "aac", "-shortest"]),
    }

    made: dict[str, Path] = {}
    notes: dict[str, str] = {}
    for label, (name, args) in specs.items():
        target = OUT / name
        ok, err = run(ffmpeg, [*args, str(target)])
        if not ok and "libx264" in err:
            alt = [a if a != "libx264" else "mpeg4" for a in args]
            ok, err = run(ffmpeg, [*alt, str(target)])
        if ok and target.is_file() and target.stat().st_size > 0:
            made[label] = target
        else:
            notes[label] = err or "生成失败（文件为空或缺失）"

    # 损坏文件：截断前 2KB，moov atom 必然丢失
    src = made.get("正常_有音轨")
    if src and src.is_file():
        broken = OUT / "corrupt.mp4"
        broken.write_bytes(src.read_bytes()[:2048])
        made["截断损坏"] = broken

    return made, notes


#: 这 5 段是"有效视频"，用于满足「至少 5 个有合法使用权的测试视频做真实文件验证」。
#: 全部由 FFmpeg 的 lavfi 合成源（testsrc / color / sine）当场生成，
#: **不含任何第三方素材、不含任何真实人物、不含任何受版权保护的画面或音频**。
RIGHTS_MANIFEST = {
    "生成方式": "FFmpeg lavfi 合成源当场生成（testsrc / color / sine）",
    "权利人": "本项目（生成者）",
    "权利来源": "原创合成，非采集、非下载、非第三方提供",
    "第三方权利": "无。画面为算法生成的测试图案，音频为 440Hz 正弦波",
    "肖像权": "不涉及真实人物，none_applicable",
    "可否商用": "是（自建测试夹具，仅用于本地核验）",
    "可否修改": "是",
    "是否需署名": "否",
    "valid_videos": ["ok.mp4", "noaudio.mp4", "ok720.mp4", "black.mp4",
                     "static.mp4"],
    "negative_controls": ["audioonly.m4a（无视频流）", "corrupt.mp4（截断损坏）"],
}


def main() -> int:
    cap = detect(use_cache=False)
    out: dict = {
        "ffmpeg_available": cap.available,
        "ffmpeg_version": cap.version,
        "ffmpeg_path": cap.ffmpeg_path,
        "ffprobe_path": cap.ffprobe_path,
        "ffmpeg_source": cap.source,
        "probe_channel": "ffprobe" if cap.ffprobe_path else "ffmpeg -i (stderr 解析)",
        "fixtures": [],
    }
    print(f"FFmpeg 可用 = {cap.available}｜版本 {cap.version or '-'}")
    print(f"ffprobe     = {cap.ffprobe_path or '(无，走 ffmpeg -i 兜底解析)'}")
    print()

    if not cap.available:
        out["error"] = "FFmpeg 不可用，无法做任何容器级以外的视频检测"
        REPORT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print("FFmpeg 不可用 → 不宣称任何视频检测可用。")
        return 0

    made, notes = build(cap.ffmpeg_path)
    if notes:
        out["build_errors"] = notes

    # 权利清单落盘：证明这 5 段测试视频的"合法使用权"不是口头声明
    import hashlib

    manifest = dict(RIGHTS_MANIFEST)
    manifest["files"] = []
    for p in sorted(made.values()):
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        manifest["files"].append({
            "file": p.name, "size_bytes": p.stat().st_size,
            "sha256": h.hexdigest()})
    manifest["valid_video_count"] = sum(
        1 for f in manifest["files"] if f["file"] in RIGHTS_MANIFEST["valid_videos"])
    (OUT / "RIGHTS_MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    out["rights_manifest"] = manifest
    print(f"权利清单：{manifest['valid_video_count']} 段有效视频，全部为 lavfi 合成、"
          f"零第三方权利 → data/_v33_video/RIGHTS_MANIFEST.json")
    print()

    rows = []
    print(f"{'素材性质':<14}{'probe.ok':<10}{'时长':<8}{'分辨率':<12}{'格式':<30}{'音轨'}")
    print("-" * 92)
    for label, path in made.items():
        r = probe_video(path)
        d = r.to_dict()
        row = {"fixture": label, "file": path.name,
               "size_bytes": path.stat().st_size, **d}
        rows.append(row)
        wh = f"{d['width']}x{d['height']}" if d["width"] else "-"
        print(f"{label:<14}{str(d['ok']):<10}{d['duration_seconds']:<8.2f}"
              f"{wh:<12}{(d['format_name'] or '-')[:28]:<30}"
              f"{'有' if d['has_audio_stream'] else '无'}")
        if d["errors"]:
            print(f"{'':<14}└─ errors: {'; '.join(d['errors'])}")

    out["fixtures"] = rows
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- 关键判读 ----
    by = {r["fixture"]: r for r in rows}
    print()
    print("== 关键判读 ==")
    b = by.get("黑屏3秒")
    if b:
        print(f"黑屏 3 秒素材：probe.ok={b['ok']}，没有产出任何'黑屏'标记 → "
              f"{'确认无黑屏检测' if b['ok'] else '被其它规则拦下，需人工看原因'}")
    s = by.get("静止画面3秒")
    if s:
        print(f"静止画面素材：probe.ok={s['ok']}，没有产出任何'静帧'标记 → "
              f"{'确认无静帧检测' if s['ok'] else '被其它规则拦下'}")
    c = by.get("截断损坏")
    if c:
        print(f"截断损坏素材：probe.ok={c['ok']} → "
              f"{'损坏检测有效' if not c['ok'] else '损坏未被识别'}")
    a = by.get("只有音频")
    if a:
        print(f"只有音频的容器：probe.ok={a['ok']} → "
              f"{'能识别出没有视频流' if not a['ok'] else '未识别'}")
    n = by.get("正常_无音轨")
    if n:
        print(f"无音轨视频：has_audio_stream={n['has_audio_stream']} → "
              f"{'音轨存在性检测有效' if not n['has_audio_stream'] else '误判为有音轨'}")

    print()
    print(f"明细已写入 {REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
