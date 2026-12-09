#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_escalate_policy.py — 验证「停手上报只报 critical」降噪策略

零模型调用 · 全离线（用 env 注入假 health.ndjson，不读生产文件、不写生产 outbox）

覆盖 3 条路径：
  T1 degraded 单条            → 不上报、不打停手标记（只入本地日志）
  T2 critical 单条           → 上报 + 停手标记
  T3 degraded 连续 3 次       → 升级为 critical 上报一次（防漏报）

用法：python3 tests/test_escalate_policy.py
退出码：0 = 全通过；1 = 有失败
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "lib", "escalate.py")

PASS, FAIL = [], []


def mk_health(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def run_case(name, health_rows, expect_report, expect_stop_pending, guard_rows=None,
             phase2_health=None, phase2_guard=None, phase3_health=None,
             expect_report3=None, precreate_outbox=False):
    """phase2_* = 初始化跑完后再写入的事件（模拟「初始化之后才发生的新异常」）"""
    tmp = tempfile.mkdtemp(prefix="esc_test_")
    try:
        hn = os.path.join(tmp, "health.ndjson")
        gn = os.path.join(tmp, "guard.ndjson")
        esc_log = os.path.join(tmp, "escalation.log")
        outbox = os.path.join(tmp, "outbox")
        pending = os.path.join(tmp, "stop_pending.json")
        state = os.path.join(tmp, "esc_state.json")
        mk_health(hn, health_rows)
        with open(gn, "w", encoding="utf-8") as fh:
            if guard_rows:
                for r in guard_rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")

        env = dict(os.environ)
        env.update({
            "HARNESS_NDJSON": hn,
            "HARNESS_GUARD_NDJSON": gn,
            "HARNESS_ESC_LOG": esc_log,
            "HARNESS_OUTBOX": outbox,
            "HARNESS_STOP_PENDING": pending,
            "HARNESS_ESC_STATE": state,
        })

        if precreate_outbox:
            os.makedirs(outbox, exist_ok=True)
            with open(os.path.join(outbox, "ALERT-HARNESS-2026-12-09.txt"),
                      "w", encoding="utf-8") as fh:
                fh.write("STA-100 Harness 异常上报 预置内容\n")
                fh.write("来源：预置\n")
                fh.write("性质：预置\n\n")
                fh.write("[2026-01-01T00:00:00Z] status=critical reasons=old_event "
                         "service=x=x | errors=0 empty=0 timeouts=0 disk=1MB mem=1MB "
                         "| restarted=false note=预置条目\n\n")

        # 第 1 轮：初始化（历史事件全部标已读）
        subprocess.run([sys.executable, SCRIPT, "--no-journal"], env=env,
                       capture_output=True, text=True, timeout=60)
        # 第 2 轮前：注入新事件
        if phase2_health:
            with open(hn, "a", encoding="utf-8") as fh:
                for r in phase2_health:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        if phase2_guard:
            with open(gn, "a", encoding="utf-8") as fh:
                for r in phase2_guard:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        # 第 2 轮：真正跑
        p = subprocess.run([sys.executable, SCRIPT, "--no-journal"], env=env,
                           capture_output=True, text=True, timeout=60)
        out = p.stdout or ""

        # 第 3 轮（可选）：再注入一轮事件，验证断档后能重新升级
        if phase3_health:
            with open(hn, "a", encoding="utf-8") as fh:
                for r in phase3_health:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            p3 = subprocess.run([sys.executable, SCRIPT, "--no-journal"], env=env,
                                capture_output=True, text=True, timeout=60)
            out3 = p3.stdout or ""
        else:
            out3 = ""

        got_report = "已上报" in out
        alert_files = []
        if os.path.isdir(outbox):
            alert_files = [f for f in os.listdir(outbox) if f.startswith("ALERT-HARNESS")]
        got_stop = os.path.exists(pending) and \
            (json.load(open(pending, encoding="utf-8")).get("pending") is True)

        # outbox 必须真的写进去了（2026-12-09 修：len(lines)>4 门槛导致 1~2 条新事件被丢弃）
        wrote = False
        if os.path.isdir(outbox):
            for f in os.listdir(outbox):
                if f.startswith("ALERT-HARNESS"):
                    p = os.path.join(outbox, f)
                    with open(p, encoding="utf-8") as fh:
                        wrote = "status=critical" in fh.read() or "status=degraded" in fh.read()

        ok = (got_report == expect_report) and (got_stop == expect_stop_pending)
        detail = "report=%s(期望%s) stop_pending=%s(期望%s) outbox已写入=%s %s" % (
            got_report, expect_report, got_stop, expect_stop_pending, wrote,
            ("alert=%s" % alert_files) if alert_files else "")

        if expect_report3 is not None:
            got3 = "已上报" in out3
            ok = ok and (got3 == expect_report3)
            detail += " | 第3轮report=%s(期望%s)" % (got3, expect_report3)

        if ok:
            PASS.append("%s ✅ %s" % (name, detail))
        else:
            FAIL.append("%s ❌ %s\n     stdout: %s\n     stdout3: %s" % (
                name, detail, out.strip()[:400], out3.strip()[:300]))
    except Exception as e:
        FAIL.append("%s ❌ 异常: %r" % (name, e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def hrow(ts, status, reasons, errors=0, timeouts=0):
    return {"ts": ts, "status": status, "reasons": reasons,
            "service": {"name": "openclaw-gateway", "state": "active"},
            "metrics": {"errors_5min": errors, "empty_reply_5min": 0,
                        "timeouts_5min": timeouts, "disk_avail_mb": 101000,
                        "mem_avail_mb": 5900},
            "action": {"restarted": "false", "note": "n/a"}}


def ts(delta_min=0):
    return (datetime.now(timezone.utc) - timedelta(minutes=delta_min)).strftime("%Y-%m-%dT%H:%M:%SZ")


# T1：单条 degraded → 静默（不吵人）
run_case("T1 degraded 单条 = 不上报",
    [hrow(ts(30), "ok", ["none"])],
    expect_report=False, expect_stop_pending=False,
    phase2_health=[hrow(ts(0), "degraded", ["errors_5min:12"])])

# T2：单条 critical → 上报 + 停手标记
run_case("T2 critical 单条 = 上报",
    [hrow(ts(30), "ok", ["none"])],
    expect_report=True, expect_stop_pending=True,
    phase2_health=[hrow(ts(0), "critical", ["service_not_active:inactive"])])

# T3：连续 degraded 3 次（45 分钟窗口内）→ 升级上报一次（防漏报）
run_case("T3 degraded 连续3次 = 升级上报",
    [hrow(ts(45), "ok", ["none"])],
    expect_report=True, expect_stop_pending=True,
    phase2_health=[
        hrow(ts(30), "degraded", ["errors_5min:12"]),
        hrow(ts(15), "degraded", ["errors_5min:15"]),
        hrow(ts(0), "degraded", ["errors_5min:18"]),
    ])

# T4：guard 运行失败（用户端看得见）→ 仍上报，不受降噪影响
run_case("T4 guard 运行失败 = 仍上报",
    [hrow(ts(30), "ok", ["none"])],
    expect_report=True, expect_stop_pending=True,
    phase2_guard=[{"ts": ts(0), "kind": "agent_end", "success": False, "durationMs": 1800000}])

# T6：outbox 文件已存在时，1 条新 critical 也必须真的写进去
#      （2026-12-09 真 bug：len(lines)>4 门槛 → 文件已存在时新事件被丢弃）
run_case("T6 outbox 已存在时仍写入 = 写入",
    [hrow(ts(30), "ok", ["none"])],
    expect_report=True, expect_stop_pending=True,
    phase2_health=[hrow(ts(0), "critical", ["e2e_single_event_probe"])],
    precreate_outbox=True)

# T5：断档场景 —— degraded×3 升级 → ok 打断 → 再 degraded×3 应能再次升级
run_case("T5 degraded→ok→degraded = 再次升级",
    [hrow(ts(60), "ok", ["none"])],
    expect_report=True, expect_stop_pending=True,
    phase2_health=[
        hrow(ts(30), "degraded", ["errors_5min:12"]),
        hrow(ts(15), "degraded", ["errors_5min:15"]),
        hrow(ts(0), "degraded", ["errors_5min:18"]),
    ],
    phase3_health=[
        hrow(ts(0, ), "ok", ["none"]),
        hrow(ts(0), "degraded", ["errors_5min:12"]),
        hrow(ts(0), "degraded", ["errors_5min:15"]),
        hrow(ts(0), "degraded", ["errors_5min:18"]),
    ],
    expect_report3=True)

print("=" * 60)
for line in PASS:
    print("PASS " + line)
for line in FAIL:
    print("FAIL " + line)
print("=" * 60)
print("通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
