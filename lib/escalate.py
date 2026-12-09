#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""escalate.py — STA-100 Harness 异常 → 「停手上报」链路（零模型调用 · 2026-12-08）

链路：
  harness 健康流水 ~/.local/state/sta100-harness/log/health.ndjson
      → 找出「新的」degraded / critical 事件（按 ts + reasons 去重）
      → a) 摘要追加到 workspace/logs/harness_escalation.log
      → b) 上报件写入真实 outbox：~/.openclaw/agent-inbox/jerry/outbox/ALERT-HARNESS-<日期>.txt
      → c) 最新未读异常写入 ~/.openclaw/state/jerry_stop_pending.json
             （scripts/guard_token_burn.py 会读它 → 每轮开工第一动作就能看见异常）

铁律：
  * 零模型调用（纯 stdlib）
  * 去重必须稳：同一事件（ts + reasons）绝不重复上报
  * 只读 harness 流水，不改 harness 任何文件；不 kill、不重启
  * --dry-run 只打印，不写盘

2026-12-09 公司管理层拍板：停手上报只报 critical。
  * degraded（上游慢 / 日志噪声级）默认只进本地日志 logs/harness_escalation.log，
    不写 outbox、不打停手标记 → 一晚上不再刷十几条告警噪音。
  * 例外（防漏报）：degraded 持续 STREAM 连续体检（默认 3 次 = 45 分钟）→ 升级为
    critical 上报一次；之后每再持续 4 次（1 小时）复报一次。
  * guard.ndjson 运行失败 / lane 超时（用户端看得见的失败）本身已标 critical，不受此收紧影响。
  * 阈值可用 env 覆盖：HARNESS_ESC_MIN_STATUS / HARNESS_DEGRADED_STREAK / HARNESS_DEGRADED_WINDOW_MIN

用法：
  python3 lib/escalate.py            # 巡检 + 上报
  python3 lib/escalate.py --dry-run  # 只打印
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from hconf import load_conf  # noqa: E402  （统一配置读取，零模型调用）

CONF = load_conf()

HOME = os.path.expanduser("~")
WS = os.path.join(HOME, ".openclaw", "workspace")
STATE_DIR = os.path.join(HOME, ".openclaw", "state")
# 路径允许 env 覆盖（便于离线自测，不影响生产默认值）
HARNESS_NDJSON = os.environ.get("HARNESS_NDJSON") or os.path.join(
    HOME, ".local", "state", "sta100-harness", "log", "health.ndjson")
ESC_LOG = os.environ.get("HARNESS_ESC_LOG") or CONF.get("ESC_LOG") or os.path.join(WS, "logs", "harness_escalation.log")
OUTBOX = os.environ.get("HARNESS_OUTBOX") or CONF.get("ESC_OUTBOX") or os.path.join(HOME, ".openclaw", "agent-inbox", "jerry", "outbox")
STOP_PENDING = os.environ.get("HARNESS_STOP_PENDING") or CONF.get("ESC_STOP_PENDING") or os.path.join(STATE_DIR, "jerry_stop_pending.json")
ESC_STATE = os.environ.get("HARNESS_ESC_STATE") or CONF.get("ESC_STATE") or os.path.join(STATE_DIR, "harness_escalation_state.json")

SEEN_MAX = 2000
ABNORMAL = ("degraded", "critical")
MAX_REPORT_PER_RUN = 20

# ---- 2026-12-09 公司管理层：停手上报只报 critical（degraded 降噪）------------------------
MIN_STATUS = os.environ.get("HARNESS_ESC_MIN_STATUS") or CONF.get("ESC_MIN_STATUS") or "critical"
# degraded 连续多少次体检（每次 15 分钟）算「持续劣化」，值得升级上报一次
DEGRADED_STREAK = int(os.environ.get("HARNESS_DEGRADED_STREAK") or CONF.get("ESC_DEGRADED_STREAK") or 3)
# 持续劣化计数的时间窗（分钟）：只统计窗口内的 degraded，超窗不算连续
DEGRADED_WINDOW_MIN = int(os.environ.get("HARNESS_DEGRADED_WINDOW_MIN") or CONF.get("ESC_DEGRADED_WINDOW_MIN") or 45)
# 持续劣化后，每再持续多少次复报一次（3 次后 → 第 7 次 → 第 11 次…，约每小时一次）
DEGRADED_REPEAT_EVERY = int(os.environ.get("HARNESS_DEGRADED_REPEAT_EVERY") or CONF.get("ESC_DEGRADED_REPEAT_EVERY") or 4)

