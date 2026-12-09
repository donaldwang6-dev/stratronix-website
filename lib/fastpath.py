#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 加速回话 + 任务处理（V2.1 · 零模型调用）

设计原则（对齐 AGENTS.md 硬闸与既有 V2.0 范式）：
  * **零模型调用**：纯 python3 标准库，不 import 任何 LLM SDK。
  * **零网络请求**：模块内不出现任何 HTTP 客户端 / URL 字面量；
    唯一的出站通道是「ack 秒回」，且必须显式 --send 且配置 FASTPATH_ACK_SEND=true，
    出站复用本机 OpenClaw 既有 CLI（openclaw message send / openclaw channels resolve），
    绝不自建飞书 HTTP 客户端。默认关闭时 ack 只落盘。
  * **只读探针**：probe / route / status 不写任何业务状态。
  * **dry-run 不写盘**：ack --dry-run 只打印，不写状态 / 流水 / 队列。
  * **只出方案 + 队列两段式派发**：route 产出方案并可写派发队列；
    dispatch 把队列条目物化成**真实的 isolated 子会话**（openclaw cron add --session isolated
    --light-context），本模块自身**绝不**派生嵌套子会话、**绝不**用 context:"fork"。
  * **证据先行**：每个状态判定都必须附证据行（文件路径 + 行号 + 关键字段），禁止只给结论。
  * **禁个人真实姓名**：文案与输出只称「公司 / 管理层」。

子命令：
  probe     会话 / 通道状态探针（IDLE / WAITING_REPLY / BUSY_LONG / STALLED）
  ack       生成秒回文案（≤N 字，含 收到 / 处理 / 预计 / 完成后回 四要素）；--auto 批量
  route     长活外迁方案器（--dispatch 可写派发队列）
  dispatch  派发队列消费器（把队列条目物化成真实 isolated 子会话）
  watchdog  加固：撞上限前预警 / 连续超时降级 / 熔断
  status    汇总
  selfcheck 0 模型 / 0 网络 静态自检（供离线自测调用）

用法：
  python3 lib/fastpath.py probe --json
  python3 lib/fastpath.py ack --session <id> --dry-run
  python3 lib/fastpath.py route --json
  python3 lib/fastpath.py watchdog
  python3 lib/fastpath.py status
"""
from __future__ import annotations

import argparse
import hashlib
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

# ------------------------------------------------------------------ 配置


def load_conf(path: str = CONF_PATH) -> dict:
    """解析 harness.conf（简单 KEY="VALUE"，不执行 shell；$HOME 会被展开）。"""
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
    """布尔开关：环境变量优先于配置文件（便于离线自测覆盖）。"""
    raw = os.environ.get(key)
    if raw is None:
        raw = conf.get(key, default)
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def _paths(conf: dict = CONF) -> dict:
    env_state = os.environ.get("FASTPATH_STATE_DIR")
    state_dir = env_state or conf.get("FASTPATH_STATE_DIR") \
        or os.path.join(HOME, ".local", "state", "sta100-harness", "fastpath")
    # FASTPATH_STATE_DIR 覆盖时，派生文件（派发队列）也跟到该目录（自测隔离）
    dispatch_queue = os.path.join(state_dir, "dispatch_queue.jsonl") if env_state \
        else (conf.get("FASTPATH_DISPATCH_QUEUE")
              or os.path.join(state_dir, "dispatch_queue.jsonl"))
    return {
        "state_dir": state_dir,
        "state": os.path.join(state_dir, "state.json"),
        "ledger": os.path.join(state_dir, "fastpath.ndjson"),
        "queue": os.path.join(state_dir, "ack_queue.jsonl"),
        "dispatch_queue": dispatch_queue,
        "claims_dir": os.path.join(state_dir, "dispatch_claims"),
    }


PATHS = _paths()

# 探针默认扫描根目录（各 agent 的会话目录）
DEFAULT_AGENTS_ROOT = os.path.join(HOME, ".openclaw", "agents")
OPENCLAW_STATE = os.path.join(HOME, ".openclaw", "state")

# 卡死特征（只认明确表述，禁把「timeoutSeconds」这类参数名误判为卡死）
STALL_SIGNATURES = (
    "lane timeout",
    "lane_timeout",
    "Something went wrong",
    "This reply completed without visible content",
    "empty reply",
    "timed out",
    "ETIMEDOUT",
    "runTimeout exceeded",
)

# 会话内判定为「在飞」的 assistant stopReason
INFLIGHT_STOPS = ("toolUse", "toolCall", "running")

# 判定「已给用户回复」的 assistant stopReason（其余算在飞/异常，不算回复）
FINAL_STOPS = ("endTurn", "stop", "complete", "stop_sequence", "end_turn")

# 秒回文案四要素（缺一不可）
ACK_ELEMENTS = ("收到", "处理", "预计", "完成后回")

# 秒回文案「禁含」词表：价格 / 承诺 / 对外口径 / 内部成本 一律不得出现在出站文案里。
# 秒回只允许出现「收到 / 处理中 / 预计 N 分钟 / 完成后回」这类中性信息。
ACK_FORBIDDEN = (
    "价格", "报价", "成本", "费用", "元/", "块钱", "人民币", "美元", "USD", "$", "¥",
    "承诺", "保证", "必达", "必成", "一定能", "必然", "最便宜", "优惠", "折扣", "免费",
    "退款", "合同", "SLA", "对外口径", "内部成本", "毛利", "利润", "营收",
)

TAIL_BYTES = 512 * 1024
# 全文件流式扫描上限（8MB）—— 超过则只看尾部；正常会话远小于此
SCAN_MAX_BYTES = 8 * 1024 * 1024

UID_RE = re.compile(r"\b(ou_[0-9a-f]{16,}|oc_[0-9a-f]{16,})\b", re.I)
AT_RE = re.compile(r"<at\s+user_id=")

# fastpath 自身会话识别标记（2026-12-09 环路熔断）
# 外迁子会话的触发文案里带这段标题；用它识别「这个会话本身就是 fastpath 派出来的」。
# 为什么要识别：fastpath 子会话若因上游 429/超时停在 WAITING_REPLY，会被探针当成新的
# 长活目标 → 再次外迁 → 再生成一个子会话 → 无限自我放大（2026-12-09 实测 4 级链：
# 5963fa05→2dad5f09→6ca02eb0→2d771e8d→d132ca54→…）。识别后不再二次外迁。
FASTPATH_MARKER = "【STA-100 fastpath 长活外迁】"
FASTPATH_CRON_NAME_RE = re.compile(r"sta100-fastpath-[0-9a-f]{8,}", re.I)


def now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def now_iso(ts: float = None) -> str:
    ts = ts if ts is not None else now_ts()
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def clip(text: str, limit: int = 160) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "…"


# ------------------------------------------------------------------ 状态读写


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


def load_state(paths: dict = None) -> dict:
    paths = paths or PATHS
    st = read_json(paths["state"], {}) or {}
    st.setdefault("version", 1)
    st.setdefault("sessions", {})
    st.setdefault("watchdog", {}).setdefault("criteria", {})
    st.setdefault("watchdog", {}).setdefault("breaker", None)
    st.setdefault("ack", {}).setdefault("last", {})
    return st


def save_state(st: dict, paths: dict = None) -> None:
    paths = paths or PATHS
    st["updated"] = now_iso()
    write_json(paths["state"], st)


# ------------------------------------------------------------------ transcript 解析


def _count_newlines(path: str, upto: int) -> int:
    """统计文件前 upto 字节中的换行数（纯字节扫描，不解析）。"""
    if upto <= 0:
        return 0
    total = 0
    remaining = upto
    try:
        with open(path, "rb") as fh:
            while remaining > 0:
                chunk = fh.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                total += chunk.count(b"\n")
                remaining -= len(chunk)
    except OSError:
        return 0
    return total


def read_recent_events(path: str, tail_bytes: int = TAIL_BYTES):
    """读取会话文件尾部若干条事件，返回 (events, 起始行号)。

    events 元素： {"line": int, "role": str, "ts": float, "stop": str, "raw": str}
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], 0
    start = max(0, size - tail_bytes)
    first_line = _count_newlines(path, start) + 1
    events = []
    try:
        with open(path, "rb") as fh:
            if start:
                fh.seek(start)
            data = fh.read()
    except OSError:
        return [], 0
    for i, raw in enumerate(data.split(b"\n")):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if obj.get("type") != "message":
            continue
        msg = obj.get("message") or {}
        role = msg.get("role") or ""
        ts = msg.get("timestamp")
        try:
            ts = float(ts) / 1000.0 if ts and float(ts) > 1e11 else float(ts or 0)
        except (TypeError, ValueError):
            ts = 0.0
        events.append({
            "line": first_line + i,
            "role": role,
            "ts": ts,
            "stop": msg.get("stopReason") or "",
            "raw": raw.decode("utf-8", "replace")[:20000],
        })
    return events, first_line


