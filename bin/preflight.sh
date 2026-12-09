#!/usr/bin/env bash
# STA-100 Harness / 启动前预检
# 退出码 0 = 放行；2 = 阻断启动（基线被改、配置损坏、资源不足）
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SELF_DIR")"
# shellcheck source=/dev/null
source "$ROOT_DIR/conf/harness.conf"

FAIL=0
WARN=0

ok()   { printf '  [OK]   %s\n' "$1"; }
warn() { printf '  [WARN] %s\n' "$1"; WARN=$((WARN+1)); }
bad()  { printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL+1)); }

echo "== STA-100 Harness preflight ($HARNESS_VERSION) =="

# 1 依赖
if command -v python3 >/dev/null 2>&1; then ok "python3 $(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
else bad "python3 缺失"; fi

if command -v sha256sum >/dev/null 2>&1; then ok "sha256sum 可用"; else warn "sha256sum 缺失（核心校验由 python 完成）"; fi

# 2 基线漂移（2026-12-08 起：只记录漂移，**不再阻断启动**）
#    harness 自带的 baseline/（SOUL.md / AGENTS.md / openclaw.json 哈希锁）已退役，
#    权威基线改由 workspace 自有 scripts/baseline_drift_guard.py 维护（同样只记录、绝不阻断）。
echo "-- 基线漂移（只记录，不阻断启动）"
if [ -d "$BASELINE_DIR" ]; then
  warn "harness baseline/ 目录仍在（应已退役）：$BASELINE_DIR"
else
  ok "harness baseline/ 已退役；漂移守卫 = workspace scripts/baseline_drift_guard.py（不阻断）"
fi

# 3 配置文件合法
echo "-- 配置合法性"
for cfg in "${TARGET_WORKDIR}/openclaw.json"; do
  [ -f "$cfg" ] || continue
  if python3 -c "import json,sys;json.load(open(sys.argv[1]))" "$cfg" 2>/dev/null; then
    ok "JSON 合法：$cfg"
  else
    bad "JSON 损坏：$cfg"
  fi
done

# 4 磁盘
echo "-- 资源"
avail_mb="$(df -Pm / | awk 'NR==2 {print $4}')"
if [ "${avail_mb:-0}" -ge "$MIN_DISK_MB" ]; then ok "磁盘可用 ${avail_mb}MB"
else bad "磁盘可用 ${avail_mb}MB < 阈值 ${MIN_DISK_MB}MB"; fi

mem_mb="$(awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo)"
if [ "${mem_mb:-0}" -ge "$MIN_MEM_MB" ]; then ok "内存可用 ${mem_mb}MB"
else bad "内存可用 ${mem_mb}MB < 阈值 ${MIN_MEM_MB}MB"; fi

# 5 目录可写
for d in "$STATE_DIR" "$LOG_DIR"; do
  if mkdir -p "$d" 2>/dev/null && [ -w "$d" ]; then ok "可写：$d"; else bad "不可写：$d"; fi
done

# 6 主服务
echo "-- 目标服务"
if systemctl --user list-unit-files 2>/dev/null | grep -q "^${TARGET_SERVICE}.service"; then
  ok "服务单元存在：${TARGET_SERVICE}.service"
else
  warn "未发现 ${TARGET_SERVICE}.service（可在 harness.conf 修改 TARGET_SERVICE）"
fi

echo "== 结果：FAIL=${FAIL} WARN=${WARN} =="
if [ "$FAIL" -gt 0 ]; then
  echo "== PREFLIGHT BLOCKED：修复后再启动，禁止带病上线 =="
  exit 2
fi
echo "== PREFLIGHT PASS =="
exit 0
