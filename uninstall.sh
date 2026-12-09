#!/usr/bin/env bash
# STA-100 Harness / 卸载
#   sudo ./uninstall.sh           保留 /var/lib 与 /var/log 数据
#   sudo ./uninstall.sh --purge   连数据一起清除
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="$SELF_DIR"
PURGE=false
[ "${1:-}" = "--purge" ] && PURGE=true

say() { printf '[sta100] %s\n' "$1"; }

# 安全闸：只删真正的 harness 安装目录
if [ ! -x "$PREFIX/bin/hctl" ] || [ ! -d "$PREFIX/lib" ]; then
  say "拒绝执行：$PREFIX 不是有效的 STA-100 Harness 安装目录（缺少 bin/hctl 或 lib/）"
  exit 1
fi

say "卸载目标：$PREFIX"
say "停止并禁用 systemd 单元"
systemctl disable --now sta100-healthcheck.timer 2>/dev/null || true
systemctl stop sta100-healthcheck.service 2>/dev/null || true
systemctl stop sta100-preflight.service 2>/dev/null || true
systemctl disable sta100-preflight.service 2>/dev/null || true

say "删除单元文件"
rm -f /etc/systemd/system/sta100-preflight.service \
      /etc/systemd/system/sta100-healthcheck.service \
      /etc/systemd/system/sta100-healthcheck.timer
systemctl daemon-reload 2>/dev/null || true

say "删除命令入口"
if [ -L /usr/local/bin/hctl ]; then
  rm -f /usr/local/bin/hctl
fi

if [ "$PURGE" = true ]; then
  say "清除运行数据与日志"
  rm -rf /var/lib/sta100-harness /var/log/sta100-harness
else
  say "保留 /var/lib/sta100-harness 与 /var/log/sta100-harness（彻底清理请加 --purge）"
fi

say "删除安装目录 $PREFIX"
cd /
rm -rf -- "$PREFIX"

say "卸载完成。若曾给主服务加过 preflight drop-in，请手动删除："
say "  /etc/systemd/system/<服务>.service.d/10-sta100-preflight.conf"