# ---- 2026-12-08 22:45 扩展：补 harness 的真盲区 --------------------------------
# 盲区事实（实测）：harness 健康流水只统计 errors_5min / timeouts_5min 计数，
# 看不见「lane 超时把整次运行杀掉」→ 用户端看到 Something went wrong / UNAVAILABLE。
# 今天 lane task error 6 次（main 2 / session 3 / subagent 1），guard.ndjson agent_end
# success=false 16 次（其中 15 次 durationMs ≈ 1,800,000 / 2,400,000 = 撞超时被杀）。
# 下面两个信号源补上这个盲区，与 health.ndjson 走同一套去重 + 上报 + 停手标记。
GUARD_NDJSON = os.environ.get("HARNESS_GUARD_NDJSON") or os.path.join(
    HOME, ".local", "state", "sta100-harness", "log", "guard.ndjson")
# 2026-12-09 公司管理层：元看门狗异常（HARNESS 自身失效）也归 critical 上报
SELFCHECK_NDJSON = os.environ.get("HARNESS_SELFCHECK_NDJSON") or os.path.join(
    HOME, ".local", "state", "sta100-harness", "log", "selfcheck.ndjson")
JOURNAL_UNIT = os.environ.get("HARNESS_JOURNAL_UNIT") or "openclaw-gateway"
JOURNAL_FILE = os.environ.get("HARNESS_JOURNAL_FILE") or ""   # 注入测试用（读文件代替 journalctl）
JOURNAL_SINCE = os.environ.get("HARNESS_JOURNAL_SINCE") or "-30min"
LANE_KILL_MS = 1700000   # 运行耗时 ≥ 此值 = 撞 lane 超时被杀的嫌疑


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_stamp() -> str:
    return datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def event_key(row: dict) -> str:
    reasons = row.get("reasons") or []
    if isinstance(reasons, str):
        reasons = [reasons]
    return "%s|%s" % (row.get("ts", ""), ",".join(sorted(str(r) for r in reasons)))


