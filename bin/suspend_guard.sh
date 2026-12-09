#!/usr/bin/env bash
# suspend_guard.sh — 防合盖休眠（需 sudo 执行一次）
#
# 背景：本机 HandleLidSwitch 默认为 suspend → 笔记本合盖会挂起整机，
#      所有 systemd user timer（含 sta100-healthcheck / sta100-selfcheck）全部停摆，
#      HARNESS 静默失效 → 无人知道。
#
# 修复：HandleLidSwitch=ignore（合盖不睡），仍可手动合盖/休眠（不受影响）。
#      注：systemd 249 不支持 IdleAction=ignore（需 250+），故只改 HandleLidSwitch。
#
# 用法：sudo bash bin/suspend_guard.sh          # 安装
#      sudo bash bin/suspend_guard.sh --check  # 只看现状

set -uo pipefail

CONF=/etc/systemd/logind.conf
MARK_BEGIN="# >>> harness suspend guard (2026-12-10) >>>"
MARK_END="# <<< harness suspend guard (2026-12-10) <<<"

show_current() {
  echo "== 当前设置 =="
  grep -E "^\s*HandleLidSwitch" "$CONF" 2>/dev/null | grep -v "^\s*#" || echo "  (未显式设置，使用默认值 suspend)"
  echo
  echo "== 已生效值 =="
  busctl get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager HandleLidSwitch 2>/dev/null || echo "  (读不到)"
}

if [[ "${1:-}" == "--check" ]]; then
  show_current
  exit 0
fi

if [[ $EUID -ne 0 ]]; then
  echo "需要 root。请执行：sudo bash $0"
  exit 1
fi

echo "== 安装前备份 =="
cp -a "$CONF" "$CONF.bak.$(date +%Y%m%d-%H%M%S)"
echo "  备份完成"

echo "== 写入配置 =="
# 移除旧标记块（幂等重装）
if grep -q "harness suspend guard" "$CONF"; then
  awk '/^# >>> harness suspend guard/ {s=1} /^# <<< harness suspend guard/ {s=0} !s {print}' "$CONF" > "$CONF.harness.tmp" && mv "$CONF.harness.tmp" "$CONF"
fi
cat >> "$CONF" <<EOF

$MARK_BEGIN
# 合盖不休眠：保证 HARNESS / 所有 user timer 在合盖时仍按时工作
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
HandleLidSwitchDocked=ignore
$MARK_END
EOF
echo "  已写入 $CONF"

echo "== 重启 logind 使配置生效 =="
systemctl restart systemd-logind
echo "  已重启"

sleep 2
show_current

cat <<'EOF'

== 验证方法 ==
  1. 合盖，等 20 分钟，看 HARNESS 是否还在跑：
     systemctl --user list-timers | grep sta100
  2. 元看门狗会自动检测 suspend 痕迹并 warn：
     hctl selfcheck --dry-run

== 回滚 ==
  sudo cp -a /etc/systemd/logind.conf.bak.<时间戳> /etc/systemd/logind.conf
  sudo systemctl restart systemd-logind
EOF
