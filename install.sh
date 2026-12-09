#!/usr/bin/env bash
# STA-100 Harness / 统一安装脚本 (Ubuntu 20.04 / 22.04 / 24.04)
#
# 用法：
#   sudo ./install.sh                    标准安装到 /opt/sta100-harness
#   sudo ./install.sh --prefix /opt/x    指定安装根目录
#   sudo ./install.sh --no-systemd       只落文件，不注册 systemd（容器/镜像构建用）
#   sudo ./install.sh --dry-run          只检查与打印，不改系统
#   sudo ./install.sh --reseal           已废弃（2026-12-08 基线锁退役，参数仅作兼容保留）
#
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-/opt/sta100-harness}"
USE_SYSTEMD=true
DRY_RUN=false
RESEAL=false

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="${2:?}"; shift 2 ;;
    --no-systemd) USE_SYSTEMD=false; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    --reseal) RESEAL=true; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数：$1"; exit 1 ;;
  esac
done

say()  { printf '[sta100] %s\n' "$1"; }
die()  { printf '[sta100] ERROR: %s\n' "$1" >&2; exit 1; }
step() { printf '\n== %s ==\n' "$1"; }

# ---------- 前置检查 ----------
step "环境检查"
[ -r /etc/os-release ] || die "无法识别系统"
. /etc/os-release
case "${ID:-}" in
  ubuntu|debian) say "发行版：${PRETTY_NAME}" ;;
  *) say "警告：非 Ubuntu/Debian（${PRETTY_NAME}），继续但请自行验证" ;;
esac

command -v python3 >/dev/null 2>&1 || die "缺少 python3"
PY_VER="$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
python3 -c 'import sys;sys.exit(0 if sys.version_info[:2]>=(3,8) else 1)' || die "python3 版本过低（需要 >=3.8）"
say "python3 ${PY_VER}"

if [ "$(id -u)" -ne 0 ] && [ "$DRY_RUN" = false ]; then
  die "需要 root 权限：sudo ./install.sh"
fi

if [ ! -d /run/systemd/system ] && [ "$USE_SYSTEMD" = true ]; then
  say "未检测到运行中的 systemd，自动改为 --no-systemd"
  USE_SYSTEMD=false
fi

step "安装计划"
say "源目录：$SRC_DIR"
say "安装到：$PREFIX"
say "systemd：$USE_SYSTEMD"
say "dry-run：$DRY_RUN"
if [ "$DRY_RUN" = true ]; then
  say "dry-run 结束，未做任何修改"
  exit 0
fi

# ---------- 落文件 ----------
step "写入文件"
mkdir -p "$PREFIX"
# 原地安装（zip 解压到目标路径后执行）时跳过自拷贝
if [ "$SRC_DIR" != "$PREFIX" ]; then
  cp -a "$SRC_DIR"/bin "$SRC_DIR"/lib "$SRC_DIR"/conf "$SRC_DIR"/systemd "$SRC_DIR"/tests "$SRC_DIR"/docs "$PREFIX"/
  cp -a "$SRC_DIR"/install.sh "$SRC_DIR"/uninstall.sh "$PREFIX"/
fi
chmod +x "$PREFIX"/bin/*.sh "$PREFIX"/bin/hctl "$PREFIX"/tests/*.sh
chmod 644 "$PREFIX"/conf/harness.conf
say "文件已就位"

# 配置里的路径按实际安装位置改写（保留其他配置项）
python3 - "$PREFIX/conf/harness.conf" "$PREFIX" <<'PY'
import re, sys
path, prefix = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
text = re.sub(r'^HARNESS_ROOT=.*$', f'HARNESS_ROOT="{prefix}"', text, flags=re.M)
open(path, "w", encoding="utf-8").write(text)
PY

mkdir -p /var/lib/sta100-harness /var/log/sta100-harness
chmod 755 /var/lib/sta100-harness /var/log/sta100-harness

# ---------- 基线登记（2026-12-08：基线锁已退役，不再登记/校验哈希）----------
step "基线登记"
say "基线锁已退役：harness 不再维护 SOUL.md/AGENTS.md/openclaw.json 哈希锁（不阻断启动）"
say "基线漂移由 workspace scripts/baseline_drift_guard.py 记录（只记录、绝不阻断）"

# ---------- systemd ----------
if [ "$USE_SYSTEMD" = true ]; then
  step "注册 systemd"
  UNIT_DIR=/etc/systemd/system
  for u in sta100-preflight.service sta100-healthcheck.service sta100-healthcheck.timer; do
    sed "s|@ROOT@|$PREFIX|g" "$PREFIX/systemd/$u" >"$UNIT_DIR/$u"
    say "已写入 $UNIT_DIR/$u"
  done
  systemctl daemon-reload
  systemctl enable sta100-preflight.service >/dev/null 2>&1 || true
  systemctl enable --now sta100-healthcheck.timer
  systemctl start sta100-preflight.service || true
  say "定时健康检查已启动（每 15 分钟）"
else
  step "跳过 systemd（可用 cron 替代）"
  say "cron 示例：*/15 * * * * $PREFIX/bin/healthcheck.sh >/dev/null 2>&1"
fi

# ---------- 软链 ----------
step "命令行入口"
ln -sf "$PREFIX/bin/hctl" /usr/local/bin/hctl
say "已创建 /usr/local/bin/hctl"

# ---------- 预检 ----------
step "安装后预检"
if "$PREFIX/bin/preflight.sh"; then
  say "预检通过"
else
  say "预检未通过：请先修复再上线（hctl check 可重复执行）"
fi

cat <<EOF

安装完成。
  版本    : $("$PREFIX/bin/hctl" version)
  状态    : sudo hctl status
  体检    : sudo hctl health
  报告    : sudo hctl report
  取证    : sudo hctl collect
  卸载    : sudo $PREFIX/uninstall.sh

下一步（强烈建议）：
  1) 把主服务加启动闸门（预检只报不阻断，基线漂移不会拦停启动）：
       sudo mkdir -p /etc/systemd/system/<你的服务>.service.d
       printf '[Service]\nExecStartPre=$PREFIX/bin/preflight.sh\n' \\
         | sudo tee /etc/systemd/system/<你的服务>.service.d/10-sta100-preflight.conf
       sudo systemctl daemon-reload
  2) 跑一遍离线自测： sudo hctl selftest
EOF
