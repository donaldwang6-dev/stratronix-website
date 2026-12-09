#!/usr/bin/env bash
# STA-100 Harness / fastpath 15 分钟周期（零模型调用 · 纯 bash + python3）
#
# 流程（每一步独立失败、互不阻断）：
#   1) probe            会话/通道状态探针（只读）
#   2) ack --auto       对「探针判定 WAITING_REPLY/BUSY_LONG 且用户消息未被回复」的会话自动秒回
#   3) route --dispatch 产出长活外迁方案并写入派发队列
#   4) dispatch         把派发队列物化成**真实 isolated 子会话**（openclaw cron add --session isolated）
#   5) quota-relay      配额接力判定（配额将尽 → 切排班备选 / 降级为外迁）
#
# 硬约束：全程 0 模型调用；禁嵌套派生；禁 fork；不重启 gateway；每个外部命令带超时；
#         同一失败最多重试 2 次；失败只记流水不抛栈。
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SELF_DIR")"
# shellcheck source=/dev/null
source "$ROOT_DIR/conf/harness.conf"

DRY=0
if [ "${1:-}" = "--dry-run" ]; then DRY=1; fi

FP_STATE_DIR="${FASTPATH_STATE_DIR:-$HOME/.local/state/sta100-harness/fastpath}"
mkdir -p "$FP_STATE_DIR"
RUNLOG="$FP_STATE_DIR/cycle.log"
PROBE_JSON="$FP_STATE_DIR/probe.json"

# 单步超时（秒）
STEP_TIMEOUT="${FASTPATH_CYCLE_STEP_TIMEOUT_SEC:-240}"
# 单步最多重试次数（同一失败最多重试 2 次 → 总尝试 3 次）
MAX_RETRY=2

log() {
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" >>"$RUNLOG"
}

run_step() {
  # run_step <名称> <输出文件|-> <命令...>
  local name="$1"; shift
  local outfile="$1"; shift
  local attempt=0 rc=1
  while [ "$attempt" -le "$MAX_RETRY" ]; do
    attempt=$((attempt + 1))
    if [ "$outfile" = "-" ]; then
      timeout "$STEP_TIMEOUT" "$@" >>"$RUNLOG" 2>&1
    else
      timeout "$STEP_TIMEOUT" "$@" >"$outfile" 2>>"$RUNLOG"
    fi
    rc=$?
    if [ "$rc" -eq 0 ]; then
      log "step=$name rc=0 attempt=$attempt ok"
      return 0
    fi
    log "step=$name rc=$rc attempt=$attempt failed"
    sleep 5
  done
  log "step=$name rc=$rc abandoned after $attempt attempts"
  return "$rc"
}

log "cycle start dry=$DRY"

# 1) 探针（只读）
run_step probe "$PROBE_JSON" python3 "$ROOT_DIR/lib/fastpath.py" probe --json || true

# 2) 自动秒回（双闸：显式 --send + FASTPATH_ACK_SEND=true）
if [ "$DRY" = "1" ]; then
  run_step ack - python3 "$ROOT_DIR/lib/fastpath.py" ack --auto --dry-run || true
else
  run_step ack - python3 "$ROOT_DIR/lib/fastpath.py" ack --auto --send || true
fi

# 3) 外迁方案 → 派发队列
if [ "$DRY" = "1" ]; then
  run_step route - python3 "$ROOT_DIR/lib/fastpath.py" route --json || true
else
  run_step route - python3 "$ROOT_DIR/lib/fastpath.py" route --dispatch || true
fi

# 4) 实际派发（物化成真实 isolated 子会话）
if [ "$DRY" = "1" ]; then
  run_step dispatch - python3 "$ROOT_DIR/lib/fastpath.py" dispatch --dry-run || true
else
  run_step dispatch - python3 "$ROOT_DIR/lib/fastpath.py" dispatch || true
fi

# 5) 配额接力判定（零模型；不改排班）
run_step quota - python3 "$ROOT_DIR/lib/quota_relay.py" apply || true

log "cycle end"
exit 0
