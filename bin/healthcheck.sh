#!/usr/bin/env bash
# STA-100 Harness / 周期健康检查 + 有限自愈
# 由 systemd timer 每 15 分钟触发，也可手动执行： sudo hctl health
# 全程 0 模型调用（纯 bash + journalctl），不消耗 TOKEN。
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SELF_DIR")"
# shellcheck source=/dev/null
source "$ROOT_DIR/conf/harness.conf"

mkdir -p "$STATE_DIR" "$LOG_DIR"
HEALTH_JSON="$STATE_DIR/health.json"
HEALTH_LOG="$LOG_DIR/health.ndjson"
RESTART_FILE="$STATE_DIR/restarts.json"
RUNLOG="$LOG_DIR/healthcheck.out"
REPAIR_PY="$ROOT_DIR/lib/repair.py"
REPAIR_OUT="$(mktemp)"
trap 'rm -f "$REPAIR_OUT"' EXIT
# 观察窗口（2026-12-08 由 5min 改为 15min，与 systemd timer OnUnitActiveSec=900 对齐）
WIN_MIN="${HEALTH_WINDOW_MIN:-15}"
NOW="$(date +%s)"
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

log() { printf '%s %s\n' "$TS" "$1" >>"$RUNLOG"; }

status="ok"
reasons=""
add_reason() { reasons="${reasons}${reasons:+,}$1"; }

UNIT_EXISTS=false
if systemctl --user list-unit-files 2>/dev/null | grep -q "^${TARGET_SERVICE}.service"; then
  UNIT_EXISTS=true
fi

service_state="unknown"
if [ "$UNIT_EXISTS" = true ]; then
  service_state="$(systemctl --user is-active "$TARGET_SERVICE" 2>/dev/null || true)"
  [ -z "$service_state" ] && service_state="unknown"
fi

err_count=0
empty_count=0
timeout_count=0
if [ "$UNIT_EXISTS" = true ] && command -v journalctl >/dev/null 2>&1; then
  win="$(journalctl --user -u "$TARGET_SERVICE" --since "-${WIN_MIN}min" --no-pager 2>/dev/null || true)"
  err_count="$(printf '%s' "$win" | grep -Eic 'ERROR|Exception|Traceback|panic' || true)"
  empty_count="$(printf '%s' "$win" | grep -Eic 'without visible content|no visible|empty response|NO_REPLY' || true)"
  timeout_count="$(printf '%s' "$win" | grep -Eic 'timeout|timed out|deadline exceeded' || true)"
fi

disk_avail="$(df -Pm / | awk 'NR==2 {print $4}')"
mem_avail="$(awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo)"

# ---------- 判定 ----------
if [ "$UNIT_EXISTS" = true ] && [ "$service_state" != "active" ]; then
  status="critical"; add_reason "service_not_active:$service_state"
fi
if [ "${disk_avail:-0}" -lt "$MIN_DISK_MB" ]; then status="critical"; add_reason "disk_low:${disk_avail}MB"; fi
if [ "${mem_avail:-0}" -lt "$MIN_MEM_MB" ]; then status="critical"; add_reason "mem_low:${mem_avail}MB"; fi
if [ "$err_count" -gt "$MAX_ERROR_LINES_5MIN" ]; then
  [ "$status" = "critical" ] || status="degraded"; add_reason "errors_5min:$err_count"
fi
if [ "$empty_count" -gt "$MAX_EMPTY_REPLY_5MIN" ]; then
  [ "$status" = "critical" ] || status="degraded"; add_reason "empty_reply_5min:$empty_count"
fi
if [ "$timeout_count" -gt "$MAX_TIMEOUT_HITS_5MIN" ]; then
  [ "$status" = "critical" ] || status="degraded"; add_reason "timeouts_5min:$timeout_count"
fi
[ -z "$reasons" ] && reasons="none"

# 自愈结果占位（真正结果由下方 repair.py 合并写入）
restarted=false
restart_note="none"

