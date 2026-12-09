#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 飞轮学习机制引擎（V2.0 · 零模型调用 · 2026-12-08）

设计原则（对齐 company/rules/FLYWHEEL_MECHANISM_v1.0_SPEC.md）：
  * **零模型调用**：纯 python3 标准库，不 import 任何 LLM SDK、不做任何网络请求。
  * **禁平行台账**：正文唯一落点 = workspace/ERROR_PREVENTION.md（经验层）；
    原始事件唯一落点 = workspace/memory/flywheel_events.jsonl（事件层）。
    本引擎只负责「引擎 + 自动捕获」，不另建经验台账。
  * **三要素判定线**：任务类型 + 环境条件 + 失败机制 三要素全同 = 禁止重犯；
    任一不同 = 允许试，但必须写明与前例的差异点。一次错误不得升级为永久全量禁令。
  * **写盘可控**：record --dry-run / capture --dry-run 一律不写盘。
  * **禁自动升级**：promote 只把已验证条目生成 *_LOCKED.md **草稿**到暂存目录，
    必须人工确认后才由人 mv 到 workspace/company/rules/；引擎绝不自动落 company/rules/。

子命令：
  record    记一条经验（支持 --from-json 供自动捕获调用；--dry-run）
  lookup    开工前查经验（输出 ≤1500 字精简清单，只给相关条目）
  promote   把已验证条目生成规则层草稿（人工确认后才落盘）
  stats     复发次数 / 待复盘 / 90 天未复现归档建议
  capture   自动捕获（guard/repair/health/circuit 四路来源，去重后落事件层）

用法：
  python3 lib/flywheel.py record --task-type "harness 自愈" --env "本机网关" \
      --symptom "..." --root-cause "..." --minimal-fix "..." --prevention-rule "..." \
      --scope-conditions "..." --anti-rigidity "..." --verification-status "已验证"
  python3 lib/flywheel.py record --from-json /tmp/ev.json --dry-run
  python3 lib/flywheel.py lookup "harness 自愈"
  python3 lib/flywheel.py promote FW-20261208-xxxxxx
  python3 lib/flywheel.py stats
  python3 lib/flywheel.py capture --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

HOME = os.path.expanduser("~")
HARNESS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_PATH = os.path.join(HARNESS_ROOT, "conf", "harness.conf")


def load_conf(path: str = CONF_PATH) -> dict:
    """解析 harness.conf（简单 KEY="VALUE"），不执行 shell；$HOME 会被展开。"""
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

WS = os.environ.get("FLYWHEEL_WS") or CONF.get("FLYWHEEL_WS") or os.path.join(HOME, ".openclaw", "workspace")
EVENTS_PATH = os.environ.get("FLYWHEEL_EVENTS") or CONF.get("FLYWHEEL_EVENTS_FILE") or os.path.join(WS, "memory", "flywheel_events.jsonl")
PREVENTION_PATH = os.environ.get("FLYWHEEL_PREVENTION") or CONF.get("FLYWHEEL_PREVENTION_FILE") or os.path.join(WS, "ERROR_PREVENTION.md")
RULES_DIR = os.environ.get("FLYWHEEL_RULES") or CONF.get("FLYWHEEL_RULES_DIR") or os.path.join(WS, "company", "rules")
STATE_DIR = os.environ.get("FLYWHEEL_STATE") or CONF.get("FLYWHEEL_STATE_DIR") or os.path.join(HOME, ".local", "state", "sta100-harness")
LOG_DIR = os.environ.get("FLYWHEEL_LOG_DIR") or CONF.get("FLYWHEEL_LOG_DIR") or os.path.join(STATE_DIR, "log")
DRAFT_DIR = os.environ.get("FLYWHEEL_DRAFT_DIR") or CONF.get("FLYWHEEL_DRAFT_DIR") or os.path.join(STATE_DIR, "flywheel_drafts")

# 条目十要素（缺一不可，缺项记 WARN，不伪造）
FIELDS = [
    "ts", "task_type", "env", "symptom", "root_cause", "minimal_fix",
    "prevention_rule", "scope_conditions", "anti_rigidity", "verification_status",
]
VERIFICATION_STATUS = ("未验证", "已验证", "已升级为铁律", "已归档")

