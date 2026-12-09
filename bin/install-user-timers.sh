#!/usr/bin/env bash
# STA-100 Harness / 安装「用户级」systemd 单元（escalate + selfcheck）
#
# 为什么需要单独脚本：
#   install.sh 装的是**系统级**单元（/etc/systemd/system，跑在 root 下）。
#   而 escalate（停手上报）与 selfcheck（元看门狗）必须跑在**用户**上下文：
#     · 需要读用户 journal（systemctl --user / journalctl --user）
#     · 需要写用户 home 下的状态与日志
#     · 需要能探测用户级 systemd timer 活性
#   所以这两组走 ~/.config/systemd/user/ + systemctl --user。
#
# 用法：
#   bash bin/install-user-timers.sh            # 安装并启用
#   bash bin/install-user-timers.sh --dry-run  # 只打印将做什么
#   bash bin/install-user-timers.sh --remove   # 停用并删除单元（不动其它单元）
#
# 全程 0 模型调用（纯 bash）。
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SELF_DIR")"
UNIT_DIR="${HOME}/.config/systemd/user"
DRY=0
REMOVE=0

for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --remove) REMOVE=1 ;;
    *) echo "未知参数：$a" >&2; exit 64 ;;
  esac
done

UNITS="sta100-escalate.service sta100-escalate.timer sta100-selfcheck.service sta100-selfcheck.timer"

if [ "$REMOVE" = "1" ]; then
  echo "[sta100-user] 停用并删除用户级单元："
  for u in $UNITS; do
    systemctl --user disable --now "$u" >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/$u"
    echo "  - $u"
  done
  systemctl --user daemon-reload
  echo "[sta100-user] 完成（其它单元未动）"
  exit 0
fi

mkdir -p "$UNIT_DIR"
echo "[sta100-user] 单元目录：$UNIT_DIR"
for u in $UNITS; do
  src="$ROOT_DIR/systemd/$u"
  [ -f "$src" ] || { echo "缺少模板：$src" >&2; exit 1; }
  dst="$UNIT_DIR/$u"
  if [ "$DRY" = "1" ]; then
    echo "  (dry-run) 将写入 $dst"
    continue
  fi
  sed "s|@ROOT@|$ROOT_DIR|g" "$src" >"$dst"
  echo "  已写入 $dst"
done

if [ "$DRY" = "1" ]; then
  echo "[sta100-user] dry-run 结束，未做任何修改"
  exit 0
fi

systemctl --user daemon-reload
systemctl --user enable --now sta100-escalate.timer sta100-selfcheck.timer
echo "[sta100-user] 已启用："
systemctl --user list-timers --all 2>/dev/null | grep -E "sta100-(escalate|selfcheck)" || true
echo "[sta100-user] 完成。"
