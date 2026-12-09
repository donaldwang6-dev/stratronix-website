#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_selfcheck.py — 元看门狗故障注入测试（零模型调用 · 全离线）

原则：自检脚本最容易变成「永远报 ok 的装饰品」。本测试用**注入假数据 + 打桩**的方式，
逐项验证 8 个检测器在真出故障时确实会报出来。

覆盖：
  T1 timer 停摆    —— 打桩 systemctl 返回陈旧 LastTrigger → 必须 critical
  T2 流水断流      —— 注入陈旧 health.ndjson → 必须 critical
  T3 gateway 探活  —— 打桩 HTTP 500 / 连不上 → 必须 critical
  T4 磁盘不足      —— 打桩 statvfs → 必须 critical
  T5 journal 过大  —— 打桩 journalctl → 必须 warn
  T6 日志超限截断  —— 造大文件 → 必须截断且体积下降
  T7 suspend 痕迹  —— 打桩 journal 含 Suspend → 必须 warn
  T8 双跑检测      —— 打桩 crontab + 伪造 systemd unit → 必须 warn

用法：python3 tests/test_selfcheck.py
退出码：0 = 全通过；1 = 有失败
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "lib", "selfcheck.py")
if ROOT + "/lib" not in sys.path:
    sys.path.insert(0, ROOT + "/lib")

PASS, FAIL = [], []


def stub(module, name, body):
    """在 module 全局替换一个函数（monkeypatch，不改源文件）"""
    module.__dict__[name] = body


