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
  * **只出方案不代替动作**：route 只输出「长活外迁方案」，绝不自行派生子会话。
  * **证据先行**：每个状态判定都必须附证据行（文件路径 + 行号 + 关键字段），禁止只给结论。
  * **禁个人真实姓名**：文案与输出只称「公司 / 管理层」。

子命令：
  probe     会话 / 通道状态探针（IDLE / WAITING_REPLY / BUSY_LONG / STALLED）
  ack       生成秒回文案（≤N 字，含 收到 / 处理 / 预计 / 完成后回 四要素）
  route     长活外迁方案器（只出方案，不派生子会话）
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
    state_dir = os.environ.get("FASTPATH_STATE_DIR") or conf.get("FASTPATH_STATE_DIR") \
        or os.path.join(HOME, ".local", "state", "sta100-harness", "fastpath")
    return {
        "state_dir": state_dir,
        "state": os.path.join(state_dir, "state.json"),
        "ledger": os.path.join(state_dir, "fastpath.ndjson"),
        "queue": os.path.join(state_dir, "ack_queue.jsonl"),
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

# 秒回文案四要素（缺一不可）
ACK_ELEMENTS = ("收到", "处理", "预计", "完成后回")

TAIL_BYTES = 512 * 1024

UID_RE = re.compile(r"\b(ou_[0-9a-f]{16,}|oc_[0-9a-f]{16,})\b", re.I)
AT_RE = re.compile(r"<at\s+user_id=")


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


def summarize_transcript(path: str, now: float, stall_window: int) -> dict:
    """从会话 transcript 抽取判定所需特征。"""
    events, _ = read_recent_events(path)
    rec = {
        "file": path,
        "last_user_ts": 0.0,
        "last_user_line": 0,
        "last_assistant_ts": 0.0,
        "last_assistant_line": 0,
        "last_stop": "",
        "user_msgs": 0,
        "assistant_msgs": 0,
        "tool_errors": 0,
        "stall_hits": [],
        "group": False,
        "targets": [],
        "events": len(events),
    }
    seen_targets = set()
    for ev in events:
        role = ev["role"]
        ts = ev["ts"]
        in_window = bool(ts and ts >= now - stall_window)
        if role == "user":
            rec["user_msgs"] += 1
            if ts >= rec["last_user_ts"]:
                rec["last_user_ts"] = ts
                rec["last_user_line"] = ev["line"]
            if AT_RE.search(ev["raw"]):
                rec["group"] = True
            for m in UID_RE.finditer(ev["raw"]):
                tid = m.group(1)
                if tid not in seen_targets:
                    seen_targets.add(tid)
                    rec["targets"].append(tid)
            # 只有「用户明确报障」的文本才算卡死信号（防自我引用误判）
            if in_window:
                low = ev["raw"].lower()
                for sig in STALL_SIGNATURES:
                    if sig.lower() in low:
                        rec["stall_hits"].append({"line": ev["line"], "sig": sig, "role": role})
                        break
        elif role == "assistant":
            rec["assistant_msgs"] += 1
            if ts >= rec["last_assistant_ts"]:
                rec["last_assistant_ts"] = ts
                rec["last_assistant_line"] = ev["line"]
                rec["last_stop"] = ev["stop"]
            # 运行被中断（aborted / error）= 硬卡死信号（仅当它就是「最后一轮」才算）
        elif role == "toolResult":
            if '"isError":true' in ev["raw"].replace(" ", ""):
                rec["tool_errors"] += 1
    if rec["last_stop"] in ("aborted", "error") and rec["last_assistant_ts"] \
            and rec["last_assistant_ts"] >= now - stall_window:
        rec["stall_hits"].append({"line": rec["last_assistant_line"],
                                  "sig": "run_" + rec["last_stop"], "role": "assistant"})
    # assistant 之后是否还有 user（= 有待回消息）
    rec["pending_user"] = bool(
        rec["last_user_ts"] and
        (rec["last_assistant_ts"] == 0 or rec["last_user_ts"] > rec["last_assistant_ts"])
    )
    rec["inflight"] = rec["last_stop"] in INFLIGHT_STOPS
    stamps = [e["ts"] for e in events if e["ts"]]
    rec["first_ts"] = min(stamps) if stamps else 0.0
    rec["last_ts"] = max(stamps) if stamps else 0.0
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
    return {
        "session_id": rec.get("session_id", ""),
        "agent": rec.get("agent", ""),
        "file": rec["file"],
        "state": state,
        "reason": reason,
        "pending_user": rec["pending_user"],
        "inflight": rec["inflight"],
        "need_ack": need_ack,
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


# ------------------------------------------------------------------ ack（秒回）


def build_ack_text(eta_min: int, max_chars: int = 40) -> str:
    """生成秒回文案：≤max_chars，且必须含四要素（收到 / 处理 / 预计 / 完成后回）。"""
    templates = [
        "收到，正在处理，预计 %d 分钟内完成，完成后回你结果。" % eta_min,
        "收到，处理中，预计 %d 分钟完成，完成后回。" % eta_min,
        "收到，处理中，预计 %d 分钟，完成后回。" % eta_min,
        "收到，处理中，稍后回。" ,
    ]
    for text in templates:
        if len(text) <= max_chars and all(el in text for el in ACK_ELEMENTS):
            return text
    # 兜底：截断后仍须保留四要素（最短模板已含四要素）
    shortest = "收到，处理中，预计 %d 分钟，完成后回。" % eta_min
    return shortest[:max_chars] if len(shortest) > max_chars else shortest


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
    """用 openclaw channels resolve 校验目标是否可解析（只读校验，不发送）。"""
    runner = runner or run_openclaw
    cmd = ["openclaw", "channels", "resolve", "--channel", channel, "--kind", "auto", "--json", target]
    rc, out, err = runner(cmd, timeout=45)
    return {"cmd": " ".join(cmd), "rc": rc, "stdout": clip(out, 800), "stderr": clip(err, 300),
            "resolved": rc == 0 and bool(out.strip())}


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


def cmd_ack(args) -> int:
    conf = CONF
    paths = _paths(conf)
    now = args.now if args.now is not None else now_ts()
    if not _bool(conf, "FASTPATH_ENABLED", True):
        print("[fastpath] FASTPATH_ENABLED=false，已跳过（未写盘）")
        return 0

    sessions = probe_sessions(conf=conf, now=now, agents_root=args.agents_root)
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
    fingerprint = ack_fingerprint(chosen["session_id"], text)
    cooldown = _int(conf, "FASTPATH_ACK_COOLDOWN_SEC", 300)
    channel = args.channel or conf.get("FASTPATH_CHANNEL", "feishu")
    target = args.target or (chosen["targets"][0] if chosen["targets"] else "")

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
        "evidence": chosen["evidence"],
    }

    if args.dry_run:
        plan["action"] = "dry-run：未写盘、未发送"
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if args.send and not _bool(conf, "FASTPATH_ACK_SEND", False):
        plan["action"] = "拒绝发送：FASTPATH_ACK_SEND=false（未写盘）"
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 3

    if cooled:
        plan["action"] = "跳过：冷却中（同会话 %ds 内只发一次）" % cooldown
        plan["last_ack_ts"] = last.get("ts")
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
        "note": "本模块只出方案，绝不派生子会话；实际派发由上层会话决定",
        "evidence": session["evidence"],
    }