def load_events():
    """读 harness 健康流水，返回 (异常事件列表, 连续 degraded 统计)

    连续 degraded = health 流水里**尾部连续**的 degraded 条数（中间出现 ok/critical 即断），
    且只统计 DEGRADED_WINDOW_MIN 时间窗内的条目（防「harness 很久没跑」被误算成持续劣化）。
    """
    events = []
    tail = []          # 尾部连续 degraded 的原始行
    last_ts = None     # 流水里最新一条的 ts（作为窗口基准）
    try:
        with open(HARNESS_NDJSON, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                ts = row.get("ts")
                if ts:
                    last_ts = ts
                if row.get("status") in ABNORMAL:
                    events.append(row)
                    if row.get("status") == "degraded":
                        tail.append(row)
                    else:
                        tail = []
                else:
                    tail = []
    except FileNotFoundError:
        return [], {"streak": 0, "last_ts": None}

    # 窗口裁剪：只保留距流水最新一条 ts 在 DEGRADED_WINDOW_MIN 内的尾部 degraded
    # 基准用「流水最后一条 ts」（不限于 degraded）→ harness 停更很久时不会把旧数据误算成「持续劣化」
    streak = 0
    base = None
    if last_ts:
        try:
            base = datetime.strptime(last_ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except Exception:
            base = None
    counted = []
    for row in reversed(tail):
        ts = row.get("ts")
        if not ts:
            streak += 1
            counted.append(row)
            continue
        try:
            t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except Exception:
            streak += 1
            counted.append(row)
            continue
        if base is not None and (base - t).total_seconds() > DEGRADED_WINDOW_MIN * 60:
            break
        streak += 1
        counted.append(row)
    # streak 起点 ts = 这一轮连续劣化的最早一条 → 用来识别「是不是新一轮连续」
    streak_start_ts = counted[-1].get("ts") if counted else None
    return events, {"streak": streak, "last_ts": (tail[-1].get("ts") if tail else None),
                    "streak_start_ts": streak_start_ts}
    return events, {"streak": streak, "last_ts": (tail[-1].get("ts") if tail else None)}


def load_selfcheck_failures():
    """元看门狗异常 = HARNESS 自身出问题（timer 停摆 / 体检断流 / gateway 探活失败）"""
    events = []
    try:
        with open(SELFCHECK_NDJSON, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("kind") != "selfcheck":
                    continue
                if row.get("status") != "critical":
                    continue
                events.append({
                    "ts": row.get("ts") or "",
                    "status": "critical",
                    "reasons": ["harness_selfcheck_failed", str(row.get("item") or "")],
                    "metrics": {},
                    "service": {"name": "harness-selfcheck", "state": "failed"},
                    "action": {"restarted": "false",
                               "note": str(row.get("detail") or "")},
                })
    except FileNotFoundError:
        return []
    return events


def load_guard_failures():
    """agent_end success=false = 一次运行真失败（不是日志噪声，是用户看得见的失败）"""
    events = []
    try:
        with open(GUARD_NDJSON, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("kind") != "agent_end" or row.get("success") is not False:
                    continue
                try:
                    dur = int(row.get("durationMs") or 0)
                except Exception:
                    dur = 0
                reasons = ["agent_run_failed"]
                if dur >= LANE_KILL_MS:
                    reasons.append("lane_timeout_suspect")
                events.append({
                    "ts": row.get("ts"),
                    "status": "critical",
                    "reasons": reasons,
                    "metrics": {"run_failed": 1, "duration_ms": dur},
                    "service": {"name": "agent-run", "state": "failed"},
                    "action": {"restarted": "false",
                               "note": "run failed%s" % (" (撞 lane 超时嫌疑)" if dur >= LANE_KILL_MS else "")},
                })
    except FileNotFoundError:
        pass
    return events


def _journal_lines():
    if JOURNAL_FILE:
        try:
            with open(JOURNAL_FILE, encoding="utf-8", errors="ignore") as fh:
                return fh.read().splitlines()
        except OSError:
            return []
    cmd = ["journalctl", "--user", "-u", JOURNAL_UNIT, "--since", JOURNAL_SINCE,
           "--no-pager", "-o", "short-iso"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        return (proc.stdout or "").splitlines()
    except Exception:
        return []


def load_lane_timeouts():
    """lane task error / task timed out = 会话被杀 = 用户端报 Something went wrong"""
    events = []
    seen = set()
    for line in _journal_lines():
        if "lane task error" not in line and "task timed out after" not in line:
            continue
        m_lane = re.search(r"lane=([A-Za-z0-9:_\-.]+)", line)
        m_dur = re.search(r"durationMs=(\d+)", line)
        if not m_dur:
            m_dur = re.search(r"timed out after (\d+)ms", line)
        lane = m_lane.group(1) if m_lane else "unknown"
        try:
            dur = int(m_dur.group(1)) if m_dur else 0
        except Exception:
            dur = 0
        key = "%s|%s|%s" % (lane, dur, "failover" if "errorCode=UNAVAILABLE" in line else "kill")
        if key in seen:
            continue
        seen.add(key)
        reasons = ["lane_timeout", "lane=%s" % lane]
        if "errorCode=UNAVAILABLE" in line:
            reasons.append("user_visible_error")
        events.append({
            "ts": (line[:24].strip() or now_iso()),
            "status": "critical",
            "reasons": reasons,
            "metrics": {"lane_timeouts": 1, "duration_ms": dur},
            "service": {"name": lane, "state": "killed"},
            "action": {"restarted": "false", "note": "lane task timeout -> 用户端报错"},
        })
    return events


def summarize(row: dict) -> str:
    reasons = row.get("reasons") or []
    if isinstance(reasons, str):
        reasons = [reasons]
    m = row.get("metrics") or {}
    svc = row.get("service") or {}
    act = row.get("action") or {}
    rp = row.get("repair") or {}
    extra = ""
    if m.get("run_failed"):
        extra += " run_failed=%s" % m.get("run_failed")
    if m.get("lane_timeouts"):
        extra += " lane_timeouts=%s" % m.get("lane_timeouts")
    if m.get("duration_ms"):
        extra += " duration_ms=%s" % m.get("duration_ms")
    return ("status=%s reasons=%s service=%s=%s | errors=%s empty=%s timeouts=%s disk=%sMB mem=%sMB%s | "
            "restarted=%s note=%s repair=%s") % (
        row.get("status"), ",".join(reasons), svc.get("name"), svc.get("state"),
        m.get("errors_5min"), m.get("empty_reply_5min"), m.get("timeouts_5min"),
        m.get("disk_avail_mb"), m.get("mem_avail_mb"), extra,
        act.get("restarted"), act.get("note"), (rp.get("result") if isinstance(rp, dict) else None) or "n/a")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写盘")
    ap.add_argument("--no-journal", action="store_true", help="跳过 journal lane 超时扫描")
    ap.add_argument("--ack", action="store_true", help="人工确认：清掉停手待办标记（我已向公司管理层汇报后调用）")
    args = ap.parse_args()

    if args.ack:
        pending = read_json(STOP_PENDING, {}) or {}
        write_json(STOP_PENDING, {"pending": False, "acked": True, "acked_ts": now_iso(),
                                  "last_event_ts": pending.get("event_ts"),
                                  "last_summary": pending.get("summary"),
                                  "note": "值班 Agent 已确认并汇报，停手标记解除"})
        print("[escalate] 已确认解除停手标记 → %s" % STOP_PENDING)
        return 0

    events, deg_info = load_events()
    events += load_guard_failures()
    events += load_selfcheck_failures()
    if not args.no_journal:
        events += load_lane_timeouts()
    state = read_json(ESC_STATE, {})
    seen = list(state.get("seen") or [])
    seen_set = set(seen)
    first_run = not state.get("initialized")

    new_events = []
    for row in events:
        k = event_key(row)
        if k in seen_set:
            continue
        seen_set.add(k)
        new_events.append(row)

    if first_run:
        # 首次运行：把历史事件全部标记为已读，避免一次性把过去 587 条倒出来
        seen = list(seen_set)[-SEEN_MAX:]
        if args.dry_run:
            print("[escalate] dry-run：首次初始化，历史异常 %d 条标记为已读（不写盘）" % len(events))
            return 0
        write_json(ESC_STATE, {"seen": seen, "initialized": True, "last_run": now_iso(),
                                "last_reported": 0})
        print("[escalate] 初始化完成：历史异常 %d 条已标记为已读（本次不补报）" % len(events))
        return 0

    # ---- 2026-12-09 公司管理层：只报 critical；degraded 降噪 --------------------------------
    # 分流：critical → 上报 + 停手标记；degraded → 只进本地日志，不吵人。
    critical_new = [r for r in new_events if str(r.get("status")) == "critical"]
    degraded_new = [r for r in new_events if str(r.get("status")) == "degraded"]

    # 持续劣化升级：尾部连续 degraded 达阀值 → 合成一条 critical 上报
    streak = int(deg_info.get("streak") or 0)
    streak_start_ts = deg_info.get("streak_start_ts")
    last_escalated = int(state.get("degraded_escalated_streak") or 0)
    last_start_ts = state.get("degraded_escalated_start_ts")
    esc_seq = int(state.get("degraded_escalate_seq") or 0)
    sustained = None
    if streak >= DEGRADED_STREAK:
        # 判断是不是「新一轮连续」：streak 起点 ts 变了 = 中间断过（degraded→ok→degraded）
        is_new_round = (last_start_ts != streak_start_ts)
        if is_new_round or last_escalated == 0 or (streak - last_escalated) >= DEGRADED_REPEAT_EVERY:
            esc_seq += 1
            sustained = {
                "ts": deg_info.get("last_ts") or now_iso(),
                "status": "critical",
                "reasons": ["degraded_sustained", "streak=%d" % streak, "seq=%d" % esc_seq],
                "metrics": {"degraded_streak": streak},
                "service": {"name": "openclaw-gateway", "state": "degraded_sustained"},
                "action": {"restarted": "false",
                           "note": "degraded 连续 %d 次体检（>=%d 分钟窗口）未自愈，升级上报" % (streak, DEGRADED_WINDOW_MIN)},
            }
            last_escalated = streak
            last_start_ts = streak_start_ts

    report = (critical_new + ([sustained] if sustained else []))
    report = report[-MAX_REPORT_PER_RUN:]

    # degraded 只写本地日志（不写 outbox、不打停手标记）
    if degraded_new:
        if args.dry_run:
            print("[escalate] degraded %d 条（按新策略只入本地日志，不上报）：" % len(degraded_new))
            for row in degraded_new[-5:]:
                print("  - %s | %s" % (row.get("ts"), summarize(row)))
        else:
            os.makedirs(os.path.dirname(ESC_LOG) or ".", exist_ok=True)
            with open(ESC_LOG, "a", encoding="utf-8") as fh:
                for row in degraded_new:
                    fh.write("%s | DEGRADED(仅记录) | %s\n" % (now_iso(), summarize(row)))

    if not report:
        seen = list(seen_set)[-SEEN_MAX:]
        if not args.dry_run:
            write_json(ESC_STATE, {"seen": seen, "initialized": True, "last_run": now_iso(),
                                    "last_reported": 0,
                                    "degraded_escalated_streak": last_escalated,
                                    "degraded_escalated_start_ts": last_start_ts,
                                    "degraded_escalate_seq": esc_seq})
        if args.dry_run:
            print("[escalate] 无 critical（degraded 连续 %d 次，未达升级阀值 %d）→ 静默" % (streak, DEGRADED_STREAK))
        return 0

    print("[escalate] 新异常 %d 条（上报最近 %d 条）" % (len(report), len(report)))

    if args.dry_run:
        for row in report:
            print("  - %s | %s" % (row.get("ts"), summarize(row)))
        return 0

    os.makedirs(OUTBOX, exist_ok=True)
    os.makedirs(os.path.dirname(ESC_LOG) or ".", exist_ok=True)
    day = time.strftime("%Y-%m-%d")
    outbox_path = os.path.join(OUTBOX, "ALERT-HARNESS-%s.txt" % day)

    existing = ""
    if os.path.exists(outbox_path):
        try:
            with open(outbox_path, encoding="utf-8") as fh:
                existing = fh.read()
        except OSError:
            existing = ""

    # 只追加**新写入**的条目（2026-12-09 修：原逻辑用 len(lines)>4 判定，
    # 当 outbox 文件已存在时 lines 只含新条目（头部不再追加），
    # 1~2 条新事件会因为长度不足 4 而整份不写 —— 实际丢告警，但日志照样打印「已上报」）
    new_rows = []
    for row in report:
        key = event_key(row)
        if key in existing:
            continue  # 双保险：文件里已有就不重复写
        new_rows.append(row)

    if not existing.strip():
        with open(outbox_path, "a", encoding="utf-8") as fh:
            fh.write("STA-100 Harness 异常上报 %s\n" % local_stamp())
            fh.write("来源：harness 健康流水 health.ndjson + guard.ndjson 运行失败 + "
                     "selfcheck.ndjson 元看门狗异常 + gateway 日志 lane 超时\n")
            fh.write("性质：harness 判 degraded/critical，自动修理由 harness 白名单执行"
                     "（不 kill 业务进程）\n\n")

    if new_rows:
        body = []
        for row in new_rows:
            body.append("[%s] %s" % (row.get("ts"), summarize(row)))
            body.append("")
        with open(outbox_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(body) + "\n")

    with open(ESC_LOG, "a", encoding="utf-8") as fh:
        for row in report:
            fh.write("%s | %s\n" % (now_iso(), summarize(row)))

    # 停手上报标记：最新一条未读异常
    latest = report[-1]
    write_json(STOP_PENDING, {
        "pending": True,
        "ts": now_iso(),
        "source": "sta100-harness",
        "status": latest.get("status"),
        "reasons": latest.get("reasons") or [],
        "event_ts": latest.get("ts"),
        "summary": summarize(latest),
        "note": "harness 异常待人工确认（停手上报链路，lib/escalate.py 生成）",
    })

    seen = list(seen_set)[-SEEN_MAX:]
    write_json(ESC_STATE, {"seen": seen, "initialized": True, "last_run": now_iso(),
                            "last_reported": len(report),
                            "degraded_escalated_streak": last_escalated,
                            "degraded_escalated_start_ts": last_start_ts,
                            "degraded_escalate_seq": esc_seq})
    print("[escalate] 已上报 %d 条 → %s" % (len(new_rows), outbox_path))
    print("[escalate] 停手标记 → %s" % STOP_PENDING)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
