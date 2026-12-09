#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 配额自动接力（V2.2 · 零模型调用 · 纯 Python 标准库）

目的（管理层授权「四项优化」之四）：
  当模型配额 / 用量接近上限时，**自动接力**，而不是等人发现。

铁律（必须全部满足）：
  * **零模型调用**：本模块不 import 任何 LLM SDK、不发起任何 HTTP 请求；
    判定全部基于本机文件 + journal（纯读取）。
  * **不改排班**（铁律 168）：模型排班唯一事实源 = workspace/scripts/model_schedule.py。
    本模块**只读取**它声明的 primary / fallbacks，**不修改**它、不改模型名、
    不改预算阈值、不改 cron、不改主站。
  * **不擅自换模型**：当排班声明了备选模型（fallbacks 非空）时，接力方式 =
    给**外迁子会话**加一个 `--model <排班备选>` 的**单次运行覆盖**（不改全局配置）；
    当排班声明 fallbacks=[]（本机现状：全链 MiniMax，禁 DeepSeek）时，
    接力方式 = **自动降级为外迁**（长活一律外迁到 isolated 子会话），不换模型。
  * **可回滚**：每次接力都写流水（quota_relay.ndjson），并把上一状态存进 state.json，
    `rollback` 子命令可一键回退。

子命令：
  status    只读状态（开关 / 最近判定 / 排班信息）
  evaluate  判定（零副作用；--json 输出）
  apply     执行接力（写 state.json + 流水）
  rollback  回滚到上一次接力前的状态
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

HARNESS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_PATH = os.path.join(HARNESS_ROOT, "conf", "harness.conf")
HOME = os.path.expanduser("~")
WORKSPACE = os.path.join(HOME, ".openclaw", "workspace")

MODEL_SCHEDULE = os.path.join(WORKSPACE, "scripts", "model_schedule.py")
TOKEN_BURN_LOG = os.path.join(WORKSPACE, "logs", "token_burn_guard.log")
GATEWAY_UNIT = "openclaw-gateway"

# 上游配额耗尽信号（2056 Token Plan / rate_limit / 429 / 欠费 …）
QUOTA_PATTERNS = (
    re.compile(r"(?<!\d)2056(?!\d)"),
    re.compile(r"用量上限"),
    re.compile(r"token\s*plan", re.I),
    re.compile(r"rate[_\s-]?limit", re.I),
    re.compile(r"(?<!\d)429(?!\d)"),
    re.compile(r"quota", re.I),
    re.compile(r"insufficient[_ ]balance", re.I),
    re.compile(r"余额不足"),
    re.compile(r"欠费"),
)


def load_conf(path: str = CONF_PATH) -> dict:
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
        conf[key] = val.replace("$HOME", HOME)
    return conf


CONF = load_conf()


def _int(conf: dict, key: str, default: int) -> int:
    try:
        return int(str(conf.get(key, default)).strip())
    except (TypeError, ValueError):
        return default


