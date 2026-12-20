#!/usr/bin/env bash
# 每日备稿（dry_run，微头条/weitoutiao）：采集 → 选题过滤 → 生成/revise/配图/gate，目标 5 篇 READY+gate ok。
# 开发分支副本：review/test 后才能复制回每日运行目录。
# 不发布、不启动 Publisher/调度器、不登录、不访问头条。
# 密钥只经 load_ark_key.sh 进入环境，禁止 echo/打印/xtrace。
set -euo pipefail
set +x
set +o xtrace 2>/dev/null || true

# This development copy contains production paths. It is intentionally inert
# until promoted to /workspace/daily_run by the operator.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [ "$SCRIPT_DIR" != "/workspace/daily_run" ]; then
  echo "REFUSE: exported daily_prepare.sh is inert outside /workspace/daily_run" >&2
  exit 64
fi

ROOT=/workspace/daily_run
REPO="$ROOT/repo_632cd35"
PROD_DB=/workspace/ttauto_cloud/data/tasks.db
PROD_CFG=/workspace/ttauto_cloud/config.yaml
PROD_DB_EXPECT=fc7acbc537ee649554827f644493b76377b2abad9dd22a589f17c28c66ed05f5
PROD_CFG_EXPECT=e2c3eb480a915d7fb646cfaefae4d9c8b9a555f03a7a36cc289b4a09c73ed2ca
COMMIT=632cd35
TZ_LABEL=Asia/Shanghai

log() { printf '%s %s\n' "$(TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M:%S %Z')" "$*"; }

hash_or_die() {
  local path="$1" expect="$2" label="$3"
  local got
  got="$(sha256sum "$path" | awk '{print $1}')"
  if [ "$got" != "$expect" ]; then
    echo "FAIL: $label sha256 changed: $got (expected $expect)" >&2
    exit 1
  fi
  printf '%s %s\n' "$got" "$path"
}

mkdir -p "$ROOT"/{data,logs,hooks,out}

# ---- 开工前：生产哈希 ----
log "prod hashes BEFORE"
hash_or_die "$PROD_DB" "$PROD_DB_EXPECT" "production tasks.db" | tee "$ROOT/logs/prod_hash_before.txt"
hash_or_die "$PROD_CFG" "$PROD_CFG_EXPECT" "production config.yaml" | tee -a "$ROOT/logs/prod_hash_before.txt"

# ---- 代码 ----
if [ ! -f "$REPO/main.py" ]; then
  log "extract $COMMIT into $REPO"
  mkdir -p "$REPO"
  git -C /workspace/ttauto_cloud archive "$COMMIT" | tar -x -C "$REPO"
fi
FULL_SHA="$(git -C /workspace/ttauto_cloud rev-parse "$COMMIT")"
echo "$FULL_SHA" > "$ROOT/repo_sha.txt"
if [ ! -f "$REPO/requirements.txt" ]; then
  echo "FAIL: repo missing requirements.txt" >&2
  exit 1
fi
# requirements 与授权 venv 的来源必须一致；有变化即停，不自行补装
if ! diff -q "$REPO/requirements.txt" /workspace/rehearsal/d062p/repo_9a4361c/requirements.txt >/dev/null; then
  echo "FAIL: requirements.txt 与已核验的 632cd35/25608a8/9a4361c 不一致，停止（不自行补装）" >&2
  diff "$REPO/requirements.txt" /workspace/rehearsal/d062p/repo_9a4361c/requirements.txt >&2 || true
  exit 1
fi
if [ ! -x /workspace/rehearsal/venv_9ee22a2/bin/python ]; then
  echo "FAIL: venv_9ee22a2 不可用" >&2
  exit 1
fi

# ---- 副本 config（thinking disabled；仅在本副本启用文旅/体育新闻源）----
if [ ! -f "$REPO/config.yaml" ] || ! grep -q 'thinking_type: "disabled"' "$REPO/config.yaml"; then
  echo "FAIL: 副本 config 缺少 llm.thinking_type=disabled" >&2
  exit 1
fi
# 确认禁令开关
python3 - "$REPO/config.yaml" << 'PY'
from pathlib import Path
import sys
t=Path(sys.argv[1]).read_text(encoding="utf-8")
assert "mode: dry_run" in t
assert 'thinking_type: "disabled"' in t
assert "output_format: weitoutiao" in t
# scheduler.enabled / publisher.enabled / download_enabled 必须为 false
import re
for key in ("scheduler", "publisher"):
    pass