# ---------- 落盘（先写 health.json，供 repair.py 读取本次判定结果）----------
python3 - "$HEALTH_JSON" <<PY
import json, sys
path = sys.argv[1]
obj = {
    "ts": "$TS",
    "product": "STA-100",
    "harness_version": "$HARNESS_VERSION",
    "status": "$status",
    "reasons": "$reasons".split(","),
    "service": {"name": "$TARGET_SERVICE", "state": "$service_state", "unit_exists": "$UNIT_EXISTS"},
    "metrics": {
        "errors_5min": $err_count,
        "empty_reply_5min": $empty_count,
        "timeouts_5min": $timeout_count,
        "disk_avail_mb": ${disk_avail:-0},
        "mem_avail_mb": ${mem_avail:-0},
    },
    "action": {"restarted": "$restarted", "note": "$restart_note"},
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(obj, f, ensure_ascii=False, indent=2)
PY

# ---------- 自愈 / 自动修理（白名单 · 零模型调用）----------
# 2026-12-08：重启决策从「critical 就重启」收窄到 lib/repair.py 的白名单：
#   service_not_active → 受控重启（冷却 + 每小时上限 + 有会话在跑则 deferred）
#   disk_low           → 清 harness 日志 / 老日志 / 用户 journal
#   mem_low            → 只上报，不 kill
#   errors/empty/timeout → 只上报（重启会打断正在跑的会话）
# degraded 与 critical 都调用，由 repair.py 内部判定该不该动手。
if [ -f "$REPAIR_PY" ]; then
  if [ "$AUTO_RESTART_ON_FAIL" = "true" ] && [ "$AUTO_REPAIR_ENABLED" = "true" ]; then
    python3 "$REPAIR_PY" --execute --health-json "$HEALTH_JSON" --out "$REPAIR_OUT" >>"$RUNLOG" 2>&1 || true
  else
    python3 "$REPAIR_PY" --dry-run --health-json "$HEALTH_JSON" --out "$REPAIR_OUT" >>"$RUNLOG" 2>&1 || true
  fi
  log "repair invoked status=$status auto_repair=${AUTO_REPAIR_ENABLED:-false}"
else
  echo "$TS repair module missing: $REPAIR_PY" >>"$RUNLOG"
fi

# ---------- 合并修理结果（只追加 repair 字段，不删改原有字段）+ 追加健康流水 ----------
python3 - "$HEALTH_JSON" "$HEALTH_LOG" "$REPAIR_OUT" <<'PY'
import json, os, sys
path, logpath, rout = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    obj = json.load(open(path, encoding="utf-8"))
except Exception:
    obj = {}
repair = None
if os.path.exists(rout):
    try:
        repair = json.load(open(rout, encoding="utf-8"))
    except Exception:
        repair = None
obj["repair"] = repair if repair is not None else {"result": "not_run"}
act = obj.get("action") or {}
if isinstance(repair, dict):
    act["restarted"] = "true" if repair.get("restarted") else "false"
    note = repair.get("result") or "none"
    for a in repair.get("actions", []):
        note = "%s:%s" % (a.get("action"), a.get("result"))
    act["note"] = note
obj["action"] = act
with open(path, "w", encoding="utf-8") as f:
    json.dump(obj, f, ensure_ascii=False, indent=2)
with open(logpath, "a", encoding="utf-8") as f:
    f.write(json.dumps(obj, ensure_ascii=False) + "\n")
PY

if [ -f "$HEALTH_LOG" ] && [ "$(stat -c%s "$HEALTH_LOG" 2>/dev/null || echo 0)" -gt 5242880 ]; then
  mv "$HEALTH_LOG" "$HEALTH_LOG.1"
fi

# ---------- 飞轮自动捕获（V2.0 · 零模型调用）----------
# 四路来源：guard.ndjson(success=false) / repair.ndjson(失败|deferred) /
#           health.ndjson(degraded|critical) / circuit.json(熔断触发)
# 只写「事件层」memory/flywheel_events.jsonl（原始流水）；
# 正文层 ERROR_PREVENTION.md 仍需人工归因后回写（引擎不自动改权威册）。
if [ "${FLYWHEEL_ENABLED:-false}" = "true" ] && [ "${FLYWHEEL_CAPTURE_ENABLED:-false}" = "true" ]; then
  if [ -f "$ROOT_DIR/lib/flywheel.py" ]; then
    python3 "$ROOT_DIR/lib/flywheel.py" capture >>"$RUNLOG" 2>&1 || true
    log "flywheel capture invoked"
  fi
fi

# ---------- 告警 ----------
if [ -n "${ALERT_WEBHOOK}" ] && [ "$status" != "ok" ]; then
  key="$STATE_DIR/.last_alert"
  last_alert=0
  [ -f "$key" ] && last_alert="$(cat "$key" 2>/dev/null || echo 0)"
  if [ $((NOW - last_alert)) -ge "$ALERT_MIN_INTERVAL_SEC" ]; then
    payload="$(python3 -c "import json,sys;print(json.dumps({'product':'STA-100','status':sys.argv[1],'reasons':sys.argv[2],'service':sys.argv[3]}))" "$status" "$reasons" "$service_state")"
    curl -sS -m 8 -H 'Content-Type: application/json' -d "$payload" "$ALERT_WEBHOOK" >/dev/null 2>&1 || true
    echo "$NOW" >"$key"
  fi
fi

cat "$HEALTH_JSON"

if [ "$status" = "critical" ]; then exit 1; fi
exit 0