def scan_transcript(path: str, now: float, stall_window: int, max_bytes: int = SCAN_MAX_BYTES) -> dict:
    """**流式**扫描会话 transcript（全文件，不受尾部窗口限制）。

    为什么不用尾部窗口：长活会话里「用户最后一条消息」位于文件**开头**，
    尾部窗口（512KB）会把开头裁掉 → 用户明明在等，却判定为「已回复」（漏发秒回）。
    实测：长会话文件可达 MB 级（本机 570KB+），尾部窗口会丢事件。

    内存 O(1)：只保留聚合量 + 有限状态（targets ≤ 5、stall_hits ≤ 5）。
    """
    stats = {
        "file": path,
        "last_user_ts": 0.0, "last_user_line": 0,
        "last_assistant_ts": 0.0, "last_assistant_line": 0, "last_stop": "",
        "last_final_ts": 0.0, "last_final_line": 0,
        "user_msgs": 0, "assistant_msgs": 0, "tool_errors": 0,
        "stall_hits": [], "group": False, "targets": [],
        "first_ts": 0.0, "last_ts": 0.0,
        "is_fastpath": False, "fastpath_line": 0,
    }
    try:
        size = os.path.getsize(path)
    except OSError:
        return stats
    start = 0
    if size > max_bytes:
        start = size - max_bytes
    line_no = _count_newlines(path, start) if start else 0
    seen_targets = set()
    try:
        with open(path, "rb") as fh:
            if start:
                fh.seek(start)
            buf = b""
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                buf += chunk
                lines = buf.split(b"\n")
                buf = lines.pop()
                for raw in lines:
                    line_no += 1
                    if not raw.strip():
                        continue
                    try:
                        obj = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if obj.get("type") != "message":
                        continue
                    msg = obj.get("message") or {}
                    role = msg.get("role") or ""
                    stop = msg.get("stopReason") or ""
                    ts = msg.get("timestamp")
                    try:
                        ts = float(ts) / 1000.0 if ts and float(ts) > 1e11 else float(ts or 0)
                    except (TypeError, ValueError):
                        ts = 0.0
                    if ts:
                        if not stats["first_ts"] or ts < stats["first_ts"]:
                            stats["first_ts"] = ts
                        if ts > stats["last_ts"]:
                            stats["last_ts"] = ts
                    text = raw.decode("utf-8", "replace")
                    if role == "user":
                        stats["user_msgs"] += 1
                        if ts >= stats["last_user_ts"]:
                            stats["last_user_ts"] = ts
                            stats["last_user_line"] = line_no
                        if AT_RE.search(text):
                            stats["group"] = True
                        # fastpath 自身会话 → 标记（不再对它二次外迁，避免自我放大环路）
                        if FASTPATH_MARKER in text or FASTPATH_CRON_NAME_RE.search(text):
                            if not stats["is_fastpath"]:
                                stats["is_fastpath"] = True
                                stats["fastpath_line"] = line_no
                        for m in UID_RE.finditer(text):
                            tid = m.group(1)
                            if tid not in seen_targets:
                                seen_targets.add(tid)
                                if len(stats["targets"]) < 5:
                                    stats["targets"].append(tid)
                        # 只有「用户明确报障」的文本才算卡死信号（防自我引用误判）
                        if ts and ts >= now - stall_window:
                            low = text.lower()
                            for sig in STALL_SIGNATURES:
                                if sig.lower() in low:
                                    if len(stats["stall_hits"]) < 5:
                                        stats["stall_hits"].append({"line": line_no, "sig": sig, "role": role})
                                    break
                    elif role == "assistant":
                        stats["assistant_msgs"] += 1
                        if ts >= stats["last_assistant_ts"]:
                            stats["last_assistant_ts"] = ts
                            stats["last_assistant_line"] = line_no
                            stats["last_stop"] = stop
                        # 「已给用户回复」= 非在飞 stopReason（endTurn 等）
                        if stop in FINAL_STOPS and ts >= stats["last_final_ts"]:
                            stats["last_final_ts"] = ts
                            stats["last_final_line"] = line_no
                    elif role == "toolResult":
                        if '"isError":true' in text.replace(" ", ""):
                            stats["tool_errors"] += 1
    except OSError:
        return stats
    return stats


def summarize_transcript(path: str, now: float, stall_window: int) -> dict:
    """从会话 transcript 抽取判定所需特征（全文件流式扫描）。"""
    rec = scan_transcript(path, now, stall_window)
    rec["events"] = rec["user_msgs"] + rec["assistant_msgs"]
    # 运行被中断（aborted / error）= 硬卡死信号（仅当它就是「最后一轮」才算）
    if rec["last_stop"] in ("aborted", "error") and rec["last_assistant_ts"] \
            and rec["last_assistant_ts"] >= now - stall_window:
        rec["stall_hits"].append({"line": rec["last_assistant_line"],
                                  "sig": "run_" + rec["last_stop"], "role": "assistant"})
    # 用户最后一条消息之后没有一条真正给用户的回复（endTurn 等）= 仍在等
    rec["pending_user"] = bool(
        rec["last_user_ts"] and
        (rec["last_final_ts"] == 0 or rec["last_user_ts"] > rec["last_final_ts"])
    )
    rec["inflight"] = rec["last_stop"] in INFLIGHT_STOPS
    return rec


def iter_session_files(agents_root: str, now: float, window_hours: int, max_files: int = 60):
    """列出窗口内最近改动的会话 transcript（排除 trajectory 副本）。"""
    out = []
    if not os.path.isdir(agents_root):
        return out
    cutoff = now - window_hours * 3600
    for agent in sorted(os.listdir(agents_root)):
        sdir = os.path.join(agents_root, agent, "sessions")
        if not os.path.isdir(sdir):
            continue
        try:
            names = os.listdir(sdir)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".jsonl") or name.endswith(".trajectory.jsonl"):
                continue
            path = os.path.join(sdir, name)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime < cutoff:
                continue
            out.append({"agent": agent, "session_id": name[:-6], "path": path, "mtime": mtime})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out[:max_files]


def ev(file: str, line, field: str, value) -> dict:
    """构造一条证据行：文件 + 行号 + 关键字段。"""
    return {"file": file, "line": line, "field": field, "value": value}


# ------------------------------------------------------------------ 判定


def classify(rec: dict, conf: dict, now: float) -> dict:
    """四态判定：IDLE / WAITING_REPLY / BUSY_LONG / STALLED，每个判定附证据行。"""
    wait_sec = _int(conf, "FASTPATH_WAIT_REPLY_SEC", 90)
    busy_sec = _int(conf, "FASTPATH_BUSY_LONG_SEC", 180)
    evidence = []

    wait_age = (now - rec["last_user_ts"]) if rec["last_user_ts"] else None
    run_age = (now - rec["last_assistant_ts"]) if rec["last_assistant_ts"] else None

    if rec["last_user_ts"]:
        evidence.append(ev(rec["file"], rec["last_user_line"], "last_user_ts",
                           "%s（距今 %ds）" % (now_iso(rec["last_user_ts"]), int(wait_age))))
    if rec["last_assistant_ts"]:
        evidence.append(ev(rec["file"], rec["last_assistant_line"], "last_assistant_stop",
                           "%s / stopReason=%s（距今 %ds）" % (
                               now_iso(rec["last_assistant_ts"]), rec["last_stop"] or "-",
                               int(run_age))))

    state = "IDLE"
    reason = "无待回消息，且无在飞长活"

    if rec["stall_hits"]:
        state = "STALLED"
        reason = "命中卡死特征 %s" % rec["stall_hits"][0]["sig"]
        for hit in rec["stall_hits"][:3]:
            evidence.append(ev(rec["file"], hit["line"], "stall_signature",
                               "%s（role=%s）" % (hit["sig"], hit["role"])))
    elif rec["inflight"] and run_age is not None and run_age >= busy_sec:
        state = "BUSY_LONG"
        reason = "在飞运行已 %ds（阈值 %ds）" % (int(run_age), busy_sec)
        evidence.append(ev(rec["file"], rec["last_assistant_line"], "inflight_run_age",
                           "%ds ≥ FASTPATH_BUSY_LONG_SEC=%ds" % (int(run_age), busy_sec)))
    elif rec["pending_user"] and wait_age is not None and wait_age >= wait_sec:
        state = "WAITING_REPLY"
        reason = "用户消息已 %ds 未回（阈值 %ds）" % (int(wait_age), wait_sec)
        evidence.append(ev(rec["file"], rec["last_user_line"], "unanswered_user",
                           "%ds ≥ FASTPATH_WAIT_REPLY_SEC=%ds" % (int(wait_age), wait_sec)))

    need_ack = bool(rec["pending_user"] and wait_age is not None and wait_age >= wait_sec)
    is_fastpath = bool(rec.get("is_fastpath"))
    if is_fastpath:
        evidence.append(ev(rec["file"], rec.get("fastpath_line", 0), "fastpath_self_session",
                           "本会话由 fastpath 外迁派生（自触发文案命中）→ 不再二次外迁"))
    return {
        "session_id": rec.get("session_id", ""),
        "agent": rec.get("agent", ""),
        "file": rec["file"],
        "is_fastpath": is_fastpath,
        "state": state,
        "reason": reason,
        "pending_user": rec["pending_user"],
        "inflight": rec["inflight"],
        "need_ack": need_ack,
        "last_user_ts": rec.get("last_user_ts", 0),
        "wait_age_sec": int(wait_age) if wait_age is not None else None,
        "run_age_sec": int(run_age) if run_age is not None else None,
        "tool_errors": rec["tool_errors"],
        "stall_hits": rec["stall_hits"],
        "group": rec["group"],
        "targets": rec["targets"][:5],
        "evidence": evidence,
    }


