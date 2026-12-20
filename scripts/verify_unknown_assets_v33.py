"""V3.3 §四 核验：逐条核查 5 条 rights_status=unknown 素材的授权缺口。

要求逐条给出：素材 ID、文件路径、文件哈希、来源、作者/权利人、授权文件、
商用许可、修改许可、转载/再分发许可。

**缺什么就写"未记录"，不推测、不补全。**

## 能拿到什么证据，就拿什么证据

只发 HEAD 太浅 —— 它只能回答"这个 URL 现在还通不通"。本轮加三样**真实探测**：

1. **内存取字节 + 算 SHA256**：不落盘、不改任何原始素材文件，
   但能证明"此刻这个 URL 究竟返回了什么字节"。将来内容被换掉，有这个哈希可比对。
2. **扫 EXIF/IPTC 版权字段**：`Artist` / `Copyright` / `ImageDescription` / `Software`。
   如果图里有 `Copyright`，至少知道权利人是谁（**但仍然不等于有许可**）。
   如果没有，那"作者未记录"就是硬结论，不是我们偷懒。
3. **解析签名 URL 的 `x-expires`**：头条 CDN 给的是**带签名、会过期**的地址。
   连"公开可访问"都是有期限的，这件事本身就是"不是授权"的旁证。

**取得到 ≠ 有授权**：`url_still_fetchable` 与 `has_license` 是两个永远独立的字段。

用法：
    python scripts/verify_unknown_assets_v33.py [--json] [--write]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

#: 授权判定必须的字段 → 中文名（顺序即报告列顺序）
#: 前 5 项来自 §四 原始要求；后 7 项是 12 个新列里可核验的部分。
LICENSE_FIELDS = (
    ("rights_holder", "作者/权利人"),
    ("license_document_path", "授权文件"),
    ("allowed_uses", "允许用途（含商用/修改/转载）"),
    ("license_type", "许可类型"),
    ("license_source", "许可取得方式"),
    ("license_valid_from", "授权生效日"),
    ("license_valid_until", "授权到期日"),
    ("license_territory", "授权地域"),
    ("attribution_required", "是否要求署名"),
    ("attribution_text", "署名文本"),
    ("portrait_rights_status", "肖像权状态"),
    ("license_document_sha256", "授权文件哈希"),
)

#: 迁移前的 19 个旧列（用于判断"旧字段里有没有等价信息"）
LEGACY_FIELDS = ("rights_status", "license_evidence", "usage_restrictions",
                 "verification_status", "verification_notes")

#: EXIF 里与权利/作者相关的 tag id
EXIF_RIGHTS_TAGS = {
    0x013B: "Artist",
    0x8298: "Copyright",
    0x010E: "ImageDescription",
    0x0131: "Software",
    0x013C: "HostComputer",
    0x9C9D: "XPAuthor",
    0x9C9E: "XPComment",
}


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def head(url: str, *, timeout: int = 12) -> Dict[str, Any]:
    """HEAD + 少量关键响应头。"""
    import requests

    out = {"http_status": None, "content_type": "", "content_length": None,
           "final_url": "", "error": "", "elapsed_ms": 0,
           "rights_related_headers": {}}
    t0 = time.time()
    try:
        r = requests.head(url, headers={"User-Agent": UA}, timeout=timeout,
                          allow_redirects=True)
        out["http_status"] = r.status_code
        out["content_type"] = r.headers.get("Content-Type", "")
        out["content_length"] = r.headers.get("Content-Length")
        out["final_url"] = r.url
        # 主动找一遍有没有任何写着许可/版权的响应头 —— 有就记，没有就空
        for k, v in r.headers.items():
            lk = k.lower()
            if any(t in lk for t in ("license", "copyright", "rights",
                                     "content-disposition", "x-owner")):
                out["rights_related_headers"][k] = str(v)[:200]
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    out["elapsed_ms"] = int((time.time() - t0) * 1000)
    return out


def probe_bytes(url: str, *, timeout: int = 20, limit: int = 8 << 20) -> Dict[str, Any]:
    """内存取字节：算 SHA256 + 扫 EXIF。**绝不落盘，不改任何素材文件。**"""
    import requests

    res: Dict[str, Any] = {
        "fetched": False, "bytes": 0, "sha256": "", "content_type": "",
        "decoded": False, "format": "", "size": None, "mode": "",
        "exif_rights": {}, "exif_present": False, "error": "",
    }
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout,
                         stream=True)
        res["content_type"] = r.headers.get("Content-Type", "")
        buf = bytearray()
        for chunk in r.iter_content(65536):
            buf.extend(chunk)
            if len(buf) > limit:
                break
        r.close()
    except Exception as exc:
        res["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return res

    res["fetched"] = True
    res["bytes"] = len(buf)
    res["sha256"] = hashlib.sha256(bytes(buf)).hexdigest()

    try:
        from PIL import Image
    except Exception as exc:                     # Pillow 不在就如实说
        res["error"] = f"Pillow 不可用，跳过 EXIF：{exc}"
        return res

    try:
        with Image.open(io.BytesIO(bytes(buf))) as im:
            res["decoded"] = True
            res["format"] = im.format or ""
            res["size"] = list(im.size)
            res["mode"] = im.mode
            try:
                exif = im.getexif()
            except Exception:
                exif = {}
            if exif:
                res["exif_present"] = True
                found = {}
                for tid, name in EXIF_RIGHTS_TAGS.items():
                    v = exif.get(tid)
                    if v in (None, "", b""):
                        continue
                    if isinstance(v, bytes):
                        try:
                            v = v.decode("utf-8", errors="replace")
                        except Exception:
                            v = repr(v)
                    found[name] = str(v)[:200]
                res["exif_rights"] = found
    except Exception as exc:
        res["error"] = f"图片解析失败：{type(exc).__name__}: {str(exc)[:120]}"
    return res


def parse_signed_url(url: str) -> Dict[str, Any]:
    """头条 CDN 的签名参数：能解析出"这地址会过期"，本身就是证据。"""
    out: Dict[str, Any] = {"is_signed": False, "expires_epoch": None,
                           "expires_at": None, "expired": None,
                           "note": ""}
    if not url:
        return out
    m = re.search(r"[?&]x-expires=(\d+)", url)
    has_sig = bool(re.search(r"[?&]x-signature=", url))
    out["is_signed"] = bool(m) and has_sig
    if m:
        ep = int(m.group(1))
        out["expires_epoch"] = ep
        dt = datetime.fromtimestamp(ep, TZ)
        out["expires_at"] = dt.isoformat(timespec="seconds")
        out["expired"] = dt < datetime.now(TZ)
        out["note"] = ("该地址是带签名的临时链接，到期后即失效；"
                       "『公开可访问』本身有期限，不构成任何许可")
    return out


def load_assets() -> List[Dict[str, Any]]:
    db = ROOT / "data" / "tasks.db"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=8)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT * FROM media_assets WHERE rights_status='unknown'").fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except ValueError:
            d["payload"] = {}
        out.append(d)
    return out


def _file_hash(d: Dict[str, Any]) -> Dict[str, Any]:
    """文件哈希：库里没有就看本地文件在不在。都没有就如实说没有。"""
    sha = d.get("sha256") or ""
    path = d.get("local_path") or ""
    res = {"sha256": sha or "未记录", "source": "", "verified_on_disk": False}
    if sha:
        res["source"] = "数据库 sha256 字段"
    if path and Path(path).is_file():
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        res["sha256"] = h.hexdigest()
        res["source"] = "现场计算（文件存在）"
        res["verified_on_disk"] = True
    elif path:
        res["source"] = "字段有路径但文件不存在"
    else:
        res["source"] = "无本地文件，无法计算"
    return res


def _guess_platform_from_url(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1) if m else ""


def inspect(d: Dict[str, Any]) -> Dict[str, Any]:
    aid = d.get("asset_id") or ""
    url = d.get("source_url") or ""
    payload = d.get("payload") or {}

    rec: Dict[str, Any] = {
        "asset_id": aid,
        "trend_id": d.get("trend_id"),
        "media_type": d.get("media_type"),
        "file_path": d.get("local_path") or None,
        "file_path_status": ("有本地文件" if d.get("local_path") and
                             Path(d["local_path"]).is_file()
                             else ("路径字段为空" if not d.get("local_path")
                                   else "路径已填但文件不存在")),
        "file_hash": _file_hash(d),
        "source_url": url,
        "source_host": _guess_platform_from_url(url),
        "source_platform": d.get("source_platform"),
        "registered_at": d.get("created_at"),
        "rights_status": d.get("rights_status"),
        "verification_status": d.get("verification_status") or "（空）",
        "download_status": d.get("download_status"),
        "size_bytes": d.get("size_bytes"),
        "usage_restrictions": d.get("usage_restrictions") or "未记录",
        "license_evidence": d.get("license_evidence") or "",
        "failure_reason": d.get("failure_reason") or "",
        "payload_keys": sorted(payload.keys()),
    }

    # 12 个新列逐项判断：NULL → 就是"未记录"，不许推断
    rec["license_matrix"] = {}
    for key, label in LICENSE_FIELDS:
        value = d.get(key)
        if value in (None, ""):
            value = payload.get(key) or ""
        rec["license_matrix"][label] = {
            "column": key,
            "value": (str(value) if value not in (None, "") else "未记录"),
            "state": "RECORDED" if value not in (None, "") else "NOT_RECORDED",
        }

    # 旧字段兜底：万一 license_evidence 里有内容，算"部分记录"
    rec["legacy_evidence"] = {
        f: (d.get(f) or "（空）") for f in LEGACY_FIELDS}

    # 作者信息可能藏在 payload 里，扫一遍再下结论
    author_hits = {}
    for k, v in payload.items():
        if any(t in k.lower() for t in ("author", "creator", "owner", "user",
                                        "rights", "copyright", "license")):
            if isinstance(v, (str, int, float)) and str(v).strip():
                author_hits[k] = str(v)[:120]
    rec["author_hits_in_payload"] = author_hits or "无"

    rec["head"] = head(url)
    rec["url_still_fetchable"] = rec["head"]["http_status"] in (200, 206)
    rec["url_fetchable_is_not_license"] = (
        "URL 可取到只说明公开可访问，不构成转载/商用许可")

    rec["probe"] = probe_bytes(url)
    rec["signed_url"] = parse_signed_url(url)
    rec["exif_rights"] = rec["probe"]["exif_rights"] or "无（图片未写入版权/作者字段）"

    # 结论：只有"授权文件 + 权利人 + 许可类型"三者齐备才算有证据
    m = rec["license_matrix"]
    has_license_doc = m["授权文件"]["state"] == "RECORDED"
    has_holder = m["作者/权利人"]["state"] == "RECORDED"
    has_type = m["许可类型"]["state"] == "RECORDED"
    rec["evidence_sufficient"] = has_license_doc and has_holder and has_type
    rec["evidence_missing"] = [
        lab for lab, ok in (("授权文件", has_license_doc),
                            ("权利人", has_holder),
                            ("许可类型", has_type)) if not ok]
    rec["final_status"] = "VERIFIED" if rec["evidence_sufficient"] else "UNKNOWN"
    rec["final_reason"] = (
        "三项授权证据齐备" if rec["evidence_sufficient"]
        else "缺 " + "、".join(rec["evidence_missing"]) + "；按规则不得改为 VERIFIED")
    return rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()

    assets = load_assets()
    results = [inspect(a) for a in assets]

    summary = {
        "generated_at": _now(),
        "unknown_asset_count": len(results),
        "with_local_file": sum(1 for r in results if r["file_path_status"] == "有本地文件"),
        "with_file_hash": sum(1 for r in results if r["file_hash"]["verified_on_disk"]),
        "url_still_fetchable": sum(1 for r in results if r["url_still_fetchable"]),
        "bytes_probed_ok": sum(1 for r in results if r["probe"]["fetched"]),
        "decoded_ok": sum(1 for r in results if r["probe"]["decoded"]),
        "exif_copyright_found": sum(1 for r in results if r["probe"]["exif_rights"]),
        "signed_url_count": sum(1 for r in results if r["signed_url"]["is_signed"]),
        "signed_url_expiring": sum(1 for r in results
                                   if r["signed_url"]["expires_at"]),
        "any_license_evidence": sum(1 for r in results if r["license_evidence"]),
        "any_author_recorded": sum(
            1 for r in results
            if r["license_matrix"]["作者/权利人"]["state"] == "RECORDED"),
        "evidence_sufficient": sum(1 for r in results if r["evidence_sufficient"]),
        "final_verified": sum(1 for r in results if r["final_status"] == "VERIFIED"),
        "final_unknown": sum(1 for r in results if r["final_status"] == "UNKNOWN"),
        "schema_columns": len(sqlite3.connect(
            f"file:{ROOT / 'data' / 'tasks.db'}?mode=ro", uri=True
        ).execute("PRAGMA table_info(media_assets)").fetchall()),
    }
    report = {"summary": summary, "assets": results}

    if args.write:
        out = ROOT / "reports" / "v33_unknown_assets.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {out}")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print("=" * 88)
    print(f"§四 五条 UNKNOWN 素材逐条核查（{summary['generated_at']}）")
    print(f"表结构：media_assets {summary['schema_columns']} 列（迁移后）")
    print("=" * 88)
    for i, r in enumerate(results, 1):
        pb = r["probe"]
        su = r["signed_url"]
        print(f"\n[{i}] {r['asset_id']}")
        print(f"    media_type       : {r['media_type']}  trend_id={r['trend_id']}")
        print(f"    文件路径         : {r['file_path'] or '（空）'}  [{r['file_path_status']}]")
        print(f"    文件哈希（库内） : {r['file_hash']['sha256']}  [{r['file_hash']['source']}]")
        print(f"    内容哈希（现取） : {pb['sha256'][:48] or '（取字节失败）'}  "
              f"{pb['bytes']} bytes")
        print(f"    图片解析         : decoded={pb['decoded']} format={pb['format']} "
              f"size={pb['size']} mode={pb['mode']}")
        print(f"    EXIF 版权/作者   : {r['exif_rights']}")
        print(f"    来源             : {r['source_platform']} / {r['source_host']}")
        print(f"    登记时间         : {r['registered_at']}")
        print(f"    rights_status    : {r['rights_status']}   "
              f"verification={r['verification_status']}   download={r['download_status']}")
        print(f"    使用限制（已记）  : {r['usage_restrictions']}")
        print(f"    URL 现状         : HTTP {r['head']['http_status']} "
              f"{r['head']['content_type']} 可取={r['url_still_fetchable']}")
        if r["head"]["rights_related_headers"]:
            print(f"    权利相关响应头   : {r['head']['rights_related_headers']}")
        print(f"    签名链接         : signed={su['is_signed']} "
              f"到期={su['expires_at']} expired={su['expired']}")
        for label, v in r["license_matrix"].items():
            print(f"    {label:<22}: {v['value']}  [{v['state']}]")
        print(f"    payload 作者线索  : {r['author_hits_in_payload']}")
        print(f"    登记时的阻塞原因  : {r['failure_reason'][:70]}")
        print(f"    ► 结论           : {r['final_status']} — {r['final_reason']}")
    print("\n" + "-" * 88)
    print(f"合计 {summary['unknown_asset_count']} 条 | 有本地文件 {summary['with_local_file']} | "
          f"可算哈希 {summary['with_file_hash']} |")
    print(f"URL 现在仍可取 {summary['url_still_fetchable']} | 成功取到字节 "
          f"{summary['bytes_probed_ok']} | 图片可解码 {summary['decoded_ok']} | "
          f"EXIF 有版权字段 {summary['exif_copyright_found']}")
    print(f"签名临时链接 {summary['signed_url_count']} | 有到期时间 "
          f"{summary['signed_url_expiring']} | 有授权证明 "
          f"{summary['any_license_evidence']} | 记录了权利人 {summary['any_author_recorded']}")
    print(f"► 授权证据充分 {summary['evidence_sufficient']} 条 → "
          f"VERIFIED {summary['final_verified']} / UNKNOWN {summary['final_unknown']}")
    print("=" * 88)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
