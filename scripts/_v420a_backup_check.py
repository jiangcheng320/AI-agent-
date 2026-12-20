"""补齐两个"改到一半才发现要改"的文件的改前副本，并如实标注其可信程度。

## 为什么需要这个脚本（如实记录）

本阶段的备份是在**定位完成后、动手前**统一做的（5 个文件），但
``ttauto/timeutil.py`` 与根目录 ``conftest.py`` 是在实现过程中才发现要改的，
当时没有留下改前副本。两者的改动都是**纯新增或整文件替换**，因此可以重建，
但重建品**不能**声称是字节级的原始文件。

本脚本产出：

* ``reports/v420a_backup/timeutil.py.bak`` —— 由当前文件删除新增块得到；
  用 AST 校验"删掉的两个函数之外，其余定义与当前文件逐一相同"；
* ``reports/v420a_backup/conftest.py.bak`` —— 按本阶段前读到的完整内容重建（9 行）。

并明确登记 ``byte_exact: false``，避免把"重建品"当成"原始备份"来引用。
"""
from __future__ import annotations

import ast
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "reports" / "v420a_backup"

#: 本阶段往 timeutil.py 里新增的两个函数名
_ADDED_NAMES = {"now_iso_us", "to_iso_us"}

#: 本阶段前的根 conftest.py（完整内容，9 行，纯 sys.path 注入）
_CONFTEST_ORIGINAL = '''"""确保项目根目录在 sys.path 中，使 `import ttauto` 在任何运行方式下都成立。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
'''


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _top_level_defs(text: str) -> dict:
    """``{函数名: 源码片段}``（只看顶层 def）。"""
    tree = ast.parse(text)
    out = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            out[node.name] = ast.get_source_segment(text, node) or ""
    return out


def main() -> int:
    BACKUP.mkdir(parents=True, exist_ok=True)
    out: dict = {"tag": "v420a-backup-check", "files": {}}

    cur_path = ROOT / "ttauto" / "timeutil.py"
    cur = cur_path.read_text(encoding="utf-8")
    cur_defs = _top_level_defs(cur)
    missing = _ADDED_NAMES - set(cur_defs)
    if missing:
        print(f"[FAIL] 当前 timeutil.py 缺少预期的新增函数：{missing}")
        return 2

    # 删除"从 to_iso 之后到 parse_iso 之前"的整段（即新增的块）
    anchor = '    return dt.isoformat(timespec="seconds")\n'
    start = cur.index(anchor) + len(anchor)
    end = cur.index("def parse_iso(")
    original = cur[:start] + "\n\n" + cur[end:]
    bak = BACKUP / "timeutil.py.bak"
    bak.write_text(original, encoding="utf-8")

    orig_defs = _top_level_defs(original)
    same = {k: v for k, v in cur_defs.items() if k not in _ADDED_NAMES}
    unchanged = (same == orig_defs)
    out["files"]["ttauto/timeutil.py"] = {
        "before_sha256": _sha(bak),
        "after_sha256": _sha(cur_path),
        "byte_exact": False,
        "method": "reconstructed_by_removing_additive_block",
        "other_defs_identical": unchanged,
        "added_functions": sorted(_ADDED_NAMES),
        "note": "改动为纯新增两个函数；重建品经 AST 校验：除新增函数外其余定义完全相同",
    }
    if not unchanged:
        print("[FAIL] 重建后其余定义与当前文件不一致，禁止当作基线")
        return 2

    bak2 = BACKUP / "conftest.py.bak"
    bak2.write_text(_CONFTEST_ORIGINAL, encoding="utf-8")
    out["files"]["conftest.py"] = {
        "before_sha256": _sha(bak2),
        "after_sha256": _sha(ROOT / "conftest.py"),
        "byte_exact": False,
        "method": "reconstructed_from_pre_change_read",
        "note": ("改前内容为 9 行纯 sys.path 注入，按本阶段前读到的完整内容重建；"
                 "现版本额外注入 TTAUTO_SEAL_KEY_DIR 与 session 清理钩子"),
    }

    target = ROOT / "reports" / "_v420a_backup_check.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