def recent_harness_failures(window_sec: int, now: float) -> list:
    """从 harness 升级台账里取窗口内的「运行失败 / lane 超时疑似」事件（全局信号）。"""
    path = os.path.join(OPENCLAW_STATE, "harness_escalation_state.json")
    data = read_json(path, {}) or {}
    out = []
    for item in data.get("seen", []) if isinstance(data, dict) else []:
        if not isinstance(item, str) or "|" not in item:
            continue
        ts_raw, _, reason = item.partition("|")
        if "agent_run_failed" not in reason:
            continue
        try:
            ts = datetime.strptime(ts_raw, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            try:
                ts = datetime.strptime(ts_raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
        if ts >= now - window_sec:
            out.append({"ts": ts, "reason": reason, "file": path})
    return out


def probe_sessions(conf: dict = None, now: float = None, agents_root: str = None,
                   window_hours: int = None, max_files: int = 60) -> list:
    conf = conf or CONF
    now = now if now is not None else now_ts()
    agents_root = agents_root or DEFAULT_AGENTS_ROOT
    window_hours = window_hours if window_hours is not None else _int(conf, "FASTPATH_SCAN_WINDOW_HOURS", 12)
    stall_window = _int(conf, "FASTPATH_STALL_WINDOW_SEC", 1800)

    rotated = set()
    rot = read_json(os.path.join(OPENCLAW_STATE, "session_rotate_pending.json"), []) or []
    for item in rot if isinstance(rot, list) else []:
        if isinstance(item, dict) and item.get("session"):
            rotated.add(str(item["session"]).split("/")[-1])

    out = []
    failures = recent_harness_failures(stall_window, now)
    for item in iter_session_files(agents_root, now, window_hours, max_files):
        rec = summarize_transcript(item["path"], now, stall_window)
        rec["session_id"] = item["session_id"]
        rec["agent"] = item["agent"]
        judged = classify(rec, conf, now)
        # 全局信号：窗口内 harness 记录过运行失败 / lane 超时疑似 → 当时在跑的会话判 STALLED
        activity_lo = rec.get("first_ts") or 0.0
        activity_hi = rec.get("last_ts") or 0.0
        for fail in failures:
            in_interval = activity_lo and activity_lo - 60 <= fail["ts"] <= activity_hi + 60
            if in_interval and not rec["inflight"]:
                judged["state"] = "STALLED"
                judged["reason"] = "harness 台账记有运行失败（%s）" % fail["reason"]
                judged["evidence"].append(ev(
                    fail["file"], 0, "harness_run_failed",
                    "%s（%s，与本会话活动区间重叠）" % (now_iso(fail["ts"]), fail["reason"])))
                break
        if item["session_id"] in rotated:
            judged["rotated"] = True
            judged["evidence"].append(ev(
                os.path.join(OPENCLAW_STATE, "session_rotate_pending.json"), 0, "rotated_session",
                "%s（超限已轮转）" % item["session_id"]))
        out.append(judged)
    return out


def probe(conf: dict = None, now: float = None, agents_root: str = None) -> dict:
    conf = conf or CONF
    now = now if now is not None else now_ts()
    sessions = probe_sessions(conf=conf, now=now, agents_root=agents_root)
    agents = read_json(os.path.join(OPENCLAW_STATE, "agent_run_state.json"), {}) or {}
    counts = {}
    for s in sessions:
        counts[s["state"]] = counts.get(s["state"], 0) + 1
    return {
        "ts": now_iso(now),
        "enabled": _bool(conf, "FASTPATH_ENABLED", True),
        "counts": counts,
        "sessions": sessions,
        "agent_run_state": agents.get("agents", agents),
        "rotated_sessions": sorted(rotated_ids()),
    }


def rotated_ids() -> set:
    rot = read_json(os.path.join(OPENCLAW_STATE, "session_rotate_pending.json"), []) or []
    out = set()
    for item in rot if isinstance(rot, list) else []:
        if isinstance(item, dict) and item.get("session"):
            out.add(str(item["session"]).split("/")[-1])
    return out


# ------------------------------------------------------------------ 出站目标反查


def session_store_entry(agent: str, session_id: str) -> dict:
    """从本机 session store 反查会话的出站目标（只读，零模型）。"""
    path = os.path.join(HOME, ".openclaw", "agents", agent, "sessions", "sessions.json")
    data = read_json(path, {}) or {}
    if not isinstance(data, dict):
        return {}
    for key, val in data.items():
        if not isinstance(val, dict) or val.get("sessionId") != session_id:
            continue
        ctx = val.get("deliveryContext") or {}
        return {
            "session_key": key,
            "to": ctx.get("to") or val.get("lastTo") or "",
            "chat_type": val.get("chatType") or "",
            "channel": ctx.get("channel") or val.get("lastChannel") or "",
            "is_subagent": ":subagent:" in str(key),
        }
    return {}


def normalize_target(to: str) -> str:
    """把 store 里的 deliveryContext.to 归一成 message send 可用的 target。"""
    to = (to or "").strip()
    if to.startswith("user:"):
        return to[len("user:"):]
    return to


def session_locked(session_file: str, max_age_sec: int = 1800) -> dict:
    """判断会话 transcript 是否正被占用（OpenClaw 写锁）。

    平台事实（2026-12-09 实测）：一轮 agent turn 运行期间，gateway 持有该会话的
    `.jsonl.lock`；此时 `openclaw message send` 写入该会话会抛
    SessionWriteLockTimeoutError（等 60s 后失败）→ **不打断正在跑的回合**，
    只在锁空闲（回合已结束 = 用户真的等不到回复）时才发秒回。
    """
    out = {"locked": False, "lock_path": "", "age_sec": None, "pid": None}
    if not session_file:
        return out
    lock_path = session_file + ".lock"
    try:
        st = os.stat(lock_path)
    except OSError:
        return out
    out["lock_path"] = lock_path
    out["age_sec"] = int(max(0, time.time() - st.st_mtime))
    try:
        with open(lock_path, encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        out["pid"] = data.get("pid")
        out["created_at"] = data.get("createdAt")
    except (OSError, ValueError):
        pass
    # 锁超过 lane 上限（默认 1800s）视为陈旧（那一轮早该结束了）
    out["locked"] = out["age_sec"] <= max_age_sec
    return out


def resolve_ack_target(session: dict, explicit: str = "") -> dict:
    """确定秒回出站目标：显式参数 > 消息内容里的 ID > session store 反查。"""
    if explicit:
        return {"target": explicit, "source": "explicit"}
    if session.get("targets"):
        return {"target": session["targets"][0], "source": "message_content"}
    entry = session_store_entry(session.get("agent", ""), session.get("session_id", ""))
    return {"target": normalize_target(entry.get("to", "")), "source": "session_store",
            "session_key": entry.get("session_key", ""), "chat_type": entry.get("chat_type", ""),
            "is_subagent": entry.get("is_subagent", False)}


# ------------------------------------------------------------------ ack（秒回）


def ack_templates(eta_min: int) -> list:
    """秒回文案白名单模板。

    硬约束：文案只由固定模板生成，**不拼接任何用户内容 / 业务内容**；
    因此天然不含价格、承诺、对外口径、内部成本。措辞只做「收到 / 处理 / 预计 / 完成后回」。
    """
    return [
        "收到，正在处理，预计 %d 分钟内完成，完成后回你结果。" % eta_min,
        "收到，处理中，预计 %d 分钟完成，完成后回。" % eta_min,
        "收到，处理中，预计 %d 分钟，完成后回。" % eta_min,
    ]


def build_ack_text(eta_min: int, max_chars: int = 40) -> str:
    """生成秒回文案：≤max_chars 且必须含四要素；不合规则返回空串（**宁可不发**）。"""
    for text in ack_templates(eta_min):
        if len(text) <= max_chars and all(el in text for el in ACK_ELEMENTS):
            return text
    # 兜底：模板已全部超长 / 缺要素 → 不生成文案（调用方据此拒绝发送）
    return ""


def ack_text_is_safe(text: str, eta_min: int = 10, max_chars: int = 40) -> tuple:
    """秒回文案安全闸：≤字数上限 + 含四要素 + 命中白名单模板 + 不含禁含词。

    返回 (ok: bool, reason: str)。任何一条不满足 → 不许发送。
    """
    if not text:
        return False, "空文案"
    if len(text) > max_chars:
        return False, "字数超限 %d>%d" % (len(text), max_chars)
    miss = [el for el in ACK_ELEMENTS if el not in text]
    if miss:
        return False, "缺要素 %s" % ",".join(miss)
    if text not in ack_templates(eta_min):
        return False, "不在白名单模板内"
    bad = [w for w in ACK_FORBIDDEN if w in text]
    if bad:
        return False, "命中禁含词 %s" % ",".join(bad)
    return True, "ok"


def ack_fingerprint(session_id: str, text: str) -> str:
    return sha1("%s|%s" % (session_id, text))


ALLOWED_EXTERNAL_CMD = "openclaw"


def run_openclaw(cmd, timeout: int = 60):
    """执行外部命令的唯一入口：只允许本机 OpenClaw CLI（argv[0] 白名单）。"""
    if not cmd or cmd[0] != ALLOWED_EXTERNAL_CMD:
        return 126, "", "拒绝执行非白名单外部命令：%s" % (cmd[0] if cmd else "<empty>")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout after %ss" % timeout
    except OSError as exc:
        return 127, "", str(exc)


def resolve_target(target: str, channel: str, runner=None) -> dict:
    """校验出站目标是否可解析（只读校验，**不发送**）。

    两级校验（缺一不可）：
      ① 首选 `openclaw channels resolve --channel <ch> --kind auto --json <target>`
      ② 若该通道不支持 resolve（本机 feishu 实测：rc=1「Channel feishu does not support resolve」），
         退化为 `openclaw message send --dry-run --json` 干跑：干跑成功且回显 payload.to
         即视为目标可解析（干跑不投递任何消息）。
    """
    runner = runner or run_openclaw
    cmd = ["openclaw", "channels", "resolve", "--channel", channel, "--kind", "auto", "--json", target]
    rc, out, err = runner(cmd, timeout=45)
    if rc == 0 and bool((out or "").strip()):
        return {"cmd": " ".join(cmd), "rc": rc, "stdout": clip(out, 800), "stderr": clip(err, 300),
                "resolved": True, "method": "channels_resolve"}
    # 降级：干跑校验目标
    dry_cmd = ["openclaw", "message", "send", "--channel", channel, "--target", target,
               "--message", "ping", "--dry-run", "--json"]
    rc2, out2, err2 = runner(dry_cmd, timeout=60)
    resolved = False
    try:
        payload = json.loads((out2 or "").strip() or "{}")
        resolved = bool(payload.get("payload", {}).get("to")) and rc2 == 0
    except (ValueError, AttributeError):
        resolved = False
    return {"cmd": " ".join(cmd), "rc": rc, "stdout": clip(out, 800), "stderr": clip(err, 300),
            "resolved": resolved, "method": "dry_run_probe",
            "fallback_cmd": " ".join(dry_cmd), "fallback_rc": rc2,
            "fallback_stdout": clip(out2, 400), "fallback_stderr": clip(err2, 300)}


def send_ack_text(text: str, target: str, channel: str, runner=None, dry_run: bool = False) -> dict:
    """出站 ack：复用 openclaw message send（默认关闭；调用方已校验开关）。"""
    runner = runner or run_openclaw
    cmd = ["openclaw", "message", "send", "--channel", channel, "--target", target,
           "--message", text, "--json"]
    if dry_run:
        cmd.append("--dry-run")
    rc, out, err = runner(cmd, timeout=60)
    return {"cmd": " ".join(cmd), "rc": rc, "stdout": clip(out, 1200), "stderr": clip(err, 400),
            "sent": rc == 0 and not dry_run}


def _ack_auto(args, conf: dict, paths: dict, sessions: list, now: float) -> int:
    """自动秒回：批量处理「探针判定 WAITING_REPLY / BUSY_LONG 且用户最后一条消息未被回复」的私聊会话。

    硬安全约束（缺一不可，全部在本函数内实现并在自测中校验）：
      ① 双闸：配置 FASTPATH_ACK_SEND=true **且** 命令行显式 --send（外加自动化总闸 FASTPATH_ACK_AUTOSEND）
      ② 同会话冷却 FASTPATH_ACK_COOLDOWN_SEC 内不重复发
      ③ 文案 ≤ FASTPATH_ACK_MAX_CHARS 且含四要素（收到/处理/预计/完成后回）+ 禁含词闸
      ④ 目标必须能解析（channels resolve，不支持时退化为 dry-run 干跑校验）
      ⑤ 外部进程只允许 openclaw（run_openclaw argv 白名单，静态自检强制）
      ⑥ 发送失败只记流水、不抛栈，退出码非 0
      ⑦ 文案只含中性信息（白名单模板 + 禁含词表）
    """
    cooldown = _int(conf, "FASTPATH_ACK_COOLDOWN_SEC", 300)
    channel = args.channel or conf.get("FASTPATH_CHANNEL", "feishu")
    eta = args.eta_min if args.eta_min else _int(conf, "FASTPATH_ACK_ETA_MIN", 10)
    max_chars = _int(conf, "FASTPATH_ACK_MAX_CHARS", 40)
    text = build_ack_text(eta, max_chars)
    safe, safe_reason = ack_text_is_safe(text, eta, max_chars)
    send_enabled = _bool(conf, "FASTPATH_ACK_SEND", False)
    autosend_enabled = _bool(conf, "FASTPATH_ACK_AUTOSEND", True)
    limit = args.max_per_cycle if args.max_per_cycle else _int(conf, "FASTPATH_ACK_MAX_PER_CYCLE", 3)

    cands = []
    for s in sessions:
        if s["state"] not in ("WAITING_REPLY", "BUSY_LONG"):
            continue
        if not s.get("pending_user"):
            continue
        if s.get("group"):
            continue
        if s.get("is_fastpath"):
            # fastpath 自己派出来的会话：它的「用户消息」是 cron 触发，不是真人消息
            # → 不发秒回（否则会给无关真人发「收到，正在处理」）
            continue
        cands.append(s)
    cands.sort(key=lambda x: (x.get("wait_age_sec") or 0), reverse=True)
    cands = cands[:limit]

    st = load_state(paths)
    results = []
    sent_count = 0
    failed_count = 0

    for s in cands:
        sid = s["session_id"]
        tgt = resolve_ack_target(s, args.target)
        target = tgt["target"]
        row = {
            "session_id": sid, "agent": s["agent"], "state": s["state"], "reason": s["reason"],
            "channel": channel, "target": target, "target_source": tgt.get("source", ""),
            "text": text, "chars": len(text), "wait_age_sec": s.get("wait_age_sec"),
        }
        if tgt.get("is_subagent"):
            row["action"] = "跳过：子会话（不对子会话发秒回）"
            results.append(row)
            continue
        lock = session_locked(s.get("file", ""), _int(conf, "FASTPATH_LANE_LIMIT_SEC", 1800))
        if lock.get("locked"):
            # 正在跑的回合 → 不打断（OpenClaw 会话写锁；发过去必然超时失败）
            row["action"] = "跳过：会话正在执行中（写锁占用，pid=%s，%ds 前起）→ 等真实回复" % (
                lock.get("pid"), lock.get("age_sec"))
            row["lock"] = lock
            results.append(row)
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "ack_skipped", "session_id": sid,
                "reason": "session_locked", "lock": lock,
            })
            continue
        if not target:
            row["action"] = "跳过：无法确定出站目标"
            results.append(row)
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "ack_skipped", "session_id": sid,
                "reason": "no_target",
            })
            continue
        last = st["ack"]["last"].get(sid)
        if last and (now - float(last.get("ts", 0))) < cooldown:
            row["action"] = "跳过：冷却中（同会话 %ds 内只发一次）" % cooldown
            row["last_ack_ts"] = last.get("ts")
            results.append(row)
            continue
        if not safe:
            row["action"] = "拒绝发送：秒回文案不合规（%s）" % safe_reason
            results.append(row)
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "ack_rejected", "session_id": sid,
                "reason": safe_reason, "text": text,
            })
            continue
        if not args.send:
            # 双闸未开 → 只落盘，不发送（dry-run 则什么都不写）
            row["action"] = ("dry-run：未写盘、未发送" if args.dry_run
                             else "已落盘待发队列（未发送：需 --send 且 FASTPATH_ACK_SEND=true）")
            results.append(row)
            if args.dry_run:
                continue
            append_ndjson(paths["queue"], {
                "ts": now_iso(now), "session_id": sid, "channel": channel, "target": target,
                "text": text, "fingerprint": ack_fingerprint(sid, text), "status": "queued",
                "state": s["state"], "reason": s["reason"],
            })
            st["ack"]["last"][sid] = {"ts": now, "fingerprint": ack_fingerprint(sid, text)}
            continue
        if not send_enabled:
            row["action"] = "拒绝发送：FASTPATH_ACK_SEND=false（双闸未齐）"
            results.append(row)
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "ack_rejected", "session_id": sid,
                "reason": "FASTPATH_ACK_SEND=false",
            })
            continue
        if not autosend_enabled:
            row["action"] = "拒绝发送：FASTPATH_ACK_AUTOSEND=false（自动化总闸关闭）"
            results.append(row)
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "ack_rejected", "session_id": sid,
                "reason": "FASTPATH_ACK_AUTOSEND=false",
            })
            continue
        # ④ 目标可解析校验
        resolution = {"resolved": False, "rc": -1, "stdout": "", "stderr": "", "cmd": ""}
        try:
            resolution = resolve_target(target, channel)
        except Exception as exc:  # 失败只记流水，不抛栈
            resolution = {"resolved": False, "rc": -1, "stdout": "",
                          "stderr": "%s: %s" % (type(exc).__name__, exc), "cmd": ""}
        row["resolve"] = resolution
        if not resolution.get("resolved"):
            row["action"] = "发送失败：目标不可解析（已记流水）"
            results.append(row)
            failed_count += 1
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "ack_send_failed", "session_id": sid,
                "target": target, "channel": channel, "stage": "resolve",
                "rc": resolution.get("rc"), "stderr": resolution.get("stderr"),
            })
            continue
        result = {"sent": False, "rc": -1, "stdout": "", "stderr": "", "cmd": ""}
        try:
            result = send_ack_text(text, target, channel)
        except Exception as exc:  # 失败只记流水，不抛栈
            result = {"sent": False, "rc": -1, "stdout": "",
                      "stderr": "%s: %s" % (type(exc).__name__, exc), "cmd": ""}
        row["send"] = result
        row["action"] = "已发送" if result["sent"] else "发送失败（已记流水）"
        if result["sent"]:
            sent_count += 1
        else:
            failed_count += 1
        append_ndjson(paths["queue"], {
            "ts": now_iso(now), "session_id": sid, "channel": channel, "target": target,
            "text": text, "fingerprint": ack_fingerprint(sid, text),
            "status": "sent" if result["sent"] else "failed",
            "rc": result["rc"], "stdout": result["stdout"], "stderr": result["stderr"],
        })
        append_ndjson(paths["ledger"], {
            "ts": now_iso(now), "event": "ack_sent" if result["sent"] else "ack_send_failed",
            "session_id": sid, "target": target, "channel": channel,
            "rc": result["rc"], "stdout": result["stdout"], "stderr": result["stderr"],
        })
        st["ack"]["last"][sid] = {"ts": now, "fingerprint": ack_fingerprint(sid, text)}
        results.append(row)

    if not args.dry_run:
        save_state(st, paths)
    out = {
        "ts": now_iso(now), "mode": "auto", "candidates": len(cands),
        "sent": sent_count, "failed": failed_count,
        "gates": {"fastpath_ack_send": send_enabled, "fastpath_ack_autosend": autosend_enabled,
                  "explicit_send": bool(args.send), "text_safe": safe, "text_reason": safe_reason,
                  "cooldown_sec": cooldown, "max_chars": max_chars},
        "results": results,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if failed_count:
        return 4
    if args.send and not send_enabled:
        return 3
    return 0


def cmd_ack(args) -> int:
    conf = CONF
    paths = _paths(conf)
    now = args.now if args.now is not None else now_ts()
    if not _bool(conf, "FASTPATH_ENABLED", True):
        print("[fastpath] FASTPATH_ENABLED=false，已跳过（未写盘）")
        return 0

    sessions = probe_sessions(conf=conf, now=now, agents_root=args.agents_root)
    if args.auto:
        return _ack_auto(args, conf, paths, sessions, now)
    target_session = args.session
    chosen = None
    if target_session:
        for s in sessions:
            if s["session_id"] == target_session or s["session_id"].startswith(target_session):
                chosen = s
                break
        if chosen is None:
            print("[fastpath] 找不到会话：%s（可用 fastpath probe --json 查看）" % target_session)
            return 2
    else:
        cands = [s for s in sessions if s["need_ack"] and not s["group"]]
        if not cands:
            print("[fastpath] 当前无「待回且超阈值」的私聊会话，无需秒回（未写盘）")
            return 0
        chosen = cands[0]

    eta = args.eta_min if args.eta_min else _int(conf, "FASTPATH_ACK_ETA_MIN", 10)
    max_chars = _int(conf, "FASTPATH_ACK_MAX_CHARS", 40)
    text = build_ack_text(eta, max_chars)
    safe, safe_reason = ack_text_is_safe(text, eta, max_chars)
    fingerprint = ack_fingerprint(chosen["session_id"], text)
    cooldown = _int(conf, "FASTPATH_ACK_COOLDOWN_SEC", 300)
    channel = args.channel or conf.get("FASTPATH_CHANNEL", "feishu")
    tgt = resolve_ack_target(chosen, args.target)
    target = tgt["target"]

    st = load_state(paths)
    last = st["ack"]["last"].get(chosen["session_id"])
    cooled = bool(last and (now - float(last.get("ts", 0))) < cooldown)

    plan = {
        "session_id": chosen["session_id"],
        "agent": chosen["agent"],
        "state": chosen["state"],
        "reason": chosen["reason"],
        "channel": channel,
        "target": target,
        "text": text,
        "chars": len(text),
        "max_chars": max_chars,
        "elements_ok": all(el in text for el in ACK_ELEMENTS),
        "fingerprint": fingerprint,
        "cooldown_sec": cooldown,
        "cooldown_hit": cooled,
        "text_safe": safe,
        "text_safe_reason": safe_reason,
        "target_source": tgt.get("source", ""),
        "evidence": chosen["evidence"],
    }

    if args.dry_run:
        plan["action"] = "dry-run：未写盘、未发送"
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if not safe:
        plan["action"] = "拒绝发送：秒回文案不合规（%s）" % safe_reason
        append_ndjson(paths["ledger"], {
            "ts": now_iso(now), "event": "ack_rejected", "session_id": chosen["session_id"],
            "reason": safe_reason, "text": text,
        })
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 3

    if args.send and not _bool(conf, "FASTPATH_ACK_SEND", False):
        plan["action"] = "拒绝发送：FASTPATH_ACK_SEND=false（未写盘）"
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 3

    if cooled:
        plan["action"] = "跳过：冷却中（同会话 %ds 内只发一次）" % cooldown
        plan["last_ack_ts"] = last.get("ts")
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    lock = session_locked(chosen.get("file", ""), _int(conf, "FASTPATH_LANE_LIMIT_SEC", 1800))
    plan["lock"] = lock
    if lock.get("locked"):
        plan["action"] = "跳过：会话正在执行中（写锁占用，pid=%s，%ds 前起）→ 等真实回复" % (
            lock.get("pid"), lock.get("age_sec"))
        append_ndjson(paths["ledger"], {
            "ts": now_iso(now), "event": "ack_skipped", "session_id": chosen["session_id"],
            "reason": "session_locked", "lock": lock,
        })
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if args.send:
        if not target:
            plan["action"] = "拒绝发送：未能确定目标（缺 --target，且会话内无可解析 ID）"
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 3
        resolution = {"resolved": False, "rc": -1, "stdout": "", "stderr": "", "cmd": ""}
        try:
            resolution = resolve_target(target, channel)
        except Exception as exc:  # 失败只记流水，不抛栈
            resolution = {"resolved": False, "rc": -1, "stdout": "",
                          "stderr": "%s: %s" % (type(exc).__name__, exc), "cmd": ""}
        plan["resolve"] = resolution
        if not resolution["resolved"]:
            plan["action"] = "发送失败：目标不可解析（已记流水）"
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "ack_send_failed", "session_id": chosen["session_id"],
                "target": target, "channel": channel, "stage": "resolve",
                "rc": resolution["rc"], "stderr": resolution["stderr"],
            })
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 4
        result = {"sent": False, "rc": -1, "stdout": "", "stderr": "", "cmd": ""}
        try:
            result = send_ack_text(text, target, channel)
        except Exception as exc:  # 失败只记流水，不抛栈
            result = {"sent": False, "rc": -1, "stdout": "",
                      "stderr": "%s: %s" % (type(exc).__name__, exc), "cmd": ""}
        plan["send"] = result
        plan["action"] = "已发送" if result["sent"] else "发送失败（已记流水）"
        entry = {"ts": now_iso(now), "session_id": chosen["session_id"], "channel": channel,
                 "target": target, "text": text, "fingerprint": fingerprint,
                 "status": "sent" if result["sent"] else "failed",
                 "rc": result["rc"], "stdout": result["stdout"], "stderr": result["stderr"]}
        append_ndjson(paths["queue"], entry)
        append_ndjson(paths["ledger"], {
            "ts": now_iso(now), "event": "ack_sent" if result["sent"] else "ack_send_failed",
            "session_id": chosen["session_id"], "target": target, "channel": channel,
            "rc": result["rc"], "stdout": result["stdout"], "stderr": result["stderr"],
        })
        st["ack"]["last"][chosen["session_id"]] = {"ts": now, "fingerprint": fingerprint}
        save_state(st, paths)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0 if result["sent"] else 4

    # 默认：只落盘到 ack_queue.jsonl，不发送
    entry = {"ts": now_iso(now), "session_id": chosen["session_id"], "channel": channel,
             "target": target, "text": text, "fingerprint": fingerprint, "status": "queued",
             "state": chosen["state"], "reason": chosen["reason"]}
    append_ndjson(paths["queue"], entry)
    st["ack"]["last"][chosen["session_id"]] = {"ts": now, "fingerprint": fingerprint}
    save_state(st, paths)
    append_ndjson(paths["ledger"], {
        "ts": now_iso(now), "event": "ack_queued", "session_id": chosen["session_id"],
        "target": target, "channel": channel, "fingerprint": fingerprint, "chars": len(text),
    })
    plan["action"] = "已落盘待发队列（未发送；需 --send 且 FASTPATH_ACK_SEND=true 才真发）"
    plan["queue_path"] = paths["queue"]
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


