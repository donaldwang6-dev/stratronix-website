#!/usr/bin/env bash
# STA-100 Harness / 离线自测（不依赖主服务，可在任何 Ubuntu 上跑）
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SELF_DIR")"
PASS=0
FAIL=0
TMP="$(mktemp -d /tmp/sta100-selftest.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

pass() { printf '  [PASS] %s\n' "$1"; PASS=$((PASS+1)); }
fail() { printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL+1)); }

echo "== STA-100 Harness selftest =="

# 1 脚本语法
echo "-- 脚本语法"
for f in "$ROOT_DIR"/bin/*.sh "$ROOT_DIR"/install.sh "$ROOT_DIR"/uninstall.sh; do
  [ -f "$f" ] || continue
  if bash -n "$f"; then pass "$(basename "$f")"; else fail "$(basename "$f")"; fi
done

# 2 配置 JSON
echo "-- 配置合法性"
for f in "$ROOT_DIR"/conf/*.json; do
  [ -f "$f" ] || continue
  if python3 -c "import json,sys;json.load(open(sys.argv[1]))" "$f" 2>/dev/null; then
    pass "$(basename "$f")"
  else
    fail "$(basename "$f")"
  fi
done

# 3 自动修理模块（2026-12-08 起替代基线校验：白名单修理 + dry-run 安全）
echo "-- 自动修理模块"
if python3 "$ROOT_DIR/lib/repair.py" --dry-run >/dev/null 2>&1; then
  pass "repair.py 可执行且 dry-run 安全"
else
  fail "repair.py dry-run 失败"
fi
if python3 -c "
import ast,sys
src=open('$ROOT_DIR/lib/repair.py',encoding='utf-8').read()
bad=[m for m in ('openai','anthropic','litellm','ollama','requests') if m in src]
sys.exit(1 if bad else 0)
"; then
  pass "repair.py 零模型调用（无 LLM SDK 依赖）"
else
  fail "repair.py 疑似依赖 LLM SDK"
fi

# 4 空回复护栏
echo "-- 空回复护栏"
out="$(printf '' | python3 "$ROOT_DIR/lib/empty_reply_guard.py" --lang zh)"
if [ -n "$out" ] && [ "${#out}" -gt 10 ]; then pass "空白输入 → 返回兜底文案"; else fail "空白输入未兜底"; fi

out="$(printf 'NO_REPLY' | python3 "$ROOT_DIR/lib/empty_reply_guard.py" --lang zh)"
if [ "${#out}" -gt 10 ]; then pass "NO_REPLY → 返回兜底文案"; else fail "NO_REPLY 未兜底"; fi

out="$(printf '这是正常答复。' | python3 "$ROOT_DIR/lib/empty_reply_guard.py" --lang zh)"
[ "$out" = "这是正常答复。" ] && pass "正常答复不被改写" || fail "正常答复被错误改写"

out="$(printf '<thinking>internal</thinking>' | python3 "$ROOT_DIR/lib/empty_reply_guard.py" --lang en)"
if printf '%s' "$out" | grep -qi 'could not assemble'; then pass "只有思考内容 → 兜底"; else fail "思考内容未兜底"; fi

# 5 上下文治理
echo "-- 上下文治理"
small='{"context":{"need_compress":false}}'
res="$(printf 'short text' | python3 "$ROOT_DIR/lib/context_guard.py" --limit 20000)"
printf '%s' "$res" | grep -q '"need_compress": false' && pass "短文本不压缩" || fail "短文本误判压缩"

python3 -c 'print("x"*120000)' >"$TMP/big.txt"
if python3 "$ROOT_DIR/lib/context_guard.py" --text-file "$TMP/big.txt" --limit 20000 \
     --archive-dir "$TMP/archive" >/dev/null 2>&1 \
   && [ -n "$(ls -A "$TMP/archive" 2>/dev/null)" ]; then
  pass "超大结果落盘归档"
else
  fail "超大结果未归档"
fi

res="$(python3 "$ROOT_DIR/lib/context_guard.py" --text-file "$TMP/big.txt" --limit 20000)"
printf '%s' "$res" | grep -q '"need_compress": true' && pass "超阈值触发压缩建议" || fail "超阈值未触发压缩建议"

# 6 工具网关
echo "-- 工具网关"
if python3 "$ROOT_DIR/lib/tool_gateway.py" --selftest | grep -q "RESULT PASS"; then
  pass "重试 / 熔断 / 半开恢复"
else
  fail "工具网关自测失败"
fi

# 7 预检可执行
echo "-- 预检"
if [ -x "$ROOT_DIR/bin/preflight.sh" ]; then pass "preflight 可执行"; else fail "preflight 不可执行"; fi

# 8 飞轮学习机制（V2.0 · 零模型调用）
echo "-- 飞轮学习机制"
if python3 "$ROOT_DIR/lib/flywheel.py" --help >/dev/null 2>&1; then
  pass "flywheel.py 可执行"
else
  fail "flywheel.py 不可执行"
fi
if python3 -c "
import sys
src=open('$ROOT_DIR/lib/flywheel.py',encoding='utf-8').read()
bad=[m for m in ('openai','anthropic','litellm','ollama','requests','urllib.request','http.client','socket') if m in src]
sys.exit(1 if bad else 0)
"; then
  pass "flywheel.py 零模型调用（无 LLM SDK / 无网络库）"
else
  fail "flywheel.py 疑似依赖 LLM SDK 或网络库"
fi
EVTMP="$TMP/events.jsonl"
if FLYWHEEL_EVENTS="$EVTMP" python3 "$ROOT_DIR/lib/flywheel.py" record --dry-run \
     --task-type selftest --env selftest --symptom selftest \
     --root-cause selftest --minimal-fix selftest --prevention-rule selftest \
     --scope-conditions selftest --anti-rigidity selftest >/dev/null 2>&1 \
   && [ ! -s "$EVTMP" ]; then
  pass "record --dry-run 不写盘"
else
  fail "record --dry-run 仍写盘"
fi
out="$(FLYWHEEL_EVENTS="$EVTMP" python3 "$ROOT_DIR/lib/flywheel.py" lookup "harness" 2>&1)"
if [ "${#out}" -le 1500 ]; then
  pass "lookup 输出 ≤1500 字（实际 ${#out}）"
else
  fail "lookup 输出超 1500 字（${#out}）"
fi
rec_out="$(FLYWHEEL_EVENTS="$EVTMP" python3 "$ROOT_DIR/lib/flywheel.py" record \
     --task-type selftest --env selftest --symptom selftest \
     --root-cause selftest --minimal-fix selftest --prevention-rule selftest \
     --scope-conditions selftest --anti-rigidity selftest 2>&1)"
eid="$(printf '%s' "$rec_out" | sed -n 's/.*id=\([^ ]*\).*/\1/p' | head -1)"
if [ -n "$eid" ]; then
  pass "record 落事件层（$eid）"