# 待复盘 / 归档建议阈值（SPEC §七）
REVIEW_AFTER_DAYS = 7
ARCHIVE_AFTER_DAYS = 90
# lookup 硬约束
LOOKUP_MAX_CHARS = 1500

# 事件层来源文件（只读，绝不修改）
GUARD_NDJSON = os.path.join(LOG_DIR, "guard.ndjson")
REPAIR_NDJSON = os.path.join(LOG_DIR, "repair.ndjson")
HEALTH_NDJSON = os.path.join(LOG_DIR, "health.ndjson")
CIRCUIT_JSON = os.path.join(STATE_DIR, "circuit.json")

# 熔断阈值（与 lib/tool_gateway.py 的 fail_threshold 默认一致）
CIRCUIT_FAIL_THRESHOLD = 3


# ------------------------------------------------------------------ 基础工具
def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def read_json(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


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
                except Exception:
                    continue
    except OSError:
        return []
    return rows


def append_jsonl(path: str, obj: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def keywords(text: str) -> list:
    raw = re.split(r"[\s,，、;；/|]+", text or "")
    kws, seen = [], set()
    for k in raw:
        k = k.strip().lower()
        if len(k) < 2 or k in seen:
            continue
        seen.add(k)
        kws.append(k)
    return kws


def clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def age_days(ts: str) -> float:
    try:
        t = datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return 0.0
    return (datetime.now(timezone.utc) - t).total_seconds() / 86400.0


# ------------------------------------------------------------------ 事件层
def load_events() -> list:
    return read_ndjson(EVENTS_PATH)


def event_fingerprint(ev: dict) -> str:
    """内容指纹：同一根因复现时用它判「同一错误」。"""
    if ev.get("fingerprint"):
        return str(ev["fingerprint"])
    basis = "|".join(str(ev.get(k, "")).strip() for k in
                     ("task_type", "env", "symptom", "root_cause", "prevention_rule"))
    return sha1(basis)


def group_key(ev: dict) -> str:
    """复发分组键：抹掉时间/数字后的「同类型同现象」，用于统计「同一个错误发生了几次」。"""
    sym = re.sub(r"\d", "#", str(ev.get("symptom", "")))
    sym = re.sub(r"#+", "#", sym)
    return sha1("%s|%s" % (str(ev.get("task_type", "")), sym))


def make_id(ts: str, fingerprint: str) -> str:
    day = ts[:10].replace("-", "")
    return "FW-%s-%s" % (day, fingerprint[:8])


def normalize_event(raw: dict, source: str = "manual") -> dict:
    ev = {}
    for k in FIELDS:
        v = raw.get(k, "")
        ev[k] = "" if v is None else str(v).strip()
    if not ev["ts"]:
        ev["ts"] = now_iso()
    status = ev["verification_status"] or "未验证"
    if status not in VERIFICATION_STATUS:
        status = "未验证"
    ev["verification_status"] = status
    ev["source"] = str(raw.get("source") or source)
    ev["fingerprint"] = str(raw.get("fingerprint") or event_fingerprint(ev))
    ev["id"] = str(raw.get("id") or make_id(ev["ts"], ev["fingerprint"]))
    ev["group_key"] = group_key(ev)
    return ev


def missing_fields(ev: dict) -> list:
    """自动捕获条目允许 root_cause 等留空；手动条目要求十要素齐（ts 除外）。"""
    skip = {"ts", "root_cause", "minimal_fix", "prevention_rule", "scope_conditions", "anti_rigidity"}
    if ev.get("source") == "auto":
        return [k for k in ("task_type", "env", "symptom") if not ev.get(k)]
    return [k for k in FIELDS if k not in skip and not ev.get(k)]


def record_event(raw: dict, dry_run: bool = False, source: str = "manual") -> dict:
    ev = normalize_event(raw, source=source)
    events = load_events()
    same = [e for e in events if e.get("fingerprint") == ev["fingerprint"]]
    ev["recurrence"] = (same[0].get("recurrence", 1) if same else 0) + 1
    ev["recorded_at"] = now_iso()
    if not dry_run:
        append_jsonl(EVENTS_PATH, ev)
    return ev


# ------------------------------------------------------------------ 经验层（正文）
# ERROR_PREVENTION.md 的历史条目有两种写法：
#   老格式： "## INC-... · 标题" + "- 原任务：/ - 根因：/ - 最小修正：/ - 预防规则：/ - 适用条件：/ - 反僵化说明：/ - 验证状态："
#   新格式： "## 2026-12-08 · 标题" + "- **事件**：/ - **根因**：/ - **最小修正**：/ - **预防规则**：/ - **适用条件**：/ - **反僵化说明**：/ - **验证状态**："
LABEL_ALIASES = {
    "event": ("事件", "原任务", "期望 / 实际", "期望/实际"),
    "root_cause": ("根因",),
    "minimal_fix": ("最小修正", "修正"),
    "prevention_rule": ("预防规则",),
    "scope_conditions": ("适用条件",),
    "anti_rigidity": ("反僵化说明", "反僵化"),
    "verification_status": ("验证状态",),
}
BLOCK_SPLIT = re.compile(r"^##+\s+", re.M)


def split_blocks(text: str) -> list:
    """把 ERROR_PREVENTION.md 切成条目块（按 ## / ### 标题切）。"""
    blocks, cur, cur_title = [], [], None
    for line in text.splitlines():
        if line.startswith("## ") or line.startswith("### "):
            if cur_title is not None:
                blocks.append((cur_title, "\n".join(cur)))
            cur_title = line.lstrip("#").strip()
            cur = [line]
        else:
            cur.append(line)
    if cur_title is not None:
        blocks.append((cur_title, "\n".join(cur)))
    return blocks


def field_from_block(block: str, key: str) -> str:
    alias = LABEL_ALIASES.get(key, (key,))
    for raw_line in block.splitlines():
        line = raw_line.strip().lstrip("-*").strip().replace("**", "")
        for a in alias:
            for sep in ("：", ":"):
                if line.startswith(a + sep):
                    return line[len(a) + 1:].strip()
    return ""


def block_hits(block: str, kws: list) -> int:
    low = block.lower()
    return sum(1 for k in kws if k in low)


# ------------------------------------------------------------------ lookup
def lookup(query: str, max_chars: int = LOOKUP_MAX_CHARS) -> tuple:
    kws = keywords(query)
    if not kws:
        return 0, ["[flywheel] 关键词不足（≥2 字符）→ 允许试，但完工后必须回写 ERROR_PREVENTION.md"]

    entries = []  # (score, kind, title, payload)

    # 1) 经验层正文（ERROR_PREVENTION.md）
    text = read_text(PREVENTION_PATH)
    if text:
        for title, block in split_blocks(text):
            score = block_hits(block, kws)
            if score <= 0:
                continue
            payload = {
                "event": field_from_block(block, "event") or clip(block, 120),
                "root_cause": field_from_block(block, "root_cause"),
                "minimal_fix": field_from_block(block, "minimal_fix"),
                "prevention_rule": field_from_block(block, "prevention_rule"),
                "scope_conditions": field_from_block(block, "scope_conditions"),
                "anti_rigidity": field_from_block(block, "anti_rigidity"),
                "verification_status": field_from_block(block, "verification_status"),
            }
            # 只有真条目（抽得出字段）才算命中；分组标题块直接跳过
            if sum(1 for k in ("root_cause", "minimal_fix", "prevention_rule",
                               "scope_conditions", "verification_status") if payload[k]) < 2:
                continue
            entries.append((score, "经验", title, payload))

    # 2) 事件层（只收已归因 / 已验证的；未验证自动条目不入清单，避免噪音）
    for ev in load_events():
        if ev.get("verification_status") == "未验证" and not ev.get("root_cause"):
            continue
        body = " ".join(str(ev.get(k, "")) for k in
                        ("task_type", "env", "symptom", "root_cause", "prevention_rule"))
        score = block_hits(body, kws)
        if score <= 0:
            continue
        payload = {
            "event": ev.get("symptom", ""),
            "root_cause": ev.get("root_cause", ""),
            "minimal_fix": ev.get("minimal_fix", ""),
            "prevention_rule": ev.get("prevention_rule", ""),
            "scope_conditions": ev.get("scope_conditions", ""),
            "anti_rigidity": ev.get("anti_rigidity", ""),
            "verification_status": ev.get("verification_status", ""),
        }
        entries.append((score, "事件", "%s（%s）" % (ev.get("id", "?"), ev.get("task_type", "")), payload))

    entries.sort(key=lambda x: (-x[0], x[1], x[2]))
    header = "[flywheel] 关键词=%s · 命中 %d 条（经验层 %d / 事件层 %d）" % (
        "/".join(kws), len(entries),
        sum(1 for e in entries if e[1] == "经验"),
        sum(1 for e in entries if e[1] == "事件"))
    footer = ("[flywheel] 三要素（任务类型+环境条件+失败机制）全同=禁止重犯，先跑既有 guard；"
              "任一不同=允许试但须写差异点。")
    max_entries = 5
    avail = max_chars - len(header) - len(footer) - 8
    if avail < 120:
        avail = 120
    per_entry = max(60, avail // max_entries)
    # 六要素字数分配（事件/根因/最小修正/预防规则/适用条件/验证状态）
    limits = (max(20, per_entry // 4), max(16, per_entry // 5), max(14, per_entry // 6),
              max(18, per_entry // 5), max(12, per_entry // 8), 24)
    lines = [header]
    total = len(header)
    shown = 0
    for score, kind, title, payload in entries:
        parts = [
            "事件：%s" % clip(payload["event"], limits[0]),
            "根因：%s" % clip(payload["root_cause"], limits[1]),
            "最小修正：%s" % clip(payload["minimal_fix"], limits[2]),
            "预防规则：%s" % clip(payload["prevention_rule"], limits[3]),
            "适用条件：%s" % clip(payload["scope_conditions"], limits[4]),
            "验证状态：%s" % clip(payload["verification_status"], limits[5]),
        ]
        line = "- 《%s》%s｜%s" % (clip(title, max(12, per_entry // 6)), kind, "｜".join(parts))
        if total + len(line) + 1 + len(footer) + 1 > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
        shown += 1
    tail = "%s输出 %d 字 / 上限 %d 字。" % (footer, total + len(footer) + 1, max_chars)
    lines.append(tail)
    return shown, lines


# ------------------------------------------------------------------ promote（草稿，不落盘到 company/rules）
def promote(event_id: str, out_dir: str = DRAFT_DIR, dry_run: bool = False) -> dict:
    ev = None
    for e in load_events():
        if e.get("id") == event_id:
            ev = e
            break
    if ev is None:
        raise SystemExit("飞轮：找不到事件 id=%s（先 hctl flywheel record 记一条）" % event_id)
    if ev.get("verification_status") in ("未验证",):
        print("[flywheel] 提示：该条目仍是「未验证」，草稿会标注「未闭环」，请先补齐根因与预防规则。")

    slug = re.sub(r"[^0-9A-Za-z一-鿿]+", "_", (ev.get("task_type") or "rule"))[:24].strip("_") or "rule"
    fname = "%s_%s_LOCKED.md" % (ev.get("id", "FW"), slug)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, fname)
    body = """# {slug} v1.0_LOCKED（**草稿 · 待管理层确认，未生效**）

> 状态：**草稿**（引擎绝不自动落 `company/rules/`）｜生成时间：{ts}｜来源事件：{eid}
> 决策方：管理层｜验证状态：{vstatus}｜来源：{source}

## 1 适用范围（scope_conditions）
{scope}

## 2 条款（可判定、可执行）
{rule}

## 3 背景与最小修正
- 事件：{symptom}
- 根因：{root}
- 最小修正：{fix}

## 4 反僵化（anti_rigidity）
{anti}

## 5 闭环要求
- 本条落地前必须挂一个**纯代码守卫**（0 模型调用），否则只是一句提醒。
- 落盘后须在 `ERROR_PREVENTION.md` 对应条目追加「已升级为铁律 + 守卫路径」。

## 6 人工确认后落盘步骤（本文件不会自动执行）
```bash
# 1) 人工复核本文件内容
# 2) 确认后由人手动落盘（引擎不代劳）：
mv "{path}" "{rules}/"
# 3) 在 workspace/ERROR_PREVENTION.md 追加「已升级为铁律」一行 + 守卫路径
```
""".format(
        slug=slug, ts=now_iso(), eid=ev.get("id"), vstatus=ev.get("verification_status"),
        source=ev.get("source", "manual"),
        scope=ev.get("scope_conditions") or "（待补：任务类型 / 环境条件 / 失败机制 三要素）",
        rule=ev.get("prevention_rule") or "（待补：一条可判定的预防规则）",
        symptom=ev.get("symptom") or "（待补）",
        root=ev.get("root_cause") or "（待补）",
        fix=ev.get("minimal_fix") or "（待补）",
        anti=ev.get("anti_rigidity") or "（待补：什么情况下本条不适用）",
        path=path, rules=RULES_DIR,
    )
    if not dry_run:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
    return {"path": path, "id": ev.get("id"), "written": not dry_run, "rules_dir": RULES_DIR}


# ------------------------------------------------------------------ stats
def stats() -> dict:
    events = load_events()
    by_status = {}
    for ev in events:
        st = ev.get("verification_status", "未验证")
        by_status[st] = by_status.get(st, 0) + 1

    fp_count, fp_last, fp_title = {}, {}, {}
    for ev in events:
        fp = ev.get("group_key") or group_key(ev)
        fp_count[fp] = fp_count.get(fp, 0) + 1
        fp_last[fp] = max(fp_last.get(fp, ""), str(ev.get("ts", "")))
        fp_title.setdefault(fp, "%s｜%s" % (ev.get("task_type", "?"), ev.get("symptom", "")[:60]))

    recur = [{"fingerprint": fp, "count": c, "last_ts": fp_last.get(fp, ""),
              "title": fp_title.get(fp, "")}
             for fp, c in fp_count.items() if c > 1]
    recur.sort(key=lambda x: (-x["count"], x["last_ts"]))

    pending = [ev for ev in events
               if ev.get("verification_status") == "未验证" and age_days(str(ev.get("ts", ""))) >= REVIEW_AFTER_DAYS]
    archive = []
    for fp, last in fp_last.items():
        evs = [e for e in events if (e.get("group_key") or group_key(e)) == fp]
        if any(e.get("verification_status") in ("已验证", "已升级为铁律") for e in evs):
            if age_days(last) >= ARCHIVE_AFTER_DAYS:
                archive.append({"fingerprint": fp, "last_ts": last, "title": fp_title.get(fp, "")})
    archive.sort(key=lambda x: x["last_ts"])
    return {"total": len(events), "by_status": by_status, "recurrence": recur,
            "pending_review": pending, "archive_suggest": archive}


# ------------------------------------------------------------------ 自动捕获（零人工）
def capture_candidates() -> list:
    """四路来源 → 候选自动条目（verification_status=未验证，root_cause 留空待补）。"""
    cands = []

    # 1) guard.ndjson: success=false
    for row in read_ndjson(GUARD_NDJSON):
        if row.get("success") is not False:
            continue
        ts = str(row.get("ts") or "")
        kind = str(row.get("kind") or "guard")
        extra = row.get("error") or row.get("message") or row.get("sessionKey") or ""
        symptom = "harness guard 事件失败：kind=%s%s" % (kind, (" / %s" % extra) if extra else "")
        cands.append({"ts": ts, "task_type": "harness 守卫", "env": "本机 OpenClaw 网关（systemd）",
                      "symptom": symptom, "source": "auto:guard",
                      "fingerprint": sha1(ts + "|guard|" + kind + "|" + str(extra))})

    # 2) repair.ndjson: 失败 / deferred
    for row in read_ndjson(REPAIR_NDJSON):
        res = str(row.get("result") or "")
        low = res.upper()
        failed = any(tok in low for tok in ("FAIL", "ERROR", "DEFER", "DEFERRED", "TIMEOUT"))
        if not failed:
            continue
        ts = str(row.get("ts") or "")
        reason = str(row.get("reason") or "")
        action = str(row.get("action") or "")
        symptom = "harness 自动修理未成功：reason=%s action=%s result=%s" % (reason, action, res[:120])
        cands.append({"ts": ts, "task_type": "harness 自愈", "env": "本机 OpenClaw 网关（systemd）",
                      "symptom": symptom, "source": "auto:repair",
                      "fingerprint": sha1(ts + "|repair|" + reason + "|" + action + "|" + res)})

    # 3) health.ndjson: degraded / critical
    for row in read_ndjson(HEALTH_NDJSON):
        status = str(row.get("status") or "")
        if status not in ("degraded", "critical"):
            continue
        ts = str(row.get("ts") or "")
        reasons = ", ".join(row.get("reasons") or [])
        symptom = "harness 健康异常窗口：status=%s reasons=%s" % (status, reasons)
        cands.append({"ts": ts, "task_type": "harness 健康检查", "env": "本机 OpenClaw 网关（systemd）",
                      "symptom": symptom, "source": "auto:health",
                      "fingerprint": sha1(ts + "|health|" + status + "|" + reasons)})

    # 4) circuit.json: 熔断触发
    circuit = read_json(CIRCUIT_JSON) or {}
    if isinstance(circuit, dict):
        for tool, st in circuit.items():
            if not isinstance(st, dict):
                continue
            fail_count = int(st.get("fail_count") or 0)
            opened = int(st.get("opened_at") or 0)
            if fail_count < CIRCUIT_FAIL_THRESHOLD and not opened:
                continue
            ts = now_iso()
            symptom = "工具熔断触发：tool=%s fail_count=%s opened=%s" % (tool, fail_count, bool(opened))
            cands.append({"ts": ts, "task_type": "harness 工具网关", "env": "本机 OpenClaw 网关（systemd）",
                          "symptom": symptom, "source": "auto:circuit",
                          "fingerprint": sha1(ts + "|circuit|" + tool + "|" + str(fail_count))})
    return cands


def capture(dry_run: bool = False) -> dict:
    existing = {e.get("fingerprint") for e in load_events()}
    added, skipped = [], 0
    for cand in capture_candidates():
        fp = cand.get("fingerprint")
        if fp in existing:
            skipped += 1
            continue
        existing.add(fp)
        ev = record_event(cand, dry_run=dry_run, source=cand.get("source", "auto"))
        added.append(ev)
    return {"captured": len(added), "skipped_dup": skipped, "dry_run": dry_run,
            "events": added}


# ------------------------------------------------------------------ CLI
def _load_from_json(path: str) -> list:
    raw = read_text(path) if path != "-" else sys.stdin.read()
    if not raw.strip():
        return []
    obj = json.loads(raw)
    if isinstance(obj, list):
        return obj
    return [obj]


def cmd_record(args) -> int:
    raws = []
    if args.from_json:
        raws = _load_from_json(args.from_json)
        if not raws:
            print("[flywheel] --from-json 未读到内容", file=sys.stderr)
            return 2
    else:
        raws = [{
            "ts": args.ts or "",
            "task_type": args.task_type or "",
            "env": args.env or "",
            "symptom": args.symptom or "",
            "root_cause": args.root_cause or "",
            "minimal_fix": args.minimal_fix or "",
            "prevention_rule": args.prevention_rule or "",
            "scope_conditions": args.scope_conditions or "",
            "anti_rigidity": args.anti_rigidity or "",
            "verification_status": args.verification_status or "未验证",
        }]
    rc = 0
    for raw in raws:
        ev = normalize_event(raw, source="manual")
        miss = missing_fields(ev)
        if miss:
            print("[flywheel] WARN 缺字段：%s（id=%s）" % ("、".join(miss), ev["id"]))
            rc = 3
        ev = record_event(ev, dry_run=args.dry_run, source="manual")
        tag = "DRY-RUN" if args.dry_run else "已落事件层"
        print("[flywheel] %s id=%s 复发=%d ts=%s task_type=%s" %
              (tag, ev["id"], ev["recurrence"], ev["ts"], ev["task_type"]))
        print("           事件层：%s" % EVENTS_PATH)
        print("           正文层：%s（请人工把根因/预防规则补进 ERROR_PREVENTION.md）" % PREVENTION_PATH)
    return rc


def cmd_lookup(args) -> int:
    shown, lines = lookup(" ".join(args.query), max_chars=args.max_chars)
    out = "\n".join(lines) + "\n"
    sys.stdout.write(out)
    return 0 if shown else 3


def cmd_promote(args) -> int:
    res = promote(args.id, out_dir=args.out_dir, dry_run=args.dry_run)
    print("[flywheel] 草稿%s：%s" % ("（DRY-RUN，未写盘）" if args.dry_run else "已生成", res["path"]))
    print("[flywheel] 规则层目录：%s —— 引擎**不会**自动落盘，必须人工确认后手动 mv。" % res["rules_dir"])
    print("[flywheel] 落盘命令（人工执行）：mv \"%s\" \"%s/\"" % (res["path"], res["rules_dir"]))
    return 0


def cmd_stats(args) -> int:
    st = stats()
    print("[flywheel] 事件总数：%d" % st["total"])
    print("-- 验证状态分布")
    for k in VERIFICATION_STATUS:
        print("   %-8s %d" % (k, st["by_status"].get(k, 0)))
    print("-- 复发次数 Top（同一根因再次发生）")
    if st["recurrence"]:
        for r in st["recurrence"][:10]:
            print("   ×%d  %s  (last=%s)" % (r["count"], r["title"], r["last_ts"]))
    else:
        print("   （无复发）")
    print("-- 待复盘（未验证且已满 %d 天）" % REVIEW_AFTER_DAYS)
    if st["pending_review"]:
        for ev in st["pending_review"][:10]:
            print("   %s  %s" % (ev.get("id"), clip(ev.get("symptom", ""), 70)))
    else:
        print("   （无）")
    print("-- 归档建议（已验证且连续 %d 天未复现；只建议，不自动删）" % ARCHIVE_AFTER_DAYS)
    if st["archive_suggest"]:
        for a in st["archive_suggest"][:10]:
            print("   %s  %s" % (a["last_ts"], a["title"]))
    else:
        print("   （无）")
    return 0


def cmd_capture(args) -> int:
    res = capture(dry_run=args.dry_run)
    print("[flywheel] 自动捕获：新增 %d 条，去重跳过 %d 条%s" %
          (res["captured"], res["skipped_dup"], "（DRY-RUN，未写盘）" if res["dry_run"] else ""))
    for ev in res["events"][:20]:
        print("   - %s [%s] %s" % (ev["id"], ev["source"], clip(ev["symptom"], 90)))
    if res["captured"] > 20:
        print("   ...（其余 %d 条略）" % (res["captured"] - 20))
    print("[flywheel] 事件层：%s（root_cause 留空，需人工补齐才算闭环）" % EVENTS_PATH)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="flywheel", description="STA-100 Harness 飞轮学习机制引擎（零模型调用）")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("record", help="记一条经验")
    p.add_argument("--from-json", default=None, help="从 JSON 文件（- 表示 stdin）读取条目")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--ts", default="")
    p.add_argument("--task-type", dest="task_type", default="")
    p.add_argument("--env", default="")
    p.add_argument("--symptom", default="")
    p.add_argument("--root-cause", dest="root_cause", default="")
    p.add_argument("--minimal-fix", dest="minimal_fix", default="")
    p.add_argument("--prevention-rule", dest="prevention_rule", default="")
    p.add_argument("--scope-conditions", dest="scope_conditions", default="")
    p.add_argument("--anti-rigidity", dest="anti_rigidity", default="")
    p.add_argument("--verification-status", dest="verification_status", default="")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("lookup", help="开工前查经验（≤1500 字）")
    p.add_argument("query", nargs="*", default=[])
    p.add_argument("--max-chars", dest="max_chars", type=int, default=LOOKUP_MAX_CHARS)
    p.set_defaults(func=cmd_lookup)

    p = sub.add_parser("promote", help="生成规则层草稿（人工确认后才落盘）")
    p.add_argument("id")
    p.add_argument("--out-dir", dest="out_dir", default=DRAFT_DIR)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_promote)

    p = sub.add_parser("stats", help="复发次数 / 待复盘 / 归档建议")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("capture", help="自动捕获 guard/repair/health/circuit 四路来源")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_capture)

    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
