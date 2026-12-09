#!/usr/bin/env bash
# STA-100 Harness / 一键诊断包（售后取证）
# 用法： sudo hctl collect       输出：/var/log/sta100-harness/bundles/sta100-diag-<时间>.tar.gz
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SELF_DIR")"
# shellcheck source=/dev/null
source "$ROOT_DIR/conf/harness.conf"

STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d /tmp/sta100-diag.XXXXXX)"
OUT_DIR="${LOG_DIR}/bundles"
mkdir -p "$OUT_DIR"

cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

echo "collecting..."

# 1 环境
{
  echo "== uname =="; uname -a
  echo; echo "== os =="; cat /etc/os-release 2>/dev/null || true
  echo; echo "== python =="; python3 --version 2>&1 || true
  echo; echo "== disk =="; df -h
  echo; echo "== mem =="; free -m
  echo; echo "== uptime =="; uptime
} >"$WORK/env.txt" 2>&1

# 2 配置
cp "$ROOT_DIR/conf/harness.conf" "$WORK/harness.conf" 2>/dev/null || true

# 3 基线现状（2026-12-08：harness 基线锁已退役，改为记录当前权威基线哈希，不阻断）
{
  echo "== 基线漂移快照（只记录，不阻断）=="
  echo "-- harness baseline/ 目录状态："
  [ -d "$BASELINE_DIR" ] && ls -la "$BASELINE_DIR" || echo "已退役（不存在）"
  echo "-- 权威基线哈希（workspace 自有漂移守卫）："
  python3 "$TARGET_WORKDIR/workspace/scripts/baseline_drift_guard.py" --dry-run 2>/dev/null || echo "漂移守卫不可用"
} >"$WORK/baseline.drift.txt" 2>&1 || true

# 4 健康状态
cp "$STATE_DIR/health.json" "$WORK/health.json" 2>/dev/null || true
tail -n 200 "${LOG_DIR}/health.ndjson" >"$WORK/health.tail.ndjson" 2>/dev/null || true
tail -n 300 "${LOG_DIR}/healthcheck.out" >"$WORK/healthcheck.out" 2>/dev/null || true

# 5 服务状态与日志
systemctl --user status "$TARGET_SERVICE" --no-pager -l >"$WORK/service.status.txt" 2>&1 || true
journalctl --user -u "$TARGET_SERVICE" --since "-2h" --no-pager >"$WORK/service.journal.2h.txt" 2>&1 || true

# 6 元信息
cat >"$WORK/meta.txt" <<EOF
product=STA-100
harness_version=${HARNESS_VERSION}
target_service=${TARGET_SERVICE}
collected_at=${STAMP}
host=$(hostname 2>/dev/null || echo unknown)
EOF

ARCHIVE="$OUT_DIR/sta100-diag-${STAMP}.tar.gz"
tar -czf "$ARCHIVE" -C "$WORK" .
SUM="$(sha256sum "$ARCHIVE" | awk '{print $1}')"
SIZE="$(du -h "$ARCHIVE" | awk '{print $1}')"

# 只保留最近 20 个诊断包
ls -1t "$OUT_DIR"/sta100-diag-*.tar.gz 2>/dev/null | tail -n +21 | xargs -r rm -f

echo
echo "DIAG BUNDLE : $ARCHIVE"
echo "SIZE        : $SIZE"
echo "SHA256      : $SUM"
echo
echo "把这个文件发给售后即可，里面已含环境、基线、健康记录和服务日志。"
