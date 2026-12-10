#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""selfcheck.py — HARNESS 元看门狗（元层自检 · 零模型调用 · 2026-12-09 公司管理层拍板）

问题：现有 HARNESS 只体检「gateway 服务活不活」，但没人体检「HARNESS 自己活不活」。
若某个 timer 被禁用/损坏/没装，或体检流水断流，**没有任何一层会发现** → 静默失效。

本脚本自检 8 项（判定全部来自本机可读事实，0 模型调用）：
  T1 systemd user timer 活性    —— 每个关键 timer 的 LastTrigger 距今是否超 2 个周期
  T2 体检流水断流              —— health.ndjson 最后一条 ts 距今是否超 30 分钟
  T3 gateway 真实探活          —— HTTP 打 127.0.0.1:18789（不只看 systemd active）
  T4 磁盘余量                  —— /home 可用空间
  T5 journal 体积              —— 用户 journal 占用（防撑爆）
  T6 日志体积 + 主动截断        —— harness 相关日志超限则保留最近 N 行
  T7 suspend 痕迹              —— 近 6 小时是否有合盖休眠（笔记本最大定时炸弹）
  T8 cron/systemd 双跑         —— escalate 同时被 cron 和 systemd 调度会重复上报

输出：
  ~/.openclaw/state/harness_selfcheck.json              当前状态（最新一份）
  ~/.local/state/sta100-harness/log/selfcheck.ndjson    流水（异常写 status=critical/warn）
  → escalate 脚本把 critical 当异常上报、warn 只入本地日志（与 guard.ndjson 同模式）

用法：
  python3 lib/selfcheck.py            # 自检 + 写盘
  python3 lib/selfcheck.py --dry-run  # 只打印不写盘
  python3 lib/selfcheck.py --json     # 只输出 JSON
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from hconf import load_conf  # noqa: E402  （统一配置读取，零模型调用）

CONF = load_conf()

HOME = os.path.expanduser("~")
WS = os.path.join(HOME, ".openclaw", "workspace")
STATE_DIR = os.path.join(HOME, ".openclaw", "state")
HARNESS_DIR = os.path.join(HOME, ".local", "state", "sta100-harness")
HEALTH_NDJSON = os.path.join(HARNESS_DIR, "log", "health.ndjson")
SELFCHECK_NDJSON = os.path.join(HARNESS_DIR, "log", "selfcheck.ndjson")
STATE_FILE = (os.environ.get("HARNESS_SELFCHECK_STATE") or CONF.get("SELFCHECK_STATE")
              or os.path.join(STATE_DIR, "harness_selfcheck.json"))
# 用户级 systemd unit 目录（可注入，便于离线测试）
SYSTEMD_USER_DIR = os.path.join(HOME, ".config", "systemd", "user")
# 需要监控体积并主动截断的日志（可注入，便于离线测试）
_LOG_TARGETS_DEFAULT = [
    os.path.join(WS, "logs", "harness_escalate_cron.log"),
    os.path.join(WS, "logs", "agent-inbox-watch.log"),
    os.path.join(HARNESS_DIR, "log", "healthcheck.out"),
]
_LOG_TARGETS_CONF = [p for p in (CONF.get("SELFCHECK_LOG_TARGETS") or "").split(":") if p]
LOG_TARGETS = _LOG_TARGETS_CONF or _LOG_TARGETS_DEFAULT

GATEWAY_URL = (os.environ.get("HARNESS_GATEWAY_URL") or CONF.get("SELFCHECK_GATEWAY_URL")
               or "http://127.0.0.1:18789/")
GATEWAY_TIMEOUT = 8

# 关键 timer → 期望周期（秒）。缺失或超 2 个周期未触发 = 异常。
_WATCHED_DEFAULT = {
    "sta100-healthcheck.timer": 900,
    "sta100-fastpath.timer": 900,
    "sta100-selfcheck.timer": 600,
    "sta100-escalate.timer": 300,
    "session-governor.timer": 900,
    "agent-inbox-watch.timer": 300,
    "openclaw-token-cap.timer": 300,
    "no-fork-guard.timer": 1200,
    "token-explosion-guard.timer": 1200,
    "jerry-auto-resume.timer": 900,
    "cycling-loop-watchdog.timer": 900,
}


def _parse_timers(spec):
    """conf: unit=周期秒,unit=周期秒 → dict（无配置则用内置默认）"""
    out = {}
    for part in (spec or "").replace(";", ",").split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        unit, _, per = part.partition(":")
        try:
            out[unit.strip()] = int(per.strip())
        except ValueError:
            continue
    return out


