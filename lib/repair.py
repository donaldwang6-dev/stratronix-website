#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 自动修理（白名单 · 零模型调用 · 2026-12-08）

设计原则（与 AGENTS.md 铁律 H4/H5/H6 一致）：
  * **零模型调用**：纯 python3 标准库，不 import 任何 LLM SDK。
  * **白名单修理**：只有下面 4 类动作，任何其它情况一律「只记录不上报、不动手」。
  * **默认 dry-run**：不带 --execute 时只打印意图，绝不执行任何写操作。
  * **不打断会话**：重启 gateway 前先探测是否有 agent 会话正在跑；在跑 → 记 deferred。
  * **不 kill**：内存不足只上报，绝不杀任何进程（禁任意 kill）。

允许触碰的路径（白名单，除此之外一律不动）：
  * harness 自身状态与日志：$STATE_DIR（~/.local/state/sta100-harness）
  * ~/.openclaw/logs 下 7 天前的 .log 类普通文件（不含 jsonl 台账）
  * 用户级 journal（journalctl --user --vacuum-time=7d）
  * openclaw-gateway 用户服务（systemctl --user restart）
  * ~/.openclaw/state/harness_last_repair.json（本次修理摘要）

用法：
  python3 repair.py --dry-run          # 只打印将要做的动作（默认行为）
  python3 repair.py --execute          # 真执行（仍受 AUTO_REPAIR_ENABLED / 冷却 / 每小时上限约束）
  python3 repair.py --execute --out /tmp/x.json   # 把摘要 JSON 写到文件
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

HARNESS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_PATH = os.path.join(HARNESS_ROOT, "conf", "harness.conf")

HOME = os.path.expanduser("~")
OPENCLAW_STATE = os.path.join(HOME, ".openclaw", "state")
OPENCLAW_LOGS = os.path.join(HOME, ".openclaw", "logs")
AGENTS_DIR = os.environ.get("REPAIR_AGENTS_DIR") or os.path.join(HOME, ".openclaw", "agents")
LAST_REPAIR_JSON = os.path.join(OPENCLAW_STATE, "harness_last_repair.json")

# 会话「正在跑」的判定：锁文件存在，且对应会话文件在 ACTIVE_SESSION_MAX_AGE_SEC 内有写入
ACTIVE_SESSION_MAX_AGE_SEC = int(os.environ.get("REPAIR_ACTIVE_SESSION_MAX_AGE", "1800"))

# 磁盘清理：只碰这些后缀的普通文件，且必须老于 CLEANUP_MIN_AGE_DAYS 天
CLEANUP_MIN_AGE_DAYS = int(os.environ.get("REPAIR_CLEANUP_MIN_AGE_DAYS", "7"))
CLEANUP_SUFFIXES = (".log", ".log.1", ".log.2", ".old", ".txt")
# 明确不碰的台账类文件（机器可读审计流水，删了会断链）
CLEANUP_DENY_SUBSTR = ("audit", "ledger", "ndjson", "jsonl", "state.json")

HEALTH_NDJSON_KEEP_LINES = 5000


# ------------------------------------------------------------------ 配置读取
def load_conf(path: str = CONF_PATH) -> dict:
    """解析 harness.conf（简单 KEY="VALUE" 形式），不执行 shell。"""
    conf = {}
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return conf
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        conf[key] = val
    return conf


def conf_bool(conf: dict, key: str, default: bool = False) -> bool:
    return str(conf.get(key, str(default)).strip()).lower() in ("1", "true", "yes", "on")


def conf_int(conf: dict, key: str, default: int) -> int:
    try:
        return int(str(conf.get(key, default)).strip())
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ 工具函数
def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def run(cmd: list, timeout: int = 60) -> tuple:
    """执行外部命令，返回 (rc, stdout+stderr 截断)。所有命令都带 timeout。"""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        return p.returncode, out[:2000]
    except subprocess.TimeoutExpired:
        return 124, "timeout after %ss" % timeout
    except Exception as exc:  # pragma: no cover
        return 1, "exec error: %s" % exc