# ------------------------------------------------------------------ route（长活外迁）


def build_route_plan(session: dict, conf: dict, now: float) -> dict:
    timeout = min(_int(conf, "FASTPATH_SUBAGENT_TIMEOUT_SEC", 1500), 1500)
    art_dir = conf.get("FASTPATH_ARTIFACT_DIR", os.path.join(HOME, ".openclaw", "workspace", "out", "fastpath"))
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d_%H%M%S")
    art = os.path.join(art_dir, session["session_id"], "%s.md" % stamp)
    return {
        "session_id": session["session_id"],
        "agent": session["agent"],
        "trigger": session["state"],
        "reason": session["reason"],
        "plan": {
            "action": "spawn_isolated_subagent",
            "context": "isolated",
            "lightContext": True,
            "timeoutSeconds": timeout,
            "runTimeoutSeconds": timeout,
            "artifact_path": art,
            "main_session_reply": "只回摘要 + 产物路径，不在主会话内跑长活",
            "parallel_hint": "同时在飞长活建议 ≤ %d 个" % _int(conf, "FASTPATH_MAX_PARALLEL_HINT", 3),
        },
        "note": "本模块只出方案，绝不派生子会话；实际派发由 dispatch 阶段执行",
        "evidence": session["evidence"],
    }


def dispatch_id_for(session: dict) -> str:
    """派发单号：同一「请求回合」内保持稳定（用户新消息 → 新单号 → 允许再次外迁）。"""
    episode = int(session.get("last_user_ts") or 0)
    return sha1("%s|%s" % (session.get("session_id", ""), episode))