if not re.search(r"download_enabled:\s*false", t):
    raise SystemExit("download_enabled is not false")
# naive blocks
idx=t.find("scheduler:")
assert "enabled: false" in t[idx:idx+200]
idx=t.find("publisher:")
assert "enabled: false" in t[idx:idx+200]
print("config guards ok")
PY

# ---- 导出目录（微头条）：参数可覆盖；目录已存在则拒绝；绝不写 out/2026-12-04 ----
# 真实跑默认 out/<YYYY-MM-DD>-wtt（本轮约定 out/2026-12-04-wtt）
export TTAUTO_OUT_ROOT="${TTAUTO_OUT_ROOT:-$ROOT/out}"
if [ -z "${TTAUTO_OUT_DATE:-}" ]; then
  TTAUTO_OUT_DATE="$(TZ=Asia/Shanghai date +%F)-wtt"
  export TTAUTO_OUT_DATE
fi
OUT_DAY="$TTAUTO_OUT_ROOT/$TTAUTO_OUT_DATE"
FORBIDDEN="$ROOT/out/2026-12-04"
# resolve-ish check without requiring python
case "$(readlink -f "$OUT_DAY" 2>/dev/null || echo "$OUT_DAY")" in
  "$FORBIDDEN"|"$FORBIDDEN"/*)
    echo "FAIL: 拒绝写入 $FORBIDDEN（12-04 长文产出只读）" >&2
    exit 1
    ;;
esac
if [ -e "$OUT_DAY" ]; then
  echo "FAIL: 输出目录已存在，拒绝覆盖：$OUT_DAY" >&2
  exit 1
fi
log "out dir $OUT_DAY (will be created by orchestrate on first export)"

# ---- 环境（密钥只在 source 后进入环境）----
# shellcheck source=/dev/null
source "$ROOT/env.sh"
python - << 'PY'
import os,sys
k=os.environ.get("TTAUTO_LLM_API_KEY") or ""
print("KEY_LEN", len(k))
print("KEY_PRINTABLE", bool(k) and k.isascii() and all(0x21<=ord(c)<=0x7E for c in k))
sys.exit(0 if k else 2)
PY

# ---- 独立空库：官方 init（与 d062p 演练库隔离，避免带入已发布/失败任务）----
if [ ! -f "$TTAUTO_DB_PATH" ]; then
  log "official init of empty test DB at $TTAUTO_DB_PATH"
  python "$ROOT/hooks/capture_api.py" main.py init | tee "$ROOT/logs/init.out"
fi

# ---- 采集当日新闻（仅 official news collect，不跑 run/热点，避免访问头条热榜）----
log "news collect"
set +e
python "$ROOT/hooks/capture_api.py" main.py news collect > "$ROOT/logs/collect.out" 2> "$ROOT/logs/collect.err"
CRC=$?
set -e
if [ "$CRC" -ne 0 ]; then
  echo "FAIL: news collect rc=$CRC" >&2
  tail -20 "$ROOT/logs/collect.err" >&2 || true
  exit 1
fi
cat "$ROOT/logs/collect.out" | tail -30

# ---- 离线选题 ----
log "pick candidates"
python "$ROOT/hooks/pick_candidates.py" | tee "$ROOT/logs/pick.out"

# ---- 编排：最多 12 个候选，凑够 5 篇 READY+gate ok 即停 ----
log "orchestrate"
set +e
python "$ROOT/hooks/orchestrate.py" | tee "$ROOT/logs/orchestrate.out"
ORC=$?
set -e

# ---- 泄漏扫描（只报命中数）----
log "leak scan"
python "$ROOT/hooks/leak_scan.py" | tee "$ROOT/logs/leak_scan.out"

# ---- 收工：生产哈希必须不变 ----
log "prod hashes AFTER"
hash_or_die "$PROD_DB" "$PROD_DB_EXPECT" "production tasks.db" | tee "$ROOT/logs/prod_hash_after.txt"
hash_or_die "$PROD_CFG" "$PROD_CFG_EXPECT" "production config.yaml" | tee -a "$ROOT/logs/prod_hash_after.txt"

log "done orchestrate_rc=$ORC"
exit "$ORC"