# ------------------------------------------------------------------ 会话探测
def active_sessions() -> list:
    """返回正在跑的 agent 会话列表（锁文件存在 + 对应会话文件近期有写入）。"""
    hits = []
    now = time.time()
    pattern = os.path.join(AGENTS_DIR, "*", "sessions", "*.jsonl.lock")
    for lock in sorted(glob.glob(pattern)):
        try:
            lock_age = now - os.path.getmtime(lock)
        except OSError:
            continue
        sess = lock[:-5]  # 去掉 ".lock"
        try:
            sess_age = now - os.path.getmtime(sess)
        except OSError:
            sess_age = lock_age
        age = min(lock_age, sess_age)
        if age <= ACTIVE_SESSION_MAX_AGE_SEC:
            hits.append({
                "lock": lock,
                "session": os.path.basename(sess),
                "age_sec": int(age),
            })
    return hits


# ------------------------------------------------------------------ 冷却 / 上限
def history_path(state_dir: str) -> str:
    return os.path.join(state_dir, "repair_history.json")


def load_history(state_dir: str) -> list:
    hist = read_json(history_path(state_dir))
    if not isinstance(hist, list):
        return []
    return [int(x) for x in hist if isinstance(x, (int, float))]


def prune_history(hist: list, now: int) -> list:
    return [t for t in hist if now - t < 3600]


def note_action(log_path: str, reason: str, action: str, result: str, dry_run: bool = False) -> None:
    rec = {
        "ts": now_iso(),
        "reason": reason,
        "action": action,
        "result": result,
        "dry_run": dry_run,
    }
    try:
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ 各项修理
def repair_gateway_service(conf: dict, state_dir: str, log_path: str, dry_run: bool, out: dict) -> None:
    """service_not_active → 受控重启 openclaw-gateway（冷却 + 每小时上限 + 会话保护）。"""
    service = os.environ.get("REPAIR_TARGET_SERVICE") or conf.get("TARGET_SERVICE", "openclaw-gateway")
    unit = "%s.service" % service
    cooldown = conf_int(conf, "REPAIR_COOLDOWN_SEC", 600)
    cap = conf_int(conf, "REPAIR_MAX_PER_HOUR", 3)
    now = int(time.time())

    hist = prune_history(load_history(state_dir), now)
    last = hist[-1] if hist else 0

    if last and (now - last) < cooldown:
        msg = "SKIP:cooldown,%ds<%ds" % (now - last, cooldown)
        note_action(log_path, "service_not_active", "restart_gateway", msg, dry_run)
        out["actions"].append({"reason": "service_not_active", "action": "restart_gateway",
                               "result": msg, "done": False})
        out["restarted"] = False
        return

    if len(hist) >= cap:
        msg = "SKIP:cap,%d/%d" % (len(hist), cap)
        note_action(log_path, "service_not_active", "restart_gateway", msg, dry_run)
        out["actions"].append({"reason": "service_not_active", "action": "restart_gateway",
                               "result": msg, "done": False})
        out["restarted"] = False
        return

    busy = active_sessions()
    if busy:
        msg = "DEFER:agent_session_running,%d" % len(busy)
        note_action(log_path, "service_not_active", "restart_gateway", msg, dry_run)
        out["actions"].append({"reason": "service_not_active", "action": "restart_gateway",
                               "result": msg, "done": False, "busy_sessions": busy[:5]})
        out["restarted"] = False
        out["deferred"] = True
        return

    if dry_run:
        msg = "WOULD_RESTART:%s" % unit
        note_action(log_path, "service_not_active", "restart_gateway", msg, True)
        out["actions"].append({"reason": "service_not_active", "action": "restart_gateway",
                               "result": msg, "done": False})
        out["restarted"] = False
        return

    rc, msg = run(["systemctl", "--user", "restart", unit], timeout=60)
    if rc == 0:
        hist.append(now)
        try:
            write_json(history_path(state_dir), hist)
        except OSError:
            pass
        result = "restarted:%s" % unit
        out["restarted"] = True
    else:
        result = "restart_failed:rc=%d,%s" % (rc, msg.replace("\n", " ")[:200])
        out["restarted"] = False
    note_action(log_path, "service_not_active", "restart_gateway", result)
    out["actions"].append({"reason": "service_not_active", "action": "restart_gateway",
                           "result": result, "done": rc == 0})