def session_is_fastpath(session_id: str, agent: str = "main", agents_root: str = None) -> bool:
    """判断某会话**本身**是不是 fastpath 外迁派出来的子会话。

    判据：它的 transcript 首条用户消息里带 fastpath 自触发文案。
    只读头部 64KB（标记在第一条用户消息里），不整文件扫描。
    """
    if not session_id:
        return False
    root = agents_root or DEFAULT_AGENTS_ROOT
    path = os.path.join(root, agent or "main", "sessions", "%s.jsonl" % session_id)
    try:
        with open(path, "rb") as fh:
            head = fh.read(64 * 1024)
    except OSError:
        return False
    text = head.decode("utf-8", "replace")
    return FASTPATH_MARKER in text or bool(FASTPATH_CRON_NAME_RE.search(text))


def build_dispatch_task(plan: dict, conf: dict) -> str:
    """生成外迁子会话的任务文案（给 isolated 子会话用）。"""
    p = plan["plan"]
    return (
        "【STA-100 fastpath 长活外迁】\n"
        "原会话：%s（agent=%s）\n"
        "触发：%s —— %s\n"
        "执行要求：\n"
        "1) 这是独立隔离会话（context=isolated、lightContext=true），请在 %d 秒内完成。\n"
        "2) 完成后把产物（摘要 + 关键输出）写入：%s\n"
        "3) 最后只回一段摘要 + 产物路径；不要在主会话跑长活。\n"
        "4) 禁 fork、禁嵌套派生子会话。\n"
        "5) 禁对外发送价格 / 承诺 / 对外口径 / 内部成本信息。"
        % (plan["session_id"], plan["agent"], plan["trigger"], plan["reason"],
           int(p["timeoutSeconds"]), p["artifact_path"])
    )