WATCHED_TIMERS = (_parse_timers(os.environ.get("HARNESS_WATCHED_TIMERS")
                              or CONF.get("SELFCHECK_WATCHED_TIMERS"))
                 or _WATCHED_DEFAULT)

HEALTH_STREAM_MAX_AGE = int(os.environ.get("HARNESS_HEALTH_STREAM_MAX_AGE")
                          or CONF.get("SELFCHECK_HEALTH_STREAM_MAX_AGE") or 1800)   # 体检流水 30 分钟没更新 = 断流
DISK_MIN_MB = int(os.environ.get("HARNESS_DISK_MIN_MB") or CONF.get("SELFCHECK_DISK_MIN_MB") or 20 * 1024)
DISK_WARN_MB = int(os.environ.get("HARNESS_DISK_WARN_MB") or CONF.get("SELFCHECK_DISK_WARN_MB") or 50 * 1024)
JOURNAL_WARN_MB = int(os.environ.get("HARNESS_JOURNAL_WARN_MB") or CONF.get("SELFCHECK_JOURNAL_WARN_MB") or 500)
LOG_TRIM_MAX_BYTES = int(os.environ.get("HARNESS_LOG_TRIM_MAX_BYTES") or CONF.get("SELFCHECK_LOG_TRIM_MAX_BYTES") or 20 * 1024 * 1024)
LOG_TRIM_KEEP_LINES = int(os.environ.get("HARNESS_LOG_TRIM_KEEP_LINES") or CONF.get("SELFCHECK_LOG_TRIM_KEEP_LINES") or 2000)
SUSPEND_LOOKBACK_H = int(os.environ.get("HARNESS_SUSPEND_LOOKBACK_H") or CONF.get("SELFCHECK_SUSPEND_LOOKBACK_H") or 6)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(cmd, timeout=15):
    """跑命令拿输出；失败返回 None（读不到 = 不动作）"""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout or ""
    except Exception:
        return None


def parse_usec(s):
    """systemd 的 'Wed 2026-12-09 22:54:28 CST' → epoch 秒"""
    if not s:
        return None
    out = run(["date", "-d", s, "+%s"], timeout=8)
    if out:
        try:
            return int(out.strip().splitlines()[0])
        except Exception:
            return None
    return None


def check_timers():
    """T1：每个关键 timer 最近一次触发距今"""
    findings = []
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    for unit, period in WATCHED_TIMERS.items():
        # disabled 的 timer 不监控（故意关的，不算故障）
        enabled = run(["systemctl", "--user", "is-enabled", unit], timeout=8)
        if enabled is not None and enabled.strip() not in ("enabled", "enabled-runtime", "static"):
            findings.append({"item": unit, "status": "skip",
                             "detail": "timer 未启用（%s），不监控" % (enabled.strip() or "unknown")})
            continue
        out = run(["systemctl", "--user", "show", unit,
                   "-p", "LastTriggerUSec", "-p", "ActiveState"], timeout=10)
        if out is None:
            findings.append({"item": unit, "status": "warn", "detail": "读不到 timer 状态"})
            continue
        props = {}
        for line in out.strip().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        last_raw = props.get("LastTriggerUSec", "")
        active = props.get("ActiveState", "unknown")

        # 判据：timer 的 LastTrigger 可能因 restart 被清空，回退看**服务实际执行时间**
        svc = unit.replace(".timer", ".service")
        svc_out = run(["systemctl", "--user", "show", svc,
                       "-p", "ExecMainStartTimestamp"], timeout=10) or ""
        svc_ts = None
        for line in svc_out.strip().splitlines():
            if line.startswith("ExecMainStartTimestamp="):
                svc_ts = line.split("=", 1)[1].strip()
                break
        if svc_ts and svc_ts not in ("n/a", ""):
            ts = parse_usec(svc_ts)
            if ts is not None:
                last_raw = svc_ts
                trigger_source = "服务执行时间"
            else:
                trigger_source = "timer LastTrigger"
        else:
            trigger_source = "timer LastTrigger"

        if not last_raw or last_raw == "n/a":
            # 从未触发过：刚开机还没到首轮 → 不误报
            up = run(["cat", "/proc/uptime"], timeout=5)
            up_s = float(up.split()[0]) if up and up.strip() else 0
            if up_s and up_s < period * 2:
                findings.append({"item": unit, "status": "skip",
                                 "detail": "尚未到首轮触发（开机 %d 秒）" % int(up_s)})
            else:
                findings.append({"item": unit, "status": "warn",
                                 "detail": "timer 从未触发且已开机 %d 秒" % int(up_s)})
            continue
        ts = parse_usec(last_raw)
        if ts is None:
            findings.append({"item": unit, "status": "warn",
                             "detail": "无法解析 LastTrigger(%s)" % last_raw})
            continue
        age = int(now - ts)
        limit = period * 2 + 120
        st = "critical" if age > limit else "ok"
        findings.append({"item": unit, "status": st, "age_sec": age,
                         "period_sec": period, "limit_sec": limit,
                         "detail": "上次执行 %d 秒前（上限 %d 秒，依据：%s）" % (age, limit, trigger_source),
                         "active": active})
    return findings


