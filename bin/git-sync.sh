#!/usr/bin/env bash
# Harness 代码同步（入 git 后保持最新版本）
# 纯代码，0 模型调用，0 网络请求（仅在 push 时走 git/SSH）
# 授权：公司管理层 2026-12-09「拍板 Harness git 到最新版本」
#
# 用法：
#   bin/git-sync.sh              # 提交工作区改动 + 推远端分支
#   bin/git-sync.sh "自定义提交信息"
#   bin/git-sync.sh --status     # 只看状态，不提交不推送
#
# 远端默认走 SSH（SSH key 有效）；本机 GitHub PAT 已失效（401），
# 因此默认不使用 https + token。等 PAT 修复后可用环境变量覆盖：
#   HARNESS_GIT_REMOTE=https://github.com/<owner>/<repo>.git
#
# 铁律 173（个人真实姓名不入交付物）：仓库/账号**不写死在本文件里**，
# 由本机本地配置 conf/git.local.conf 提供（该文件已 gitignore，不随包外发）：
#   HARNESS_GIT_REMOTE=git@github.com:<公司账号>/<repo>.git
#   HARNESS_GIT_BRANCH=<分支>
# 环境变量优先级高于本地配置文件。
set -euo pipefail

HARNESS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_CONF="$HARNESS_DIR/conf/git.local.conf"

read_local_conf() {
  # 读取 KEY=VALUE（只解析、不执行 shell；$HOME 会展开）
  [ -f "$LOCAL_CONF" ] || return 0
  local key="$1" line
  line="$(grep -E "^${key}=" "$LOCAL_CONF" | tail -1 || true)"
  [ -n "$line" ] || return 0
  printf '%s' "${line#*=}" | sed "s|^\"||; s|\"$||; s|\$HOME|$HOME|g"
}

REMOTE_REPO="${HARNESS_GIT_REMOTE:-$(read_local_conf HARNESS_GIT_REMOTE)}"
BRANCH="${HARNESS_GIT_BRANCH:-$(read_local_conf HARNESS_GIT_BRANCH)}"
BRANCH="${BRANCH:-main}"
GIT_NAME="${HARNESS_GIT_NAME:-OpenClaw Assistant}"
GIT_EMAIL="${HARNESS_GIT_EMAIL:-assistant@openclaw.ai}"

cd "$HARNESS_DIR"

if [ ! -d .git ]; then
  echo "[harness-git] 错误：$HARNESS_DIR 不是 git 仓库" >&2
  exit 1
fi

if [ -z "$REMOTE_REPO" ]; then
  echo "[harness-git] 未配置远端：请设置 conf/git.local.conf 的 HARNESS_GIT_REMOTE，"
  echo "[harness-git] 或用环境变量 HARNESS_GIT_REMOTE / HARNESS_GIT_BRANCH 覆盖。" >&2
  exit 64
fi

echo "[harness-git] 目录：$HARNESS_DIR"
echo "[harness-git] 远端：$REMOTE_REPO  分支：$BRANCH"
echo "[harness-git] 当前 HEAD：$(git rev-parse --short HEAD)  $(git log -1 --format=%s)"

if [ "${1:-}" = "--status" ]; then
  echo "[harness-git] 工作区状态："
  git status -sb
  echo "[harness-git] 已跟踪文件数：$(git ls-files | wc -l)"
  echo "[harness-git] 标签：$(git tag -l | tr '\n' ' ')"
  exit 0
fi

MSG="${1:-chore: harness sync $(date +%Y%m%d-%H%M%S)}"

git add -A
if git diff --cached --quiet; then
  echo "[harness-git] 无改动，跳过提交"
else
  git -c user.name="$GIT_NAME" -c user.email="$GIT_EMAIL" commit -q -m "$MSG"
  echo "[harness-git] 已提交：$(git rev-parse --short HEAD)"
fi

git push "$REMOTE_REPO" "main:refs/heads/$BRANCH"
echo "[harness-git] 推送完成 → $BRANCH"