else
  fail "record 未能落事件层"
fi
PROMO="$TMP/promote"
if [ -n "$eid" ] && FLYWHEEL_EVENTS="$EVTMP" python3 "$ROOT_DIR/lib/flywheel.py" promote "$eid" \
     --out-dir "$PROMO" >/dev/null 2>&1; then
  pass "promote 生成规则层草稿"
else
  fail "promote 未能生成草稿"
fi
if ls "$PROMO"/*_LOCKED.md >/dev/null 2>&1; then
  pass "promote 草稿落在暂存目录（未自动进 company/rules/）"
else
  fail "promote 草稿未落在暂存目录"
fi

# 9 加速回话 + 任务处理（V2.1 · 零模型调用）
echo "-- 加速回话 + 任务处理（V2.1）"
FP="$ROOT_DIR/lib/fastpath.py"

# 9.1 可编译 + 自带静态自检（0 模型 / 0 网络）
if python3 -m py_compile "$FP" 2>/dev/null; then
  pass "fastpath.py 可编译"
else
  fail "fastpath.py 编译失败"
fi
if python3 "$FP" selfcheck 2>/dev/null | grep -q "PASS"; then
  pass "fastpath.py 零模型/零网络静态自检通过"
else
  fail "fastpath.py 静态自检未过"
fi

# 9.2 独立静态扫描（不依赖模块自带实现）：禁网络客户端 / 模型 SDK / URL 字面量
if python3 - "$FP" <<'PY'
import sys
src = open(sys.argv[1], encoding="utf-8").read().lower()
bad = [t for t in ("urllib", "requests", "httpx", "aiohttp", "http.client", "socket",
                   "ftplib", "smtplib", "openai", "anthropic", "litellm", "ollama",
                   "http://", "https://") if t in src]
if bad:
    print("命中: %s" % ",".join(bad))
    sys.exit(1)
sys.exit(0)
PY
then
  pass "fastpath.py 无网络客户端 / 无模型 SDK / 无 URL 字面量"
else
  fail "fastpath.py 疑似含网络或模型依赖"
fi

# 9.3 造离线 fixture：四种状态各一个会话
FPAGENTS="$TMP/agents"
FPNOW=1800000000
if python3 - "$FPAGENTS" "$FPNOW" <<'PY'
import json, os, sys
agents, now = sys.argv[1], int(sys.argv[2])
sdir = os.path.join(agents, "main", "sessions")
os.makedirs(sdir, exist_ok=True)

def write(sid, events):
    with open(os.path.join(sdir, sid + ".jsonl"), "w", encoding="utf-8") as fh:
        for role, ts, stop, text in events:
            fh.write(json.dumps({"type": "message", "message": {
                "role": role, "content": [{"type": "text", "text": text}],
                "timestamp": int(ts * 1000), "stopReason": stop}}, ensure_ascii=False) + "\n")

write("sess_idle", [("user", now - 10, "", "在吗"), ("assistant", now - 5, "endTurn", "在的")])
write("sess_wait", [("user", now - 600, "", "帮我查一下客户名单")])
write("sess_busy", [("assistant", now - 1200, "toolUse", "开始处理"), ("user", now - 100, "", "在吗")])
write("sess_stall", [("user", now - 900, "", "又没回应了，Something went wrong")])
write("sess_lane", [("user", now - 800, "", "lane timeout 撞上限了"),
                     ("assistant", now - 790, "endTurn", "重试"),
                     ("user", now - 700, "", "又 lane timeout 了")])
write("sess_warn", [("assistant", now - 1600, "toolUse", "长活进行中")])
# 2026-12-09 环路熔断 fixture：fastpath 自己派出去的子会话（首条用户消息带外迁触发文案）
write("sess_fp_self", [("user", now - 600, "",
                        "【STA-100 fastpath 长活外迁】\n原会话：sess_x\n触发：WAITING_REPLY")])
# 把 fixture 文件的 mtime 对齐到假想“现在”，否则会被扫描窗口（按 mtime 过滤）排除
for name in os.listdir(sdir):
    if name.endswith(".jsonl"):
        os.utime(os.path.join(sdir, name), (now - 60, now - 60))
print("fixture ok")
PY
then
  pass "离线 fixture 生成（7 个会话）"
else
  fail "离线 fixture 生成失败"
fi

FPSTATE="$TMP/fpstate"
export FASTPATH_STATE_DIR="$FPSTATE"
PROBE_JSON="$TMP/probe.json"
if python3 "$FP" probe --agents-root "$FPAGENTS" --now "$FPNOW" --json >"$PROBE_JSON" 2>/dev/null; then
  pass "probe 可执行（只读）"
else
  fail "probe 执行失败"
fi

# 9.4 四态判定正确
if python3 - "$PROBE_JSON" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
got = {s["session_id"]: s["state"] for s in d["sessions"]}
want = {"sess_idle": "IDLE", "sess_wait": "WAITING_REPLY",
        "sess_busy": "BUSY_LONG", "sess_stall": "STALLED"}
bad = ["%s=%s(want %s)" % (k, got.get(k), v) for k, v in want.items() if got.get(k) != v]
if bad:
    print("判定错: %s" % "; ".join(bad))
    sys.exit(1)
sys.exit(0)
PY
then
  pass "四态判定正确（IDLE / WAITING_REPLY / BUSY_LONG / STALLED）"
else
  fail "四态判定有误"
fi

# 9.5 每个判定都带证据行（文件路径 + 字段）
if python3 - "$PROBE_JSON" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
for s in d["sessions"]:
    if not s["evidence"]:
        print("%s 无证据" % s["session_id"]); sys.exit(1)
    for e in s["evidence"]:
        if not e.get("file") or not e.get("field"):
            print("%s 证据缺字段" % s["session_id"]); sys.exit(1)
sys.exit(0)
PY
then
  pass "每个判定都带证据行（文件 + 行号 + 字段）"
else
  fail "存在无证据的判定"
fi

# 9.6 ack 文案：字数上限 + 四要素
if python3 - "$ROOT_DIR/lib" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import fastpath
t = fastpath.build_ack_text(10, 40)
if len(t) > 40:
    print("超字数: %d" % len(t)); sys.exit(1)
miss = [e for e in fastpath.ACK_ELEMENTS if e not in t]
if miss:
    print("缺要素: %s" % miss); sys.exit(1)
print(t)
sys.exit(0)
PY
then
  pass "ack 文案 ≤40 字且含四要素（收到/处理/预计/完成后回）"
else
  fail "ack 文案字数或要素不合规"
fi

# 9.7 ack --dry-run 不写盘
python3 "$FP" ack --agents-root "$FPAGENTS" --now "$FPNOW" --session sess_wait \
     --target ou_test_user --dry-run >/dev/null 2>&1
if [ ! -e "$FPSTATE/ack_queue.jsonl" ] && [ ! -e "$FPSTATE/state.json" ]; then
  pass "ack --dry-run 不写盘"
else
  fail "ack --dry-run 仍写盘"
fi

# 9.8 ack 默认只落盘不发送
python3 "$FP" ack --agents-root "$FPAGENTS" --now "$FPNOW" --session sess_wait \
     --target ou_test_user >/dev/null 2>&1
if [ -s "$FPSTATE/ack_queue.jsonl" ] \
   && grep -q '"status": "queued"' "$FPSTATE/ack_queue.jsonl"; then
  pass "ack 默认落 ack_queue.jsonl（status=queued，未发送）"
else
  fail "ack 默认未落盘到 ack_queue.jsonl"
fi

# 9.9 ack 冷却去重（同会话同分钟内只发一次）
out9="$(python3 "$FP" ack --agents-root "$FPAGENTS" --now "$FPNOW" --session sess_wait \
        --target ou_test_user 2>&1)"
if printf '%s' "$out9" | grep -q "跳过"; then
  pass "ack 冷却去重生效"
else
  fail "ack 冷却未生效"
fi

# 9.10 ack --send 且开关关闭 → 拒绝发送且不落队列
BEFORE=$(wc -l <"$FPSTATE/ack_queue.jsonl" 2>/dev/null || echo 0)
if FASTPATH_ACK_SEND=false python3 "$FP" ack --agents-root "$FPAGENTS" --now "$FPNOW" \
     --session sess_wait --target ou_test_user --send >/dev/null 2>&1; then
  fail "ack --send 在开关关闭时未拒绝"
else
  AFTER=$(wc -l <"$FPSTATE/ack_queue.jsonl" 2>/dev/null || echo 0)
  if [ "$BEFORE" = "$AFTER" ]; then
    pass "ack --send 开关关闭 → 拒绝发送且不落队列"
  else
    fail "ack --send 开关关闭时仍落队列"
  fi
fi

# 9.11 出站通道白名单：只允许 openclaw CLI，且失败不抛栈
if python3 - "$ROOT_DIR/lib" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import fastpath
calls = []
def fake(cmd, timeout=60):
    calls.append(list(cmd))
    return 0, '{"ok":true}', ""
r = fastpath.resolve_target("ou_test_user", "feishu", runner=fake)
if not r["resolved"]:
    print("resolve 未判定为已解析"); sys.exit(1)
if calls[0][:3] != ["openclaw", "channels", "resolve"]:
    print("resolve 命令不对: %s" % calls[0]); sys.exit(1)
s = fastpath.send_ack_text("测试", "ou_test_user", "feishu", runner=fake)
if not s["sent"] or calls[1][:3] != ["openclaw", "message", "send"]:
    print("send 命令不对: %s" % calls[1]); sys.exit(1)
rc, _, _ = fastpath.run_openclaw(["curl", "-s", "example.invalid"])
if rc != 126:
    print("非白名单外部命令未被拦截: rc=%s" % rc); sys.exit(1)
sys.exit(0)
PY
then
  pass "出站通道白名单（仅 openclaw CLI）+ 失败不抛栈"
else
  fail "出站通道白名单校验失败"
fi

# 9.12 route 建议：含 ≤1500 超时上限 + 只出方案不派发
python3 "$FP" route --agents-root "$FPAGENTS" --now "$FPNOW" --json >"$TMP/route.json" 2>/dev/null
if python3 - "$TMP/route.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
if not d["plans"]:
    print("无外迁方案"); sys.exit(1)
for p in d["plans"]:
    pl = p["plan"]
    if pl["timeoutSeconds"] > 1500 or pl["runTimeoutSeconds"] > 1500:
        print("超时上限超限"); sys.exit(1)
    if pl["context"] != "isolated" or not pl["lightContext"]:
        print("未用 isolated+lightContext"); sys.exit(1)
    if not pl["artifact_path"]:
        print("缺产物路径"); sys.exit(1)
sys.exit(0)
PY
then
  pass "route 方案含 ≤1500 超时上限 / isolated / 产物落盘路径"
else
  fail "route 方案不合规"
fi

# 9.12b 环路熔断（2026-12-09）：fastpath 自身会话不再二次外迁
if python3 - "$FPAGENTS" "$FPNOW" "$ROOT_DIR/lib" <<'PY'
import sys
sys.path.insert(0, sys.argv[3])
import fastpath
agents, now, lib = sys.argv[1], int(sys.argv[2]), sys.argv[3]
conf = fastpath.load_conf()
sessions = fastpath.probe_sessions(conf=conf, now=now, agents_root=agents)
fp = [s for s in sessions if s["session_id"] == "sess_fp_self"]
if not fp:
    print("fixture 会话未探到"); sys.exit(1)
if not fp[0].get("is_fastpath"):
    print("未标记 is_fastpath"); sys.exit(1)
if not fastpath.session_is_fastpath("sess_fp_self", "main", agents):
    print("session_is_fastpath 判定失败"); sys.exit(1)
targets = [s for s in sessions
           if s["state"] in ("BUSY_LONG", "WAITING_REPLY") and not s.get("is_fastpath")]
if any(s["session_id"] == "sess_fp_self" for s in targets):
    print("仍为 fastpath 自会话出方案"); sys.exit(1)
print("ok")
sys.exit(0)
PY
then
  pass "环路熔断：fastpath 自身会话被识别且不再二次外迁"
else
  fail "环路熔断未生效"
fi

# 9.13 watchdog：撞上限前预警 + 连续 lane 超时降级 + 熔断
WD1="$(python3 "$FP" watchdog --agents-root "$FPAGENTS" --now "$FPNOW" 2>&1)"
WD2="$(python3 "$FP" watchdog --agents-root "$FPAGENTS" --now "$FPNOW" 2>&1)"
if printf '%s' "$WD1" | grep -q "sess_warn" && printf '%s' "$WD1" | grep -q "sess_lane"; then
  pass "watchdog 预警 + 连续超时降级"
else
  fail "watchdog 预警/降级未生效"
fi
if printf '%s' "$WD2" | grep -q "熔断"; then
  pass "watchdog 熔断（同一判据连续无新增结论 → 停手只记流水）"
else
  fail "watchdog 熔断未生效"
fi

# 9.14 状态与流水文件生成
if [ -s "$FPSTATE/fastpath.ndjson" ] && [ -s "$FPSTATE/state.json" ]; then
  pass "状态与流水文件生成（state.json / fastpath.ndjson）"
else
  fail "状态或流水文件缺失"
fi

# 9.15 幂等：重复 probe 结果一致
python3 "$FP" probe --agents-root "$FPAGENTS" --now "$FPNOW" --json >"$TMP/probe2.json" 2>/dev/null
if python3 - "$PROBE_JSON" "$TMP/probe2.json" <<'PY'
import json, sys
a = json.load(open(sys.argv[1], encoding="utf-8"))
b = json.load(open(sys.argv[2], encoding="utf-8"))
ka = {s["session_id"]: s["state"] for s in a["sessions"]}
kb = {s["session_id"]: s["state"] for s in b["sessions"]}
sys.exit(0 if ka == kb else 1)
PY
then
  pass "probe 幂等（重复执行判定一致）"
else
  fail "probe 不幂等"
fi

# 9.16 hctl fastpath 子命令已接线
if bash "$ROOT_DIR/bin/hctl" fastpath status >/dev/null 2>&1; then
  pass "hctl fastpath status 可用"
else
  fail "hctl fastpath status 不可用"
fi

# 9.17 零个人真实姓名
NGUARD="/home/donald/.openclaw/workspace/scripts/name_guard.py"
if [ -f "$NGUARD" ]; then
  if python3 "$NGUARD" --strict "$FP" "$ROOT_DIR/docs/FASTPATH.md" >/dev/null 2>&1; then
    pass "新文件无个人真实姓名（name_guard 扫描）"
  else
    fail "新文件命中个人真实姓名"
  fi
else
  echo "  [SKIP] 零个人真实姓名（未找到 name_guard，未扫描）"
fi

# 10 停手上报 + 元看门狗（V2.3 · 零模型调用）
echo "-- 停手上报 + 元看门狗（V2.3）"

# 10.1 新模块可编译
for f in escalate selfcheck hconf; do
  if python3 -m py_compile "$ROOT_DIR/lib/$f.py" 2>/dev/null; then
    pass "lib/$f.py 可编译"
  else
    fail "lib/$f.py 编译失败"
  fi
done

# 10.2 新模块零模型调用；网络口径：
#   escalate.py —— 完全禁网络客户端（只读本地流水/日志）
#   selfcheck.py —— 允许 urllib，但**只允许回环地址探活**（T3 真实探活 127.0.0.1:18789），
#                   禁任何外网地址与模型 SDK
if python3 - "$ROOT_DIR/lib/escalate.py" <<'PY'
import sys
src = open(sys.argv[1], encoding="utf-8").read()
bad = [m for m in ("openai", "anthropic", "litellm", "ollama", "requests",
                   "httpx", "aiohttp", "http.client", "urllib.request", "socket")
       if m in src]
sys.exit(1 if bad else 0)
PY
then
  pass "lib/escalate.py 零模型/零网络客户端"
else
  fail "lib/escalate.py 含模型 SDK 或网络客户端"
fi

if python3 - "$ROOT_DIR/lib/selfcheck.py" <<'PY'
import re
import sys
src = open(sys.argv[1], encoding="utf-8").read()
bad = [m for m in ("openai", "anthropic", "litellm", "ollama", "requests",
                   "httpx", "aiohttp") if m in src]
if bad:
    sys.exit(1)
# 只允许回环地址（探活本机 gateway），出现任何非回环 URL 即失败
for url in re.findall(r"https?://[^\"'\s)]+", src):
    host = url.split("//", 1)[1].split(":", 1)[0].split("/", 1)[0]
    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit(1)
sys.exit(0)
PY
then
  pass "lib/selfcheck.py 零模型 + 仅回环探活"
else
  fail "lib/selfcheck.py 含模型 SDK 或非回环网络地址"
fi

# 10.3 配置读取统一走 harness.conf（不硬编码路径）
for f in escalate selfcheck; do
  if grep -q "from hconf import load_conf" "$ROOT_DIR/lib/$f.py"; then
    pass "lib/$f.py 统一读取 harness.conf"
  else
    fail "lib/$f.py 未走 hconf 统一配置"
  fi
done

# 10.4 降噪策略自测（degraded 静默 / critical 上报 / 连续劣化升级 / outbox 真落盘）
if timeout 200 python3 "$ROOT_DIR/tests/test_escalate_policy.py" >/dev/null 2>&1; then
  pass "降噪策略自测通过（test_escalate_policy）"
else
  fail "降噪策略自测失败（test_escalate_policy）"
fi

# 10.5 元看门狗故障注入自测（注入真故障必须报出来）
if timeout 300 python3 "$ROOT_DIR/tests/test_selfcheck.py" >/dev/null 2>&1; then
  pass "元看门狗故障注入自测通过（test_selfcheck）"
else
  fail "元看门狗故障注入自测失败（test_selfcheck）"
fi

# 10.6 hctl 子命令已接线
if bash "$ROOT_DIR/bin/hctl" escalate --dry-run >/dev/null 2>&1; then
  pass "hctl escalate 可用"
else
  fail "hctl escalate 不可用"
fi
if bash "$ROOT_DIR/bin/hctl" selfcheck --dry-run >/dev/null 2>&1; then
  pass "hctl selfcheck 可用"
else
  fail "hctl selfcheck 不可用"
fi

# 10.7 systemd 单元模板齐全（用户级安装脚本按模板渲染）
for u in sta100-escalate.service sta100-escalate.timer sta100-selfcheck.service sta100-selfcheck.timer; do
  if [ -f "$ROOT_DIR/systemd/$u" ]; then
    pass "systemd/$u 模板存在"
  else
    fail "systemd/$u 模板缺失"
  fi
done

# 10.8 用户级安装脚本存在且可 dry-run
if bash "$ROOT_DIR/bin/install-user-timers.sh" --dry-run >/dev/null 2>&1; then
  pass "install-user-timers.sh --dry-run 可用"
else
  fail "install-user-timers.sh --dry-run 失败"
fi

# 10.9 零个人真实姓名（V2.3 新增文件 + 全树扫描）
if [ -f "$NGUARD" ]; then
  if python3 "$NGUARD" --strict "$ROOT_DIR/lib" "$ROOT_DIR/bin" "$ROOT_DIR/tests" "$ROOT_DIR/ops" >/dev/null 2>&1; then
    pass "V2.3 新增文件无个人真实姓名"
  else
    fail "V2.3 新增文件命中个人真实姓名"
  fi
fi

unset FASTPATH_STATE_DIR
echo
echo "== 自测结果：PASS=${PASS} FAIL=${FAIL} =="
[ "$FAIL" -eq 0 ] || exit 1