def cmd_route(args) -> int:
    conf = CONF
    now = args.now if args.now is not None else now_ts()
    sessions = probe_sessions(conf=conf, now=now, agents_root=args.agents_root)
    targets = [s for s in sessions if s["state"] in ("BUSY_LONG", "WAITING_REPLY")]
    if args.session:
        targets = [s for s in targets if s["session_id"].startswith(args.session)]
    plans = [build_route_plan(s, conf, now) for s in targets]
    result = {"ts": now_iso(now), "count": len(plans), "plans": plans}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("[fastpath] 长活外迁方案 %d 条（只出方案，不派生子会话）" % len(plans))
        for p in plans:
            pl = p["plan"]
            print("  - %s [%s] %s" % (p["session_id"], p["trigger"], p["reason"]))
            print("      context=%s lightContext=%s timeout=%ss 产物=%s" % (
                pl["context"], pl["lightContext"], pl["timeoutSeconds"], pl["artifact_path"]))
    return 0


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
    result = {
        "ts": now_iso(now),
        "enabled": _bool(conf, "FASTPATH_ENABLED", True),
        "ack_send": _bool(conf, "FASTPATH_ACK_SEND", False),
        "counts": counts,
        "sessions_total": len(sessions),
        "need_ack": [s["session_id"] for s in sessions if s["need_ack"]],
        "degraded": [sid for sid, v in st["sessions"].items() if v.get("lane_timeout_streak", 0) >= 2],
        "watchdog_breaker": st["watchdog"].get("breaker"),
        "ack_queue": {"path": paths["queue"], "counts": qcounts, "total": len(queue)},
        "ledger": paths["ledger"],
        "state": paths["state"],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("[fastpath] 状态（%s）" % result["ts"])
        print("  开关      : enabled=%s ack_send=%s" % (result["enabled"], result["ack_send"]))
        print("  会话分布  : %s（合计 %d）" % (
            " ".join("%s=%d" % (k, v) for k, v in sorted(counts.items())) or "无", len(sessions)))
        print("  待回需秒回: %s" % (", ".join(result["need_ack"]) or "无"))
        print("  降级会话  : %s" % (", ".join(result["degraded"]) or "无"))
        print("  熔断      : %s" % (result["watchdog_breaker"] or "无"))
        print("  ack 队列  : %s" % result["ack_queue"]["counts"])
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
    p.add_argument("--target", default=None, help="出站目标 id（缺省从会话内容解析）")
    p.add_argument("--channel", default=None, help="通道（默认取 FASTPATH_CHANNEL）")
    p.add_argument("--eta-min", dest="eta_min", type=int, default=None, help="预计完成分钟数")
    p.add_argument("--agents-root", dest="agents_root", default=None)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--dry-run", action="store_true", help="只打印，不写盘、不发送")
    p.add_argument("--send", action="store_true", help="真发（还需 FASTPATH_ACK_SEND=true）")
    p.set_defaults(func=cmd_ack)

    p = sub.add_parser("route", help="长活外迁方案器（只出方案）")
    p.add_argument("--session", default=None)
    p.add_argument("--agents-root", dest="agents_root", default=None)
    p.add_argument("--now", type=float, default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_route)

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