def load_module():
    """加载脚本模块（用 importlib，路径任意）"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("hselfcheck", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check(name, cond, detail=""):
    if cond:
        PASS.append("%s ✅ %s" % (name, detail))
    else:
        FAIL.append("%s ❌ %s" % (name, detail))


def test_timer_stale(mod):
    """T1：timer 停摆 → critical（timer LastTrigger 与服务执行时间都陈旧）"""
    orig = mod.run

    def fake(cmd, timeout=15):
        j = " ".join(cmd)
        if "ExecMainStartTimestamp" in j:
            return "ExecMainStartTimestamp=Wed 2020-01-01 00:00:00 UTC\n"
        if "is-enabled" in j:
            return "enabled\n"
        if "systemctl" in j:
            return ("LastTriggerUSec=Wed 2020-01-01 00:00:00 UTC\n"
                    "ActiveState=active\n")
        return orig(cmd, timeout)

    mod.run = fake
    try:
        res = mod.check_timers()
    finally:
        mod.run = orig
    crit = [f for f in res if f.get("status") == "critical"]
    check("T1 timer 停摆 = critical", len(crit) >= 1,
          "命中 %d/%d 项 critical" % (len(crit), len(res)))


def test_timer_healthy(mod):
    """T1 反向：正常 timer → 不应报 critical"""
    res = mod.check_timers()
    crit = [f for f in res if f.get("status") == "critical"]
    check("T1b 正常 timer = 无 critical", len(crit) == 0,
          "critical %d 项" % len(crit))


def test_stream_stale(mod):
    """T2：体检流水断流 → critical"""
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, "health.ndjson")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": "2020-01-01T00:00:00Z", "status": "ok"}) + "\n")
        orig = mod.HEALTH_NDJSON
        mod.HEALTH_NDJSON = path
        try:
            r = mod.check_health_stream()
        finally:
            mod.HEALTH_NDJSON = orig
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    check("T2 体检流水断流 = critical", r.get("status") == "critical", r.get("detail", ""))


def test_gateway_fail(mod):
    """T3：gateway 探活失败 → critical"""
    orig = mod.urllib.request.urlopen

    def boom(*a, **k):
        raise mod.urllib.error.URLError("connection refused")

    mod.urllib.request.urlopen = boom
    try:
        r = mod.check_gateway()
    finally:
        mod.urllib.request.urlopen = orig
    check("T3 gateway 探活失败 = critical", r.get("status") == "critical", r.get("detail", ""))


def test_disk_low(mod):
    """T4：磁盘不足 → critical"""
    orig = os.statvfs

    class Fake:
        f_bavail = 1024
        f_frsize = 1024 * 1024      # 1GB 可用 < 20GB

    os.statvfs = lambda p: Fake()
    try:
        r = mod.check_disk()
    finally:
        os.statvfs = orig
    check("T4 磁盘不足 = critical", r.get("status") == "critical", r.get("detail", ""))


def test_journal_big(mod):
    """T5：journal 过大 → warn"""
    orig = mod.run
    mod.run = lambda cmd, timeout=15: ("Archived and active journals take up 900.0M "
                                       "in the file system.\n" if "journalctl" in " ".join(cmd)
                                       else orig(cmd, timeout))
    try:
        r = mod.check_journal()
    finally:
        mod.run = orig
    check("T5 journal 过大 = warn", r.get("status") == "warn", r.get("detail", ""))


def test_log_trim(mod):
    """T6：日志超限 → 截断"""
    tmp = tempfile.mkdtemp()
    try:
        big = os.path.join(tmp, "big.log")
        with open(big, "w", encoding="utf-8") as fh:
            for i in range(60000):
                fh.write("line %d %s\n" % (i, "x" * 60))
        before = os.path.getsize(big)
        orig = mod.LOG_TRIM_MAX_BYTES
        orig_targets = mod.LOG_TARGETS
        mod.LOG_TRIM_MAX_BYTES = 1024 * 1024   # 1MB 阈值，让 3MB 文件触发
        mod.LOG_TARGETS = [big]
        try:
            res = mod.check_logs()
        finally:
            mod.LOG_TRIM_MAX_BYTES = orig
            mod.LOG_TARGETS = orig_targets
        after = os.path.getsize(big)
        warned = any(f.get("status") == "warn" for f in res)
        check("T6 日志超限 = 截断", warned and after < before,
              "%d bytes → %d bytes, warn=%s" % (before, after, warned))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_suspend(mod):
    """T7：suspend 痕迹 → warn"""
    orig = mod.run
    mod.run = lambda cmd, timeout=15: ("Dec 09 22:00:00 host systemd[1]: Starting Suspend...\n"
                                       "Dec 09 22:01:00 host systemd[1]: Entering sleep state\n"
                                       if "journalctl" in " ".join(cmd) else orig(cmd, timeout))
    try:
        r = mod.check_suspend()
    finally:
        mod.run = orig
    check("T7 suspend 痕迹 = warn", r.get("status") == "warn", r.get("detail", ""))


def test_double_schedule(mod):
    """T8：cron + systemd 双跑 → warn"""
    tmp = tempfile.mkdtemp()
    try:
        unit_dir = os.path.join(tmp, "user")
        os.makedirs(unit_dir)
        with open(os.path.join(unit_dir, "harness-escalate.timer"), "w") as fh:
            fh.write("[Timer]\n")
        orig_run = mod.run
        orig_dir = mod.SYSTEMD_USER_DIR
        mod.run = lambda cmd, timeout=15: ("*/5 * * * * python3 /x/scripts/harness_escalate.py\n"
                                           if "crontab" in " ".join(cmd) else orig_run(cmd, timeout))
        mod.SYSTEMD_USER_DIR = unit_dir
        try:
            r = mod.check_double_schedule()
        finally:
            mod.run = orig_run
            mod.SYSTEMD_USER_DIR = orig_dir
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    check("T8 双跑 = warn", r.get("status") == "warn", r.get("detail", ""))


def main():
    mod = load_module()
    test_timer_stale(mod)
    test_timer_healthy(mod)
    test_stream_stale(mod)
    test_gateway_fail(mod)
    test_disk_low(mod)
    test_journal_big(mod)
    test_log_trim(mod)
    test_suspend(mod)
    test_double_schedule(mod)

    print("=" * 60)
    for l in PASS:
        print("PASS " + l)
    for l in FAIL:
        print("FAIL " + l)
    print("=" * 60)
    print("通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