def _bool(conf: dict, key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        raw = conf.get(key, default)
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fastpath_state_path(conf: dict = CONF) -> str:
    state_dir = os.environ.get("FASTPATH_STATE_DIR") or conf.get("FASTPATH_STATE_DIR") \
        or os.path.join(HOME, ".local", "state", "sta100-harness", "fastpath")
    return os.path.join(state_dir, "state.json")


def quota_ledger_path(conf: dict = CONF) -> str:
    state_dir = os.environ.get("FASTPATH_STATE_DIR") or conf.get("FASTPATH_STATE_DIR") \
        or os.path.join(HOME, ".local", "state", "sta100-harness", "fastpath")
    return os.path.join(state_dir, "quota_relay.ndjson")


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def append_ndjson(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------ 信号采集


def journal_quota_failures(minutes: int = 15) -> dict:
    """网关 journal 里的上游配额耗尽信号（只读；带超时；失败不抛栈）。"""
    out = {"lines": 0, "samples": [], "source": "journal", "ok": False}
    cmd = ["journalctl", "--user", "-u", GATEWAY_UNIT,
           "--since", "-%dmin" % int(minutes), "--no-pager"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    except subprocess.TimeoutExpired:
        out["error"] = "timeout"
        return out
    except OSError as exc:
        out["error"] = str(exc)
        return out
    out["ok"] = proc.returncode == 0
    hits = []
    for line in (proc.stdout or "").splitlines():
        if any(pat.search(line) for pat in QUOTA_PATTERNS):
            hits.append(line.strip()[:200])
    out["lines"] = len(hits)
    out["samples"] = hits[-5:]
    return out


def token_burn_signal() -> dict:
    """烧速率守卫的最近一条有效信号（倒序找最后一条含 rate_sys10= 的行）。

    注意：该日志会穿插 FREEZE-WRITTEN / HARDSTOP-WRITTEN 等动作行，
    这些行没有速率字段 → 必须倒序找最近一条**带**速率的行，而不是只看最后一行。
    """
    out = {"ok": False, "level": "", "rate_sys10": 0.0, "quota_fail": 0, "source": "token_burn_log"}
    try:
        with open(TOKEN_BURN_LOG, encoding="utf-8", errors="replace") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    except OSError as exc:
        out["error"] = str(exc)
        return out
    last = ""
    for line in reversed(lines):
        if "rate_sys10=" in line:
            last = line
            break
    if not last:
        return out
    out["ok"] = True
    out["raw"] = last[:300]
    parts = last.split()
    if parts:
        out["level"] = parts[2] if len(parts) > 2 else ""
    m = re.search(r"rate_sys10=([\d.]+)", last)
    if m:
        out["rate_sys10"] = float(m.group(1))
    m = re.search(r"quota_fail=(\d+)", last)
    if m:
        out["quota_fail"] = int(m.group(1))
    m = re.search(r"(HARDSTOP-WRITTEN|FREEZE-WRITTEN)", last)
    if m:
        out["flag"] = m.group(1)
    return out


def schedule_info(timeout: int = 60) -> dict:
    """读排班唯一事实源（model_schedule.py --status，只读、零模型）。"""
    out = {"ok": False, "primary": "", "fallbacks": [], "source": "model_schedule.py"}
    if not os.path.exists(MODEL_SCHEDULE):
        out["error"] = "model_schedule.py 不存在"
        return out
    try:
        proc = subprocess.run([sys.executable, MODEL_SCHEDULE, "--status"],
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        out["error"] = "timeout"
        return out
    except OSError as exc:
        out["error"] = str(exc)
        return out
    text = (proc.stdout or "") + (proc.stderr or "")
    m = re.search(r"当前 primary\s*:\s*(\S+)", text)
    if m:
        out["primary"] = m.group(1)
    m = re.search(r"当前 fallbacks\s*:\s*\[(.*?)\]", text)
    if m:
        out["fallbacks"] = [x.strip() for x in m.group(1).split(",") if x.strip()]
    out["ok"] = proc.returncode == 0
    out["raw"] = text.strip()[:600]
    return out


# ------------------------------------------------------------------ 判定


def evaluate(conf: dict = None) -> dict:
    """配额压力判定（纯本地读，零模型调用）。"""
    conf = conf or CONF
    journal = journal_quota_failures(_int(conf, "QUOTA_RELAY_WINDOW_MIN", 15))
    burn = token_burn_signal()
    sched = schedule_info()

    fail_count = int(journal.get("lines", 0)) + int(burn.get("quota_fail", 0) or 0)
    rate = float(burn.get("rate_sys10", 0.0) or 0.0)
    fail_th = _int(conf, "QUOTA_RELAY_FAIL_15MIN", 3)
    rate_med = _int(conf, "QUOTA_RELAY_RATE_TOK10_MED", 50000)
    rate_high = _int(conf, "QUOTA_RELAY_RATE_TOK10_HIGH", 133000)

    pressure = "NONE"
    reasons = []
    if fail_count >= fail_th:
        pressure = "HIGH"
        reasons.append("配额失败信号 %d 次 ≥ %d" % (fail_count, fail_th))
    elif fail_count > 0:
        pressure = "MEDIUM"
        reasons.append("配额失败信号 %d 次" % fail_count)
    if rate >= rate_high:
        pressure = "HIGH"
        reasons.append("烧速率 %d/min ≥ %d/min" % (rate, rate_high))
    elif rate >= rate_med and pressure == "NONE":
        pressure = "MEDIUM"
        reasons.append("烧速率 %d/min ≥ %d/min" % (rate, rate_med))

    fallbacks = sched.get("fallbacks") or []
    if pressure == "NONE":
        strategy = "none"
    elif fallbacks:
        # 排班声明了备选 → 按排班用备选（单次运行覆盖，不改全局配置）
        strategy = "fallback_model"
    else:
        # 无备选 → 降级为外迁（长活自动外迁到 isolated 子会话）
        strategy = "migrate_only"

    return {
        "ts": now_iso(),
        "pressure": pressure,
        "reasons": reasons,
        "strategy": strategy,
        "relay_model": (fallbacks[0] if (strategy == "fallback_model" and fallbacks) else ""),
        "signals": {
            "quota_fail_15min": fail_count,
            "rate_sys10": rate,
            "journal": journal,
            "token_burn": burn,
            "schedule": {"primary": sched.get("primary"), "fallbacks": fallbacks,
                         "ok": sched.get("ok")},
        },
        "thresholds": {
            "QUOTA_RELAY_FAIL_15MIN": fail_th,
            "QUOTA_RELAY_RATE_TOK10_MED": rate_med,
            "QUOTA_RELAY_RATE_TOK10_HIGH": rate_high,
        },
        "note": "判定零模型调用；不改排班、不改模型名、不改预算阈值",
    }


# ------------------------------------------------------------------ 状态 / 流水


def current_state(conf: dict = CONF) -> dict:
    st = read_json(fastpath_state_path(conf), {}) or {}
    return st.get("quota") or {}


def apply_relay(conf: dict = None) -> dict:
    """执行接力：写 state.json（保留 prev 供回滚）+ 写流水。"""
    conf = conf or CONF
    if not _bool(conf, "QUOTA_RELAY_ENABLED", True):
        return {"applied": False, "reason": "QUOTA_RELAY_ENABLED=false"}
    verdict = evaluate(conf)
    path = fastpath_state_path(conf)
    st = read_json(path, {}) or {}
    prev = st.get("quota") or {}
    new_state = {
        "mode": verdict["strategy"],
        "strategy": verdict["strategy"],
        "pressure": verdict["pressure"],
        "relay_model": verdict["relay_model"],
        "reasons": verdict["reasons"],
        "updated": verdict["ts"],
        "prev": prev or None,
    }
    st["quota"] = new_state
    write_json(path, st)
    append_ndjson(quota_ledger_path(conf), {
        "ts": verdict["ts"], "event": "relay_applied",
        "pressure": verdict["pressure"], "strategy": verdict["strategy"],
        "relay_model": verdict["relay_model"], "reasons": verdict["reasons"],
        "quota_fail_15min": verdict["signals"]["quota_fail_15min"],
        "rate_sys10": verdict["signals"]["rate_sys10"],
        "rollback": "python3 lib/quota_relay.py rollback",
    })
    return {"applied": True, "state": new_state, "verdict": verdict}


def rollback(conf: dict = CONF) -> dict:
    """回滚：把 quota 状态恢复成上一次接力之前（prev）。"""
    conf = conf or CONF
    path = fastpath_state_path(conf)
    st = read_json(path, {}) or {}
    prev = (st.get("quota") or {}).get("prev")
    if prev:
        st["quota"] = prev
    else:
        st.pop("quota", None)
    write_json(path, st)
    append_ndjson(quota_ledger_path(conf), {
        "ts": now_iso(), "event": "relay_rolled_back",
        "restored": prev or None,
    })
    return {"rolled_back": True, "state": st.get("quota")}


# ------------------------------------------------------------------ CLI


def cmd_status(args) -> int:
    conf = CONF
    st = current_state(conf)
    sched = schedule_info()
    out = {
        "ts": now_iso(),
        "enabled": _bool(conf, "QUOTA_RELAY_ENABLED", True),
        "current": st,
        "schedule": {"primary": sched.get("primary"), "fallbacks": sched.get("fallbacks"),
                     "ok": sched.get("ok"), "source": "model_schedule.py"},
        "ledger": quota_ledger_path(conf),
        "state": fastpath_state_path(conf),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_evaluate(args) -> int:
    out = evaluate(CONF)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("[quota-relay] 压力=%s 策略=%s 备选=%s" % (
            out["pressure"], out["strategy"], out["relay_model"] or "无"))
        for r in out["reasons"]:
            print("  - %s" % r)
    return 0


def cmd_apply(args) -> int:
    out = apply_relay(CONF)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("[quota-relay] applied=%s 压力=%s 策略=%s" % (
            out.get("applied"), out.get("state", {}).get("pressure"),
            out.get("state", {}).get("strategy")))
    return 0


def cmd_rollback(args) -> int:
    out = rollback(CONF)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="quota-relay",
                                 description="STA-100 Harness 配额自动接力（零模型调用）")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("status", help="只读状态")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("evaluate", help="判定（零副作用）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_evaluate)
    p = sub.add_parser("apply", help="执行接力")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_apply)
    p = sub.add_parser("rollback", help="回滚上一次接力")
    p.set_defaults(func=cmd_rollback)
    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return 0
    try:
        return args.func(args)
    except Exception as exc:  # 永不抛栈到上层
        try:
            append_ndjson(quota_ledger_path(), {
                "ts": now_iso(), "event": "exception",
                "error": "%s: %s" % (type(exc).__name__, exc),
            })
        except Exception:
            pass
        print("[quota-relay] 执行失败（已记流水）：%s: %s" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