def cleanup_harness_logs(state_dir: str, log_path: str, dry_run: bool, out: dict) -> None:
    """disk_low → 修剪 harness 自身健康日志（只保留最近 HEALTH_NDJSON_KEEP_LINES 行）。"""
    ndjson = os.path.join(state_dir, "log", "health.ndjson")
    freed = 0
    removed = 0
    try:
        if os.path.isfile(ndjson):
            with open(ndjson, encoding="utf-8", errors="ignore") as fh:
                lines = fh.readlines()
            if len(lines) > HEALTH_NDJSON_KEEP_LINES:
                keep = lines[-HEALTH_NDJSON_KEEP_LINES:]
                freed = (len(lines) - len(keep)) * len(lines[0].encode("utf-8")) if lines else 0
                if not dry_run:
                    tmp = ndjson + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        fh.writelines(keep)
                    os.replace(tmp, ndjson)
                removed = len(lines) - len(keep)
    except OSError:
        pass
    result = "health_ndjson_trim:removed=%d,freed_bytes~%d" % (removed, freed)
    note_action(log_path, "disk_low", "trim_harness_logs", result, dry_run)
    out["actions"].append({"reason": "disk_low", "action": "trim_harness_logs",
                           "result": result, "done": bool(removed) and not dry_run})


def cleanup_old_openclaw_logs(log_path: str, dry_run: bool, out: dict) -> None:
    """disk_low → 清理 ~/.openclaw/logs 下老于 N 天的 .log 类普通文件（不碰 jsonl 台账）。"""
    cutoff = time.time() - CLEANUP_MIN_AGE_DAYS * 86400
    removed = []
    freed = 0
    if os.path.isdir(OPENCLAW_LOGS):
        for path in glob.glob(os.path.join(OPENCLAW_LOGS, "**", "*"), recursive=True):
            if not os.path.isfile(path) or os.path.islink(path):
                continue
            name = os.path.basename(path)
            if name.startswith("."):
                continue
            if not name.endswith(CLEANUP_SUFFIXES):
                continue
            if any(d in name.lower() for d in CLEANUP_DENY_SUBSTR):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                continue
            removed.append(path)
            freed += st.st_size
            if not dry_run:
                try:
                    os.remove(path)
                except OSError:
                    pass
    result = "old_logs_removed=%d,freed_bytes=%d" % (len(removed), freed)
    note_action(log_path, "disk_low", "cleanup_old_openclaw_logs", result, dry_run)
    out["actions"].append({"reason": "disk_low", "action": "cleanup_old_openclaw_logs",
                           "result": result, "done": bool(removed) and not dry_run,
                           "files": removed[:20]})


def vacuum_journal(log_path: str, dry_run: bool, out: dict) -> None:
    """disk_low → 用户级 journal 保留 7 天。"""
    if dry_run:
        result = "WOULD_VACUUM:journalctl --user --vacuum-time=7d"
        done = False
    else:
        rc, msg = run(["journalctl", "--user", "--vacuum-time=7d"], timeout=120)
        result = "journal_vacuum:rc=%d,%s" % (rc, msg.replace("\n", " ")[:200])
        done = rc == 0
    note_action(log_path, "disk_low", "vacuum_user_journal", result, dry_run)
    out["actions"].append({"reason": "disk_low", "action": "vacuum_user_journal",
                           "result": result, "done": done})