def check_health_stream():
    """T2：体检流水断流检测"""
    try:
        last = None
        with open(HEALTH_NDJSON, encoding="utf-8", errors="ignore") as fh:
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
                    last = ts
        if last is None:
            return {"item": "health.ndjson", "status": "critical", "detail": "体检流水无有效条目"}
        try:
            t = datetime.datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)
            age = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds())
        except Exception:
            return {"item": "health.ndjson", "status": "warn", "detail": "无法解析最后 ts(%s)" % last}
        st = "critical" if age > HEALTH_STREAM_MAX_AGE else "ok"
        return {"item": "health.ndjson", "status": st, "age_sec": age,
                "limit_sec": HEALTH_STREAM_MAX_AGE,
                "detail": "最后体检 %d 秒前（上限 %d 秒）" % (age, HEALTH_STREAM_MAX_AGE)}
    except FileNotFoundError:
        return {"item": "health.ndjson", "status": "critical", "detail": "体检流水文件不存在"}


def check_gateway():
    """T3：真实 HTTP 探活（systemd active ≠ 服务能用）"""
    try:
        req = urllib.request.Request(GATEWAY_URL, method="GET")
        with urllib.request.urlopen(req, timeout=GATEWAY_TIMEOUT) as resp:
            code = resp.getcode()
        st = "ok" if code < 500 else "critical"
        return {"item": "gateway_http", "status": st, "http": code,
                "detail": "HTTP %s @ %s" % (code, GATEWAY_URL)}
    except urllib.error.HTTPError as e:
        st = "critical" if e.code >= 500 else "warn"
        return {"item": "gateway_http", "status": st, "http": e.code,
                "detail": "HTTP %s @ %s" % (e.code, GATEWAY_URL)}
    except Exception as e:
        return {"item": "gateway_http", "status": "critical",
                "detail": "探活失败: %s" % type(e).__name__}


def check_disk():
    """T4：磁盘余量"""
    try:
        st = os.statvfs(os.path.join(HOME))
        avail_mb = int((st.f_bavail * st.f_frsize) / (1024 * 1024))
    except Exception:
        return {"item": "disk", "status": "warn", "detail": "读不到磁盘信息"}
    status = "critical" if avail_mb < DISK_MIN_MB else ("warn" if avail_mb < DISK_WARN_MB else "ok")
    return {"item": "disk", "status": status, "avail_mb": avail_mb,
            "detail": "/home 可用 %d MB（critical<%d, warn<%d）" % (avail_mb, DISK_MIN_MB, DISK_WARN_MB)}


def check_journal():
    """T5：用户 journal 体积"""
    out = run(["journalctl", "--user", "--disk-usage"], timeout=15)
    if not out:
        return {"item": "journal", "status": "warn", "detail": "读不到 journal 用量"}
    m = re.search(r"([\d.]+)([KMGT])?B?\b", out)
    if not m:
        return {"item": "journal", "status": "warn", "detail": "无法解析 journal 用量"}
    val = float(m.group(1))
    unit = m.group(2) or ""
    mb = val * {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}.get(unit, 1 / 1024)
    status = "warn" if mb > JOURNAL_WARN_MB else "ok"
    return {"item": "journal", "status": status, "size_mb": int(mb),
            "detail": "用户 journal %.0f MB（warn>%d MB）" % (mb, JOURNAL_WARN_MB)}


def check_logs():
    """T6：日志体积 + 主动截断（超限保留最近 N 行）"""
    targets = LOG_TARGETS
    findings = []
    for path in targets:
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if size <= LOG_TRIM_MAX_BYTES:
            findings.append({"item": os.path.basename(path), "status": "ok",
                             "size_mb": int(size / 1024 / 1024), "detail": "体积正常"})
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as fh:
                lines = fh.readlines()
            keep = lines[-LOG_TRIM_KEEP_LINES:]
            tmp = path + ".trim"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(keep)
            os.replace(tmp, path)
            new_size = os.path.getsize(path)
            findings.append({"item": os.path.basename(path), "status": "warn",
                             "size_mb": int(size / 1024 / 1024),
                             "detail": "超限已截断 %dMB → %dKB（保留最近 %d 行）"
                                       % (size / 1024 / 1024, new_size / 1024, LOG_TRIM_KEEP_LINES)})
        except Exception as e:
            findings.append({"item": os.path.basename(path), "status": "warn",
                             "detail": "截断失败: %r" % e})
    return findings


