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

echo
echo "== 自测结果：PASS=${PASS} FAIL=${FAIL} =="
[ "$FAIL" -eq 0 ] || exit 1
