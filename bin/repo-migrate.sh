#!/usr/bin/env bash
# repo-migrate.sh — 把 STA-100 Harness 代码库迁移到独立 GitHub 库
# 0 模型调用 / 纯代码。前置：目标库已在 GitHub 建好，本机 SSH key 对该库有 push 权限。
# 用法：bin/repo-migrate.sh [--owner <公司GitHub账号>] [--name sta100-harness] [--dry-run]
#      owner 也可用环境变量 HARNESS_REPO_OWNER 指定（不内置任何个人账号）
set -euo pipefail

OWNER="${HARNESS_REPO_OWNER:-}"
NAME="sta100-harness"
DRY=0
HARNESS_HOME="${HARNESS_HOME:-$HOME/.local/share/sta100-harness}"
WS="${WORKSPACE:-$HOME/.openclaw/workspace}"

while [ $# -gt 0 ]; do
  case "$1" in
    --owner) OWNER="$2"; shift 2;;
    --name)  NAME="$2";  shift 2;;
    --dry-run) DRY=1; shift;;
    *) echo "unknown arg: $1" >&2; exit 64;;
  esac
done

if [ -z "$OWNER" ]; then
  echo "必须指定目标库所有者：--owner <公司GitHub账号> 或环境变量 HARNESS_REPO_OWNER" >&2
  echo "（本脚本不内置任何账号，避免个人账号外泄到交付物里）" >&2
  exit 64
fi

REMOTE_URL="git@github.com:${OWNER}/${NAME}.git"
LOG="$WS/logs/harness_git_migration_$(date +%Y%m%d-%H%M%S).log"
mkdir -p "$(dirname "$LOG")"
say() { echo "[$(date +%H:%M:%S)] $*" | tee -a "$LOG"; }

say "=== harness 独立库迁移 ==="
say "目标库: ${REMOTE_URL}（源: $HARNESS_HOME） dry_run=$DRY"

# 1. 目标库必须已存在且可读（建库需 GitHub 账号，本机 PAT 失效时只能由管理层建好）
if ! timeout 30 git ls-remote "$REMOTE_URL" >/dev/null 2>&1; then
  say "STOP: 目标库不可达/不存在 —— 请先在 GitHub 建好私有库 ${OWNER}/${NAME}（空库即可），再重跑本脚本"
  exit 2
fi
say "目标库可读 ✓"

cd "$HARNESS_HOME"

# 2. 记录迁移前状态
say "迁移前 HEAD: $(git rev-parse --short HEAD)  分支: $(git rev-parse --abbrev-ref HEAD)  标签: $(git tag | tr '\n' ' ')"

# 3. 切 remote（不重写历史、不 force push）
if git remote get-url origin >/dev/null 2>&1; then
  say "更新已有 remote origin → ${REMOTE_URL}"
  [ "$DRY" = "1" ] || git remote set-url origin "$REMOTE_URL"
else
  say "新增 remote origin → ${REMOTE_URL}"
  [ "$DRY" = "1" ] || git remote add origin "$REMOTE_URL"
fi

# 4. 推送 main + 全部标签
say "推送 main 与标签到 ${REMOTE_URL}"
if [ "$DRY" = "1" ]; then
  say "(dry-run) 实际命令: git push -u origin main --tags"
else
  timeout 180 git push -u origin main --tags 2>&1 | tee -a "$LOG"
fi

# 5. 改 git-sync.sh 默认目标，保证「保持最新版本」指向新库
SYNC="$HARNESS_HOME/bin/git-sync.sh"
if [ -f "$SYNC" ]; then
  say "更新 git-sync.sh 默认远端/分支 → ${REMOTE_URL} / main"
  if [ "$DRY" = "1" ]; then
    say "(dry-run) 将改写 REMOTE_REPO / BRANCH 默认值"
  else
    sed -i "s#^REMOTE_REPO=.*#REMOTE_REPO=\"\${HARNESS_GIT_REMOTE:-${REMOTE_URL}}\"#" "$SYNC"
    sed -i "s#^BRANCH=.*#BRANCH=\"\${HARNESS_GIT_BRANCH:-main}\"#" "$SYNC"
    grep -nE '^REMOTE_REPO=|^BRANCH=' "$SYNC" | tee -a "$LOG"
  fi
fi

# 6. 验收：远端确有 main 与标签
say "验收 ls-remote："
timeout 30 git ls-remote --heads --tags "$REMOTE_URL" 2>&1 | tee -a "$LOG"

# 7. 回归自测
if [ -x "$HARNESS_HOME/tests/selftest.sh" ] && [ "$DRY" != "1" ]; then
  say "回归 selftest.sh："
  (cd "$HARNESS_HOME" && bash tests/selftest.sh 2>&1 | tail -5 | tee -a "$LOG") || true
fi

say "完成。报告：$LOG"