def check_suspend():
    """T7：合盖休眠痕迹（笔记本 = 所有 timer 全停的最大风险）"""
    out = run(["journalctl", "--user", "--since", "%d hours ago" % SUSPEND_LOOKBACK_H,
               "--no-pager"], timeout=25)
    if out is None:
        return {"item": "suspend", "status": "warn", "detail": "读不到 journal"}
    n = len(re.findall(r"Starting Suspend|Entering sleep state|System Suspend", out))
    status = "warn" if n else "ok"
    return {"item": "suspend", "status": status, "count": n,
            "detail": "近 %d 小时 suspend 痕迹 %d 次%s"
                      % (SUSPEND_LOOKBACK_H, n, "（合盖会让所有 user timer 停摆）" if n else "")}


def check_double_schedule():
    """T8：escalate 被 cron 和 systemd 同时调度 = 重复上报"""
    cron = run(["crontab", "-l"], timeout=10) or ""
    # 只看**生效**的 crontab 行：注释行里提到 harness_escalate.py 不算调度（2026-12-10 修误报）
    active_cron = [ln for ln in cron.splitlines()
                    if ln.strip() and not ln.strip().startswith("#")]
    in_cron = any("harness_escalate.py" in ln for ln in active_cron)
    in_systemd = any(("harness_escalate" in f or "harness-escalate" in f or "sta100-escalate" in f)
                      for f in os.listdir(SYSTEMD_USER_DIR)) \
        if os.path.isdir(SYSTEMD_USER_DIR) else False
    if in_cron and in_systemd:
        return {"item": "double_schedule", "status": "warn",
                "detail": "escalate 同时被 cron 和 systemd 调度 → 可能重复上报"}
    if in_cron:
        return {"item": "double_schedule", "status": "warn",
                "detail": "escalate 仍由 cron 调度 → 建议迁到 systemd timer（有 Persistent 补跑）"}
    if in_systemd:
        return {"item": "double_schedule", "status": "ok",
                "detail": "escalate 由 systemd timer 调度（cron 已清除，单一调度源）"}
    return {"item": "double_schedule", "status": "critical",
            "detail": "escalate 无任何调度源 → 停手上报链路已断"}


def collect():
    findings = []
    findings.extend(check_timers())
    findings.append(check_health_stream())
    findings.append(check_gateway())
    findings.append(check_disk())
    findings.append(check_journal())
    findings.extend(check_logs())
    findings.append(check_suspend())
    findings.append(check_double_schedule())
    return findings


def summarize(findings):
    crit = sum(1 for f in findings if f.get("status") == "critical")
    warn = sum(1 for f in findings if f.get("status") == "warn")
    skip = sum(1 for f in findings if f.get("status") == "skip")
    return "%d 项异常（critical %d / warn %d）/ 共 %d 项（skip %d）" % (
        crit + warn, crit, warn, len(findings), skip)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印不写盘")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    findings = collect()
    crit = [f for f in findings if f.get("status") == "critical"]
    warn = [f for f in findings if f.get("status") == "warn"]
    ok = [f for f in findings if f.get("status") == "ok"]
    skip = [f for f in findings if f.get("status") == "skip"]
    overall = "critical" if crit else ("warn" if warn else "ok")

    result = {"ts": now_iso(), "status": overall, "summary": summarize(findings),
              "findings": findings}

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print("[selfcheck] %s | %s" % (overall.upper(), result["summary"]))
    for f in findings:
        if f.get("status") not in ("ok", "skip"):
            print("  [%s] %s — %s" % (f.get("status", "?").upper(), f.get("item"), f.get("detail")))
    for f in ok:
        print("  [ok] %s — %s" % (f.get("item"), f.get("detail")))

    if args.dry_run:
        print("[selfcheck] dry-run：未写盘")
        return 0

    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(SELFCHECK_NDJSON), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    # 只有异常才进流水（ok 不写，避免日志膨胀）
    if crit or warn:
        with open(SELFCHECK_NDJSON, "a", encoding="utf-8") as fh:
            for f in crit + warn:
                fh.write(json.dumps({"ts": now_iso(), "kind": "selfcheck",
                                     "status": f.get("status"),
                                     "item": f.get("item"),
                                     "detail": f.get("detail")},
                                    ensure_ascii=False) + "\n")
    print("[selfcheck] 已写 %s" % STATE_FILE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