def read_dispatch_queue(path: str) -> list:
    """读派发队列（追加式，同一 dispatch_id 以最后一条为准）。"""
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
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
    latest = {}
    for row in rows:
        did = row.get("dispatch_id")
        if not did:
            continue
        latest[did] = row
    return list(latest.values())


def cmd_route(args) -> int:
    conf = CONF
    paths = _paths(conf)
    now = args.now if args.now is not None else now_ts()
    sessions = probe_sessions(conf=conf, now=now, agents_root=args.agents_root)
    candidates = [s for s in sessions if s["state"] in ("BUSY_LONG", "WAITING_REPLY")]
    if args.session:
        candidates = [s for s in candidates if s["session_id"].startswith(args.session)]
    # 环路熔断（2026-12-09）：fastpath 自己派出来的会话不再二次外迁。
    # 否则「子会话跑挂 → 探针判 WAITING_REPLY → 再派一个子会话」会无限自我放大。
    allow_self = _bool(conf, "FASTPATH_DISPATCH_FASTPATH_SESSIONS", False)
    skipped_self = [s for s in candidates if s.get("is_fastpath") and not allow_self]
    targets = [s for s in candidates if not (s.get("is_fastpath") and not allow_self)]
    plans = [build_route_plan(s, conf, now) for s in targets]
    result = {"ts": now_iso(now), "count": len(plans), "plans": plans}
    if skipped_self:
        result["skipped_fastpath_self"] = [
            {"session_id": s["session_id"], "state": s["state"], "reason": s["reason"]}
            for s in skipped_self]
        append_ndjson(paths["ledger"], {
            "ts": now_iso(now), "event": "dispatch_skipped_fastpath_self",
            "count": len(skipped_self),
            "session_ids": [s["session_id"] for s in skipped_self],
            "reason": "fastpath 自身会话（自我放大环路）→ 不再二次外迁",
        })
        if not args.json:
            print("[fastpath] 跳过 %d 个 fastpath 自身会话（防自我放大环路）" % len(skipped_self))
    if args.dispatch:
        result["dispatch"] = _enqueue_dispatch(plans, conf, paths, now, args)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("[fastpath] 长活外迁方案 %d 条" % len(plans))
        for p in plans:
            pl = p["plan"]
            print("  - %s [%s] %s" % (p["session_id"], p["trigger"], p["reason"]))
            print("      context=%s lightContext=%s timeout=%ss 产物=%s" % (
                pl["context"], pl["lightContext"], pl["timeoutSeconds"], pl["artifact_path"]))
        if args.dispatch:
            print("[fastpath] 派发队列：新增 %d 条（队列 %s）" % (
                result["dispatch"]["enqueued"], paths["dispatch_queue"]))
    return 0


def _enqueue_dispatch(plans: list, conf: dict, paths: dict, now: float, args) -> dict:
    """把外迁方案写入派发队列（去重：同一 dispatch_id 只入队一次）。"""
    existing = read_dispatch_queue(paths["dispatch_queue"])
    known = {r.get("dispatch_id") for r in existing}
    added = 0
    skipped = 0
    for plan in plans:
        did = dispatch_id_for(plan)
        if did in known:
            skipped += 1
            continue
        row = {
            "dispatch_id": did,
            "ts": now_iso(now),
            "session_id": plan["session_id"],
            "agent": plan["agent"],
            "trigger": plan["trigger"],
            "reason": plan["reason"],
            "status": "pending",
            "plan": plan["plan"],
            "task": build_dispatch_task(plan, conf),
            "evidence": plan["evidence"],
        }
        append_ndjson(paths["dispatch_queue"], row)
        known.add(did)
        added += 1
    append_ndjson(paths["ledger"], {
        "ts": now_iso(now), "event": "dispatch_enqueued", "added": added, "skipped": skipped,
        "queue": paths["dispatch_queue"],
    })
    return {"enqueued": added, "skipped": skipped, "queue": paths["dispatch_queue"],
            "total": len(known)}


def _claim_dispatch(paths: dict, did: str, now: float, ttl: int) -> bool:
    """原子占位（O_CREAT|O_EXCL）：同一 dispatch_id 同时只允许一个消费者物化。"""
    try:
        os.makedirs(paths["claims_dir"], exist_ok=True)
    except OSError:
        return False
    path = os.path.join(paths["claims_dir"], "%s.claim" % did)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.write(fd, ("%s\n" % now_iso(now)).encode("utf-8"))
        os.close(fd)
        return True
    except FileExistsError:
        try:
            age = now - os.path.getmtime(path)
        except OSError:
            age = 0
        if age < ttl:
            return False
        # 过期占位（上次消费方挂了）→ 接管
        try:
            os.unlink(path)
        except OSError:
            pass
        return _claim_dispatch(paths, did, now, ttl)
    except OSError:
        return False


def _release_dispatch_claim(paths: dict, did: str) -> None:
    try:
        os.unlink(os.path.join(paths["claims_dir"], "%s.claim" % did))
    except OSError:
        pass


def materialize_dispatch(item: dict, conf: dict, runner=None) -> dict:
    """把派发条目物化成**真实的 isolated 子会话**。

    机制（本机 OpenClaw 实测可用）：`openclaw cron add --session isolated --light-context`
    → 调度器在一个全新隔离会话里跑一次 agent turn（context=isolated、lightContext=true、
    超时 = FASTPATH_SUBAGENT_TIMEOUT_SEC=1500）。本函数**不**派生嵌套子会话、**不**用 fork。
    """
    runner = runner or run_openclaw
    timeout = min(_int(conf, "FASTPATH_SUBAGENT_TIMEOUT_SEC", 1500), 1500)
    p = item.get("plan") or {}
    name = "sta100-fastpath-%s" % (item.get("session_id", "unknown")[:16])
    cmd = ["openclaw", "cron", "add",
           "--name", name,
           "--session", "isolated",
           "--light-context",
           "--timeout-seconds", str(timeout),
           "--at", "%ds" % _int(conf, "FASTPATH_DISPATCH_DELAY_SEC", 20),
           "--message", item.get("task", ""),
           "--delete-after-run",
           "--no-deliver",
           "--json"]
    # 配额接力：若排班声明了备选模型，则**按排班**给本次外迁用备选（不改全局模型配置）
    relay = read_json(_paths(conf)["state"], {}) or {}
    relay_model = ((relay.get("quota") or {}).get("relay_model") or "").strip()
    if relay_model:
        cmd += ["--model", relay_model]
    rc, out, err = runner(cmd, timeout=90)
    return {"cmd": " ".join(cmd), "rc": rc, "stdout": clip(out, 1200), "stderr": clip(err, 400),
            "materialized": rc == 0}


