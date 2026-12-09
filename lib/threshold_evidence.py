#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 阈值依据计算器（零模型调用 · 纯本机文件统计）

用途：任何阈值改动都必须有「数据 + 推导」依据。本脚本把依据**算出来**，避免拍脑袋。

数据源（全部只读本地文件）：
  1) ~/.local/state/sta100-harness/log/health.ndjson        健康采样（错误/空回复/超时计数）
  2) ~/.openclaw/agents/*/sessions/*.jsonl                  会话 transcript（回复延迟 / 在飞时长）
  3) ~/.openclaw/logs/session_governor.jsonl                会话轮转记录（体积 / 轮数）
  4) ~/.openclaw/state/harness_escalation_state.json        lane 超时 / 运行失败台账
  5) ~/.local/state/sta100-harness/log/guard.ndjson         运行时 guard 采样（agent_end 耗时）

用法：
  python3 lib/threshold_evidence.py --json            # 机器可读
  python3 lib/threshold_evidence.py --md              # 阈值对照表（Markdown）
  python3 lib/threshold_evidence.py --days 7          # transcript 回溯天数（默认 7）
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import sys
import time

HOME = os.path.expanduser("~")
HARNESS_LOG = os.path.join(HOME, ".local", "state", "sta100-harness", "log")
HEALTH_NDJSON = os.path.join(HARNESS_LOG, "health.ndjson")
GUARD_NDJSON = os.path.join(HARNESS_LOG, "guard.ndjson")
GOVERNOR_NDJSON = os.path.join(HOME, ".openclaw", "logs", "session_governor.jsonl")
ESCALATION = os.path.join(HOME, ".openclaw", "state", "harness_escalation_state.json")
AGENTS_ROOT = os.path.join(HOME, ".openclaw", "agents")
TAIL_BYTES = 1024 * 1024


def read_ndjson(path: str) -> list:
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def pct(values: list, p: float):
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round(p * len(s))) - 1))
    return s[idx]


def dist(values: list) -> dict:
    if not values:
        return {"n": 0}
    s = sorted(values)
    return {
        "n": len(s),
        "min": round(s[0], 1),
        "p50": round(pct(s, 0.50), 1),
        "p75": round(pct(s, 0.75), 1),
        "p90": round(pct(s, 0.90), 1),
        "p95": round(pct(s, 0.95), 1),
        "p99": round(pct(s, 0.99), 1),
        "max": round(s[-1], 1),
        "mean": round(sum(s) / len(s), 2),
    }


def health_evidence() -> dict:
    rows = read_ndjson(HEALTH_NDJSON)
    out = {"file": HEALTH_NDJSON, "samples": len(rows)}
    if not rows:
        return out
    out["span"] = [rows[0].get("ts"), rows[-1].get("ts")]
    out["status"] = dict(collections.Counter(r.get("status") for r in rows))
    metrics = {}
    for key in ("errors_5min", "empty_reply_5min", "timeouts_5min"):
        vals = [float((r.get("metrics") or {}).get(key, 0) or 0) for r in rows]
        metrics[key] = dist(vals)
        metrics[key]["firing_counts"] = {
            str(th): sum(1 for v in vals if v > th)
            for th in (0, 1, 2, 3, 4, 6, 9, 12, 15, 18, 20, 24, 30)
        }
        metrics[key]["zeros"] = sum(1 for v in vals if v == 0)
    out["metrics"] = metrics
    # 近 12 小时（最近 48 个采样，15 分钟一条）
    recent = rows[-48:]
    rec = {}
    for key in ("errors_5min", "empty_reply_5min", "timeouts_5min"):
        vals = [float((r.get("metrics") or {}).get(key, 0) or 0) for r in recent]
        rec[key] = dist(vals)
    out["last_12h"] = {"samples": len(recent), "metrics": rec}
    return out


def transcript_evidence(days: int) -> dict:
    """回复延迟（user → 下一个 assistant）与在飞时长（assistant toolUse → 下一个 assistant）。"""
    cutoff = time.time() - days * 86400
    latencies = []
    reply_latencies = []
    runs = []
    sessions = 0
    for path in glob.glob(os.path.join(AGENTS_ROOT, "*", "sessions", "*.jsonl")):
        if path.endswith(".trajectory.jsonl"):
            continue
        try:
            if os.path.getmtime(path) < cutoff:
                continue
            size = os.path.getsize(path)
            with open(path, "rb") as fh:
                if size > TAIL_BYTES:
                    fh.seek(size - TAIL_BYTES)
                data = fh.read()
        except OSError:
            continue
        events = []
        for raw in data.split(b"\n"):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if obj.get("type") != "message":
                continue
            msg = obj.get("message") or {}
            ts = msg.get("timestamp")
            try:
                ts = float(ts) / 1000.0 if ts and float(ts) > 1e11 else float(ts or 0)
            except (TypeError, ValueError):
                ts = 0.0
            has_text = False
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and (part.get("text") or "").strip():
                        has_text = True
                        break
            elif isinstance(content, str) and content.strip():
                has_text = True
            events.append((ts, msg.get("role") or "", msg.get("stopReason") or "", has_text))
        if not events:
            continue
        sessions += 1
        for i, (ts, role, stop, has_text) in enumerate(events):
            if role != "user":
                continue
            nxt = None
            for j in range(i + 1, len(events)):
                if events[j][1] == "assistant":
                    nxt = events[j][0]
                    break
            if nxt and ts and nxt > ts:
                latencies.append(nxt - ts)
            nxt_reply = None
            for j in range(i + 1, len(events)):
                if events[j][1] == "assistant" and events[j][3]:
                    nxt_reply = events[j][0]
                    break
            if nxt_reply and ts and nxt_reply > ts:
                reply_latencies.append(nxt_reply - ts)
        for i, (ts, role, stop, has_text) in enumerate(events):
            if role != "assistant" or stop not in ("toolUse", "toolCall", "running"):
                continue
            nxt = None
            for j in range(i + 1, len(events)):
                if events[j][1] == "assistant":
                    nxt = events[j][0]
                    break
            if nxt and ts and nxt > ts:
                runs.append(nxt - ts)
    return {
        "days": days,
        "sessions_scanned": sessions,
        "reply_latency_sec": dist(latencies),
        "reply_latency_over": {
            "60": sum(1 for x in latencies if x > 60),
            "90": sum(1 for x in latencies if x > 90),
            "120": sum(1 for x in latencies if x > 120),
            "180": sum(1 for x in latencies if x > 180),
            "300": sum(1 for x in latencies if x > 300),
        },
        "first_text_reply_latency_sec": dist(reply_latencies),
        "first_text_reply_over": {
            "30": sum(1 for x in reply_latencies if x > 30),
            "60": sum(1 for x in reply_latencies if x > 60),
            "90": sum(1 for x in reply_latencies if x > 90),
            "120": sum(1 for x in reply_latencies if x > 120),
            "180": sum(1 for x in reply_latencies if x > 180),
            "300": sum(1 for x in reply_latencies if x > 300),
            "600": sum(1 for x in reply_latencies if x > 600),
        },
        "inflight_run_sec": dist(runs),
        "inflight_over": {
            "180": sum(1 for x in runs if x > 180),
            "600": sum(1 for x in runs if x > 600),
            "900": sum(1 for x in runs if x > 900),
            "1500": sum(1 for x in runs if x > 1500),
            "1800": sum(1 for x in runs if x > 1800),
        },
    }


def rotation_evidence() -> dict:
    rows = read_ndjson(GOVERNOR_NDJSON)
    out = {"file": GOVERNOR_NDJSON, "total": len(rows)}
    if not rows:
        return out
    by_day = collections.Counter()
    sizes = []
    turns = []
    for r in rows:
        ts = r.get("ts")
        try:
            day = time.strftime("%Y-%m-%d", time.localtime(float(ts)))
        except (TypeError, ValueError):
            continue
        by_day[day] += 1
        if day == time.strftime("%Y-%m-%d"):
            reason = str(r.get("reason", ""))
            if reason.startswith("size("):
                try:
                    sizes.append(int(reason.split("(")[1].split("K")[0]))
                except (IndexError, ValueError):
                    pass
            if isinstance(r.get("turns"), int):
                turns.append(r["turns"])
    out["per_day"] = dict(sorted(by_day.items()))
    out["today"] = {
        "rotations": by_day.get(time.strftime("%Y-%m-%d"), 0),
        "size_kb_at_rotation": sorted(sizes),
        "turns_at_rotation": sorted(turns),
        "size_over_limit_150k": sorted(x for x in sizes if x > 150),
    }
    return out


def escalation_evidence() -> dict:
    try:
        with open(ESCALATION, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {"file": ESCALATION, "ok": False}
    seen = data.get("seen", []) if isinstance(data, dict) else []
    kinds = collections.Counter()
    for item in seen:
        if not isinstance(item, str) or "|" not in item:
            continue
        _, _, reason = item.partition("|")
        kinds[reason.split(",")[0]] += 1
    return {"file": ESCALATION, "ok": True, "total": len(seen), "kinds": dict(kinds)}


def guard_evidence() -> dict:
    rows = read_ndjson(GUARD_NDJSON)
    durs = [float(r.get("durationMs", 0) or 0) / 1000.0 for r in rows if r.get("durationMs")]
    fails = sum(1 for r in rows if r.get("success") is False)
    out = {"file": GUARD_NDJSON, "samples": len(rows), "failed_runs": fails}
    out["duration_sec"] = dist(durs)
    return out


def build(days: int) -> dict:
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "health": health_evidence(),
        "transcript": transcript_evidence(days),
        "rotation": rotation_evidence(),
        "escalation": escalation_evidence(),
        "guard": guard_evidence(),
    }


def to_markdown(data: dict) -> str:
    h = data.get("health", {})
    t = data.get("transcript", {})
    r = data.get("rotation", {})
    lines = []
    lines.append("# 阈值依据表（实测数据 + 推导）\n")
    lines.append("生成时间：%s（零模型调用，纯本机文件统计）\n" % data.get("generated_at"))
    lines.append("## 1 健康判定阈值（观察窗口 15 分钟）\n")
    lines.append("样本：%s 条，区间 %s，状态分布 %s\n" % (
        h.get("samples"), " → ".join(h.get("span", ["", ""])), h.get("status")))
    lines.append("| 指标 | n | p50 | p95 | p99 | max | 均值 | 零值样本 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for key, label in (("errors_5min", "错误行"), ("empty_reply_5min", "空回复"), ("timeouts_5min", "超时命中")):
        m = (h.get("metrics") or {}).get(key, {})
        if not m:
            continue
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            label, m.get("n"), m.get("p50"), m.get("p95"), m.get("p99"), m.get("max"),
            m.get("mean"), m.get("zeros")))
    lines.append("\n### 各候选阈值的触发次数（全样本）\n")
    for key, label in (("errors_5min", "错误行"), ("empty_reply_5min", "空回复"), ("timeouts_5min", "超时命中")):
        fc = (h.get("metrics") or {}).get(key, {}).get("firing_counts", {})
        if not fc:
            continue
        lines.append("- %s：%s" % (label, "，".join(">%s→%s次" % (k, v) for k, v in sorted(fc.items(), key=lambda x: int(x[0])))))
    lines.append("\n## 2 秒回 / 降级判定阈值\n")
    lat = t.get("reply_latency_sec", {})
    run = t.get("inflight_run_sec", {})
    lines.append("- transcript 回溯 %s 天，扫描会话 %s 个" % (t.get("days"), t.get("sessions_scanned")))
    lines.append("- 用户消息→下一次 assistant 回复延迟（秒）：%s" % lat)
    lines.append("  - 超阈计数：%s" % t.get("reply_latency_over"))
    lines.append("- 用户消息→**第一条有正文的 assistant 回复**延迟（秒，真实等待体感）：%s" % t.get("first_text_reply_latency_sec"))
    lines.append("  - 超阈计数：%s" % t.get("first_text_reply_over"))
    lines.append("- assistant 在飞轮次时长（toolUse→下一次 assistant，秒）：%s" % run)
    lines.append("  - 超阈计数：%s" % t.get("inflight_over"))
    lines.append("\n## 3 会话轮转（session_governor）\n")
    lines.append("- 总轮转次数：%s；每日：%s" % (r.get("total"), r.get("per_day")))
    lines.append("- 今日轮转：%s 次；轮转时体积(KB)：%s；轮次：%s" % (
        (r.get("today") or {}).get("rotations"),
        (r.get("today") or {}).get("size_kb_at_rotation"),
        (r.get("today") or {}).get("turns_at_rotation")))
    lines.append("\n## 4 运行失败 / lane 超时台账\n")
    lines.append("- %s" % json.dumps(data.get("escalation", {}), ensure_ascii=False))
    lines.append("\n## 5 运行时 guard 采样\n")
    lines.append("- %s" % json.dumps(data.get("guard", {}), ensure_ascii=False))
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(prog="threshold-evidence")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--md", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    data = build(args.days)
    text = json.dumps(data, ensure_ascii=False, indent=2) if args.json else to_markdown(data)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print("[threshold-evidence] 已写出 %s" % args.out)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