def record_only(reason: str, why: str, log_path: str, out: dict) -> None:
    """只记录上报，绝不动作（内存不足 / 日志噪声类）。"""
    result = "REPORT_ONLY:%s" % why
    note_action(log_path, reason, "report_only", result)
    out["actions"].append({"reason": reason, "action": "report_only",
                           "result": result, "done": False})


# ------------------------------------------------------------------ 主流程
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--dry-run", action="store_true", help="只打印意图（默认行为）")
    ap.add_argument("--execute", action="store_true", help="真正执行修理动作")
    ap.add_argument("--health-json", default=None, help="health.json 路径")
    ap.add_argument("--out", default=None, help="把摘要 JSON 写到该文件")
    args = ap.parse_args(argv)

    conf = load_conf()
    state_dir = os.environ.get("REPAIR_STATE_DIR") or conf.get("STATE_DIR", os.path.join(HOME, ".local", "state", "sta100-harness"))
    log_dir = os.environ.get("REPAIR_LOG_DIR") or conf.get("LOG_DIR", os.path.join(state_dir, "log"))
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(log_dir, exist_ok=True)
    repair_log = os.path.join(log_dir, "repair.ndjson")
    health_path = args.health_json or os.path.join(state_dir, "health.json")

    dry_run = not args.execute
    if args.execute and not conf_bool(conf, "AUTO_REPAIR_ENABLED", False):
        print("[repair] AUTO_REPAIR_ENABLED 不为 true → 拒绝执行（保持 dry-run 语义）")
        dry_run = True

    health = read_json(health_path) or {}
    status = str(health.get("status", "unknown"))
    reasons = health.get("reasons") or []
    if isinstance(reasons, str):
        reasons = [reasons]

    out = {
        "ts": now_iso(),
        "mode": "dry-run" if dry_run else "execute",
        "state_dir": state_dir,
        "status": status,
        "reasons": reasons,
        "restarted": False,
        "deferred": False,
        "actions": [],
        "auto_repair_enabled": conf_bool(conf, "AUTO_REPAIR_ENABLED", False),
    }

    print("[repair] mode=%s status=%s reasons=%s" % (out["mode"], status, ",".join(reasons) or "none"))

    for raw in reasons:
        reason = str(raw)
        head = reason.split(":", 1)[0]
        if head == "service_not_active":
            repair_gateway_service(conf, state_dir, repair_log, dry_run, out)
        elif head == "disk_low":
            cleanup_harness_logs(state_dir, repair_log, dry_run, out)
            cleanup_old_openclaw_logs(repair_log, dry_run, out)
            vacuum_journal(repair_log, dry_run, out)
        elif head == "mem_low":
            record_only(reason, "内存不足只上报，不 kill 任何进程", repair_log, out)
        elif head in ("errors_5min", "empty_reply_5min", "timeouts_5min"):
            record_only(reason, "上游慢/日志噪声，重启会打断正在跑的会话，只记录", repair_log, out)
        elif head in ("none", ""):
            continue
        else:
            record_only(reason, "不在白名单，只记录", repair_log, out)

    if not out["actions"]:
        print("[repair] 无需修理（状态正常或无白名单命中）")
        out["result"] = "no_action"

    for act in out["actions"]:
        print("  - %s / %s → %s" % (act["reason"], act["action"], act["result"]))

    # 摘要落盘（只写 harness 自己的状态文件 + 约定的 harness_last_repair.json）
    summary = dict(out)
    summary["result"] = out.get("result", "actions_taken" if out["actions"] else "no_action")
    if not dry_run:
        try:
            write_json(os.path.join(state_dir, "last_repair.json"), summary)
        except OSError:
            pass
        try:
            write_json(LAST_REPAIR_JSON, summary)
        except OSError:
            pass
        print("[repair] summary → %s" % LAST_REPAIR_JSON)
    else:
        print("[repair] dry-run：不写 %s（只写真实发生的修理）" % LAST_REPAIR_JSON)
    if args.out:
        try:
            write_json(args.out, summary)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