def cmd_dispatch(args) -> int:
    """派发队列消费器：把队列条目物化成真实 isolated 子会话（零模型调用）。"""
    conf = CONF
    paths = _paths(conf)
    now = args.now if args.now is not None else now_ts()
    if not _bool(conf, "FASTPATH_ENABLED", True):
        print("[fastpath] FASTPATH_ENABLED=false，已跳过（未写盘）")
        return 0
    if not _bool(conf, "FASTPATH_DISPATCH_ENABLED", True):
        print("[fastpath] FASTPATH_DISPATCH_ENABLED=false，已跳过（未写盘）")
        return 0
    items = read_dispatch_queue(paths["dispatch_queue"])
    pending = [i for i in items if i.get("status") in ("pending", "failed")]
    if args.session:
        pending = [i for i in pending if str(i.get("session_id", "")).startswith(args.session)]
    limit = args.max_per_cycle if args.max_per_cycle else _int(conf, "FASTPATH_DISPATCH_MAX_PER_CYCLE", 2)
    ttl = _int(conf, "FASTPATH_DISPATCH_CLAIM_TTL_SEC", 900)
    max_attempts = _int(conf, "FASTPATH_DISPATCH_MAX_ATTEMPTS", 3)

    results = []
    ok_count = 0
    fail_count = 0
    allow_self = _bool(conf, "FASTPATH_DISPATCH_FASTPATH_SESSIONS", False)
    for item in pending[:limit]:
        did = item.get("dispatch_id", "")
        row = {"dispatch_id": did, "session_id": item.get("session_id"),
               "trigger": item.get("trigger"), "attempts": int(item.get("attempts", 0)) + 1}
        if not allow_self and session_is_fastpath(
                item.get("session_id", ""), item.get("agent", "main")):
            # 环路熔断：目标会话本身就是 fastpath 子会话 → 不再派发（否则无限自我放大）
            row["action"] = "跳过：目标会话本身是 fastpath 子会话（防自我放大环路）"
            results.append(row)
            append_ndjson(paths["dispatch_queue"], {
                "dispatch_id": did, "ts": now_iso(now), "status": "skipped_fastpath_self",
                "session_id": item.get("session_id"), "trigger": item.get("trigger"),
                "attempts": row["attempts"],
            })
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "dispatch_skipped_fastpath_self",
                "dispatch_id": did, "session_id": item.get("session_id"),
                "reason": "目标会话本身是 fastpath 子会话 → 不再二次外迁",
            })
            continue
        if not _claim_dispatch(paths, did, now, ttl):
            row["action"] = "跳过：已被其他消费者占位"
            results.append(row)
            continue
        if args.dry_run:
            row["action"] = "dry-run：未物化"
            row["would_materialize"] = True
            results.append(row)
            _release_dispatch_claim(paths, did)
            continue
        result = materialize_dispatch(item, conf)
        row["materialize"] = result
        if result["materialized"]:
            ok_count += 1
            row["action"] = "已物化为 isolated 子会话"
            append_ndjson(paths["dispatch_queue"], {
                "dispatch_id": did, "ts": now_iso(now), "status": "dispatched",
                "session_id": item.get("session_id"), "trigger": item.get("trigger"),
                "attempts": row["attempts"], "cron_cmd": result["cmd"],
                "cron_stdout": result["stdout"], "artifact_path": (item.get("plan") or {}).get("artifact_path"),
            })
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "dispatch_materialized", "dispatch_id": did,
                "session_id": item.get("session_id"), "cron_cmd": result["cmd"],
                "artifact_path": (item.get("plan") or {}).get("artifact_path"),
            })
        else:
            fail_count += 1
            row["action"] = "物化失败（已记流水）"
            append_ndjson(paths["dispatch_queue"], {
                "dispatch_id": did, "ts": now_iso(now), "status": "failed",
                "session_id": item.get("session_id"), "trigger": item.get("trigger"),
                "attempts": row["attempts"], "error": result["stderr"] or result["stdout"],
            })
            append_ndjson(paths["ledger"], {
                "ts": now_iso(now), "event": "dispatch_failed", "dispatch_id": did,
                "session_id": item.get("session_id"), "rc": result["rc"],
                "error": result["stderr"] or result["stdout"],
            })
            if row["attempts"] >= max_attempts:
                append_ndjson(paths["dispatch_queue"], {
                    "dispatch_id": did, "ts": now_iso(now), "status": "abandoned",
                    "session_id": item.get("session_id"), "attempts": row["attempts"],
                })
        _release_dispatch_claim(paths, did)
        results.append(row)

    out = {"ts": now_iso(now), "mode": "dispatch", "queue": paths["dispatch_queue"],
           "pending": len(pending), "materialized": ok_count, "failed": fail_count,
           "results": results}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("[fastpath] 派发队列：待处理 %d 条，已物化 %d 条，失败 %d 条（队列 %s）" % (
            len(pending), ok_count, fail_count, paths["dispatch_queue"]))
        for r in results:
            print("  - %s %s" % (r.get("dispatch_id", "")[:12], r.get("action", "")))
    return 0 if fail_count == 0 else 4


# ------------------------------------------------------------------ watchdog（加固）


def cmd_watchdog(args) -> int:
    conf = CONF
    paths = _paths(conf)
    now = args.now if args.now is not None else now_ts()
    if not _bool(conf, "FASTPATH_ENABLED", True):
        print("[fastpath] FASTPATH_ENABLED=false，已跳过（未写盘）")
        return 0

    lane_limit = _int(conf, "FASTPATH_LANE_LIMIT_SEC", 1800)
    warn_before = _int(conf, "FASTPATH_WARN_BEFORE_SEC", 300)
    fails_limit = _int(conf, "FASTPATH_LANE_TIMEOUT_FAILS", 2)
    circuit_fails = _int(conf, "FASTPATH_CIRCUIT_FAILS", 2)

    sessions = probe_sessions(conf=conf, now=now, agents_root=args.agents_root)
    st = load_state(paths)
    warnings = []
    degraded = []
    breaker = None

    for s in sessions:
        sid = s["session_id"]
        run_age = s["run_age_sec"]
        # ① 撞上限前预警
        if s["inflight"] and run_age is not None and run_age >= lane_limit - warn_before:
            warnings.append({
                "session_id": sid, "kind": "lane_warn",
                "detail": "在飞 %ds，距上限 %ds 仅剩 %ds" % (run_age, lane_limit, lane_limit - run_age),
                "evidence": s["evidence"],
            })
        # ② 连续 lane 超时 → 降级（按「不同事件行」计次，重复跑不会虚增）
        lane_hits = [h for h in _session_lane_hits(s, conf)]
        hit_ids = sorted({int(h.get("line", 0)) for h in lane_hits})
        streak = len(hit_ids)
        is_degraded = streak >= fails_limit
        if lane_hits:
            st["sessions"].setdefault(sid, {})["lane_timeout_streak"] = streak
            st["sessions"][sid]["lane_hit_lines"] = hit_ids
        if is_degraded:
            degraded.append({
                "session_id": sid, "streak": streak,
                "detail": "连续 lane 超时 %d 次 ≥ FASTPATH_LANE_TIMEOUT_FAILS=%d，该会话后续长活只允许外迁" % (
                    streak, fails_limit),
                "evidence": s["evidence"],
            })
        st["sessions"].setdefault(sid, {})["state"] = s["state"]
        st["sessions"][sid]["last_seen"] = now

    # ③ 熔断：同一判据连续 N 次无新增结论 → 停手，只记流水不上报
    #    结论指纹只取「判据类型 + 会话」，不取随时间变化的数值，避免指纹一直在变而永远不熔断
    criteria = st["watchdog"]["criteria"]
    seen_criteria = set()
    for kind, items in (("lane_warn", warnings), ("degrade", degraded)):
        for item in items:
            crit = "%s:%s" % (kind, item["session_id"])
            conclusion = sha1("%s|%s" % (kind, item["session_id"]))
            seen_criteria.add(crit)
            rec = criteria.get(crit, {})
            if rec.get("conclusion") == conclusion:
                rec = {"count": int(rec.get("count", 1)) + 1, "conclusion": conclusion, "last_ts": now}
            else:
                rec = {"count": 1, "conclusion": conclusion, "last_ts": now}
            criteria[crit] = rec
            if rec["count"] >= circuit_fails:
                breaker = breaker or {
                    "criterion": crit, "count": rec["count"],
                    "detail": "同一判据连续 %d 次无新增结论 → 已熔断：只记流水，不再上报" % rec["count"]}
                item["suppressed_by_breaker"] = True
    # 只保留本轮出现的判据（连续性判定：判据消失后再出现则重新计数）
    st["watchdog"]["criteria"] = {k: v for k, v in criteria.items() if k in seen_criteria}

    reported = [w for w in warnings if not w.get("suppressed_by_breaker")]
    reported_deg = [d for d in degraded if not d.get("suppressed_by_breaker")]

    if args.dry_run:
        print(json.dumps({"ts": now_iso(now), "dry_run": True, "warnings": reported,
                          "degraded": reported_deg, "breaker": breaker},
                         ensure_ascii=False, indent=2))
        return 0

    st["watchdog"]["breaker"] = breaker
    save_state(st, paths)
    append_ndjson(paths["ledger"], {
        "ts": now_iso(now), "event": "watchdog_run",
        "warnings": len(reported), "degraded": len(reported_deg),
        "breaker": breaker["criterion"] if breaker else None,
        "suppressed": len(warnings) - len(reported),
    })
    print("[fastpath] watchdog：预警 %d 条 / 降级 %d 条 / 熔断 %s" % (
        len(reported), len(reported_deg), breaker["criterion"] if breaker else "无"))
    for w in reported:
        print("  ! %s %s" % (w["session_id"], w["detail"]))
    for d in reported_deg:
        print("  ↓ %s %s" % (d["session_id"], d["detail"]))
    if breaker:
        print("  ⛔ %s" % breaker["detail"])
    return 0


def _session_lane_hits(session: dict, conf: dict) -> list:
    """统计会话近期的 lane 超时特征次数（从证据与 transcript 命中里取）。"""
    hits = []
    rec = session.get("stall_hits") or []
    for h in rec:
        if "lane" in h.get("sig", "").lower() or "timed out" in h.get("sig", "").lower():
            hits.append(h)
    return hits


