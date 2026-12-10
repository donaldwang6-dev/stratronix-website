#!/usr/bin/env bash
# verify_feishu_route.sh — 飞书出站路由自检（薄壳，零逻辑）
#
# **真源已并入 STA-100 Harness**：$HARNESS_HOME/ops/verify_feishu_route.sh
# 本文件保留原路径仅为兼容既有调用，不承载任何逻辑。
#
# 用法：bash scripts/verify_feishu_route.sh
set -uo pipefail
HARNESS_HOME="${HARNESS_HOME:-$HOME/.local/share/sta100-harness}"
TARGET="$HARNESS_HOME/ops/verify_feishu_route.sh"
if [ ! -f "$TARGET" ]; then
  echo "[verify_feishu_route] 找不到 STA-100 Harness 真源：$TARGET" >&2
  exit 3
fi
exec bash "$TARGET" "$@"