# ------------------------------------------------------------------ status


def cmd_status(args) -> int:
    conf = CONF
    paths = _paths(conf)
    now = args.now if args.now is not None else now_ts()
    sessions = probe_sessions(conf=conf, now=now, agents_root=args.agents_root)
    counts = {}
    for s in sessions:
        counts[s["state"]] = counts.get(s["state"], 0) + 1
    st = load_state(paths)
    queue = []
    try:
        with open(paths["queue"], encoding="utf-8") as fh:
            for line in fh:
                try:
                    queue.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    qcounts = {}
    for item in queue:
        qcounts[item.get("status", "?")] = qcounts.get(item.get("status", "?"), 0) + 1
    dispatch = read_dispatch_queue(paths["dispatch_queue"])
    dcounts = {}
    for item in dispatch:
        dcounts[item.get("status", "?")] = dcounts.get(item.get("status", "?"), 0) + 1
    result = {
        "ts": now_iso(now),
        "enabled": _bool(conf, "FASTPATH_ENABLED", True),
        "ack_send": _bool(conf, "FASTPATH_ACK_SEND", False),
        "ack_autosend": _bool(conf, "FASTPATH_ACK_AUTOSEND", True),
        "dispatch_enabled": _bool(conf, "FASTPATH_DISPATCH_ENABLED", True),
        "counts": counts,
        "sessions_total": len(sessions),
        "need_ack": [s["session_id"] for s in sessions if s["need_ack"]],
        "degraded": [sid for sid, v in st["sessions"].items() if v.get("lane_timeout_streak", 0) >= 2],
        "watchdog_breaker": st["watchdog"].get("breaker"),
        "ack_queue": {"path": paths["queue"], "counts": qcounts, "total": len(queue)},
        "dispatch_queue": {"path": paths["dispatch_queue"], "counts": dcounts, "total": len(dispatch)},
        "quota_relay": st.get("quota") or {},
        "ledger": paths["ledger"],
        "state": paths["state"],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("[fastpath] 状态（%s）" % result["ts"])
        print("  开关      : enabled=%s ack_send=%s ack_autosend=%s dispatch=%s" % (
            result["enabled"], result["ack_send"], result["ack_autosend"], result["dispatch_enabled"]))
        print("  会话分布  : %s（合计 %d）" % (
            " ".join("%s=%d" % (k, v) for k, v in sorted(counts.items())) or "无", len(sessions)))
        print("  待回需秒回: %s" % (", ".join(result["need_ack"]) or "无"))
        print("  降级会话  : %s" % (", ".join(result["degraded"]) or "无"))
        print("  熔断      : %s" % (result["watchdog_breaker"] or "无"))
        print("  ack 队列  : %s" % result["ack_queue"]["counts"])
        print("  派发队列  : %s" % result["dispatch_queue"]["counts"])
        if result["quota_relay"]:
            print("  配额接力  : %s" % json.dumps(result["quota_relay"], ensure_ascii=False))
    return 0


# ------------------------------------------------------------------ probe 输出


def cmd_probe(args) -> int:
    conf = CONF
    now = args.now if args.now is not None else now_ts()
    result = probe(conf=conf, now=now, agents_root=args.agents_root)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print("[fastpath] 探针 %s（窗口 %dh）" % (result["ts"], _int(conf, "FASTPATH_SCAN_WINDOW_HOURS", 12)))
    print("  分布: %s" % (" ".join("%s=%d" % (k, v) for k, v in sorted(result["counts"].items())) or "无"))
    for s in result["sessions"]:
        print("  - %s [%s] %s" % (s["session_id"][:12], s["state"], s["reason"]))
        for e in s["evidence"]:
            print("      证据 %s:%s %s=%s" % (e["file"], e["line"], e["field"], e["value"]))
    return 0


# ------------------------------------------------------------------ selfcheck（0 模型 / 0 网络）


# 禁用符号（字面量拆片拼装，避免自检命中自身定义）
FORBIDDEN_TOKENS = (
    ("ur" + "llib"), ("re" + "quests"), ("htt" + "px"), ("aio" + "http"),
    ("http" + ".client"), ("sock" + "et."), ("ftp" + "lib"), ("smtp" + "lib"),
    ("telnet" + "lib"), ("open" + "ai"), ("anthro" + "pic"), ("lite" + "llm"),
    ("oll" + "ama"), ("zhi" + "pu"), ("dashs" + "cope"), ("api" + "_key"),
    ("api" + "key"), ("api." + "deepseek"), ("api." + "minimax"),
    ("htt" + "p://"), ("http" + "s://"),
)

# 唯一允许出现外部进程调用的函数（自检按函数区间校验）
EXTERNAL_CALL_FN = "run_openclaw"
# 进程调用特征（拆片拼装，避免自检命中自身）
PROC_MARK = "subpro" + "cess."


def selfcheck(path: str = None) -> dict:
    """静态自检：模块内不得出现网络客户端 / 模型 SDK / URL 字面量；
    外部进程调用只允许本机 OpenClaw CLI。"""
    path = path or os.path.abspath(__file__)
    problems = []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        return {"ok": False, "problems": ["无法读取 %s：%s" % (path, exc)]}

    fn_start = fn_end = None
    for i, line in enumerate(lines, 1):
        if line.startswith("def %s(" % EXTERNAL_CALL_FN):
            fn_start = i
        elif fn_start and line.startswith("def ") and i > fn_start:
            fn_end = i
            break
    if fn_start is None:
        problems.append("找不到统一外部调用入口 %s()" % EXTERNAL_CALL_FN)

    for i, line in enumerate(lines, 1):
        code = line.strip()
        if not code or code.startswith("#"):
            continue
        low = code.lower()
        for tok in FORBIDDEN_TOKENS:
            if tok in low:
                problems.append("%s:%d 命中禁用符号 %s" % (path, i, tok))
                break
        if PROC_MARK in low:
            if fn_start is None or not (fn_start <= i < (fn_end or len(lines) + 1)):
                problems.append("%s:%d 外部进程调用不在 %s() 内" % (path, i, EXTERNAL_CALL_FN))
    return {"ok": not problems, "problems": problems, "scanned": path}


def cmd_selfcheck(args) -> int:
    res = selfcheck()
    print("[fastpath] selfcheck: %s" % ("PASS" if res["ok"] else "FAIL"))
    for p in res["problems"]:
        print("  - %s" % p)
    return 0 if res["ok"] else 3


# ------------------------------------------------------------------ CLI


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="fastpath",
                                 description="STA-100 Harness 加速回话 + 任务处理（零模型调用）")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("probe", help="会话/通道状态探针（只读）")
    p.add_argument("--agents-root", dest="agents_root", default=None)
    p.add_argument("--now", type=float, default=None, help="覆盖当前时间（epoch 秒，测试用）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("ack", help="生成秒回文案（默认只落盘不发送）")
    p.add_argument("--session", default=None, help="指定会话 id（缺省取第一个需秒回的私聊）")
    p.add_argument("--target", default=None, help="出站目标 id（缺省从会话内容/session store 解析）")
    p.add_argument("--channel", default=None, help="通道（默认取 FASTPATH_CHANNEL）")
    p.add_argument("--eta-min", dest="eta_min", type=int, default=None, help="预计完成分钟数")
    p.add_argument("--agents-root", dest="agents_root", default=None)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--dry-run", action="store_true", help="只打印，不写盘、不发送")
    p.add_argument("--send", action="store_true", help="真发（还需 FASTPATH_ACK_SEND=true）")
    p.add_argument("--auto", action="store_true", help="批量处理所有待回会话（WAITING_REPLY/BUSY_LONG）")
    p.add_argument("--max-per-cycle", dest="max_per_cycle", type=int, default=None,
                   help="单轮最多处理多少个会话")
    p.set_defaults(func=cmd_ack)

    p = sub.add_parser("route", help="长活外迁方案器（--dispatch 可写入派发队列）")
    p.add_argument("--session", default=None)
    p.add_argument("--agents-root", dest="agents_root", default=None)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--dispatch", action="store_true", help="把方案写入派发队列（不派发）")
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("dispatch", help="派发队列消费器（物化成真实 isolated 子会话）")
    p.add_argument("--session", default=None)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="只打印将派发的内容，不物化")
    p.add_argument("--max-per-cycle", dest="max_per_cycle", type=int, default=None)
    p.set_defaults(func=cmd_dispatch)

    p = sub.add_parser("watchdog", help="加固：预警 / 降级 / 熔断")
    p.add_argument("--agents-root", dest="agents_root", default=None)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_watchdog)

    p = sub.add_parser("status", help="汇总状态")
    p.add_argument("--agents-root", dest="agents_root", default=None)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("selfcheck", help="0 模型 / 0 网络 静态自检")
    p.set_defaults(func=cmd_selfcheck)
    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return 0
    try:
        return args.func(args)
    except Exception as exc:  # 永不抛栈到上层：失败只记流水
        try:
            paths = _paths()
            append_ndjson(paths["ledger"], {
                "ts": now_iso(), "event": "exception", "cmd": getattr(args, "cmd", ""),
                "error": "%s: %s" % (type(exc).__name__, exc),
            })
        except Exception:
            pass
        print("[fastpath] 执行失败（已记流水）：%s: %s" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
