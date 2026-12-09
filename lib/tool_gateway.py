#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 工具调用网关：错误分级 + 有限重试 + 熔断

设计要点（和 SaaS 平台一致的部分）：
- 只对「临时错误」重试，最多 1 次；鉴权、参数、权限错误不重试
- 同一工具连续失败达到阈值就熔断，冷却期内直接快速失败，不继续打上游
- 熔断状态落盘，多进程 / 服务重启后仍然生效
- 所有结果统一成 {ok, data|message, meta}，上层不用关心异常细节

CLI 自测：
  python3 tool_gateway.py --selftest
"""

import json
import os
import random
import sys
import time

TRANSIENT_MARKERS = (
    "timeout", "timed out", "temporarily", "rate limit", "429",
    "502", "503", "504", "connection reset", "connection refused",
    "network", "unavailable", "overloaded", "econnreset", "etimedout",
)
PERMANENT_MARKERS = (
    "401", "403", "unauthorized", "forbidden", "invalid api key",
    "invalid argument", "validation", "not found", "404",
    "permission denied", "missing required",
)


def classify_error(err) -> str:
    msg = str(err).lower()
    if any(m in msg for m in PERMANENT_MARKERS):
        return "permanent"
    if any(m in msg for m in TRANSIENT_MARKERS):
        return "transient"
    return "unknown"


class CircuitBreaker:
    def __init__(self, state_file=None, fail_threshold=3, cooldown_sec=60):
        self.state_file = state_file
        self.fail_threshold = fail_threshold
        self.cooldown_sec = cooldown_sec
        self._mem = {}

    def _load(self):
        if self.state_file and os.path.exists(self.state_file):
            try:
                with open(self.state_file, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return {}
        return self._mem

    def _save(self, data):
        if not self.state_file:
            self._mem = data
            return
        tmp = f"{self.state_file}.tmp"
        os.makedirs(os.path.dirname(os.path.abspath(self.state_file)), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.state_file)

    def is_open(self, name: str) -> bool:
        data = self._load()
        st = data.get(name, {})
        if st.get("fail_count", 0) < self.fail_threshold:
            return False
        opened = st.get("opened_at", 0)
        if time.time() - opened < self.cooldown_sec:
            return True
        # 冷却结束，半开放行一次
        data[name] = {"fail_count": 0, "opened_at": 0}
        self._save(data)
        return False

    def record(self, name: str, ok: bool):
        data = self._load()
        st = data.get(name, {"fail_count": 0, "opened_at": 0})
        if ok:
            data[name] = {"fail_count": 0, "opened_at": 0}
        else:
            st["fail_count"] = st.get("fail_count", 0) + 1
            if st["fail_count"] >= self.fail_threshold:
                st["opened_at"] = time.time()
            data[name] = st
        self._save(data)


def call_with_policy(name, func, breaker=None, max_retry=1, backoff_base=1.0, logger=None):
    breaker = breaker or CircuitBreaker()
    if breaker.is_open(name):
        return {
            "ok": False,
            "message": "This tool is temporarily unavailable after repeated failures. Please try again later.",
            "meta": {"tool": name, "circuit_open": True, "attempts": 0},
        }

    attempts = 0
    last_err = None
    for i in range(max_retry + 1):
        attempts += 1
        try:
            data = func()
            breaker.record(name, True)
            return {"ok": True, "data": data, "meta": {"tool": name, "attempts": attempts, "circuit_open": False}}
        except Exception as e:  # noqa: BLE001
            last_err = e
            kind = classify_error(e)
            if logger:
                logger(f"tool={name} attempt={attempts} kind={kind} err={e}")
            if kind == "permanent":
                break
            if kind == "unknown" and i == 0:
                break
            if i < max_retry:
                sleep = backoff_base * (2 ** i) + random.uniform(0, 0.3)
                time.sleep(sleep)

    breaker.record(name, False)
    return {
        "ok": False,
        "message": "The lookup did not complete. Please retry, or proceed with the information already available.",
        "meta": {"tool": name, "attempts": attempts, "error": str(last_err), "kind": classify_error(last_err)},
    }


def _selftest():
    print("== tool_gateway selftest ==")
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="sta100_cb_")
    state = os.path.join(tmpdir, "cb.json")
    cb = CircuitBreaker(state, fail_threshold=2, cooldown_sec=1)

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise TimeoutError("connection timeout")
        return "ok-data"

    r1 = call_with_policy("t_flaky", flaky, cb)
    assert r1["ok"] and r1["meta"]["attempts"] == 2, r1
    print("PASS  transient retry")

    def perm():
        raise PermissionError("401 unauthorized")

    r2 = call_with_policy("t_perm", perm, cb)
    assert not r2["ok"] and r2["meta"]["attempts"] == 1, r2
    print("PASS  permanent no-retry")

    def always_fail():
        raise RuntimeError("503 unavailable")

    for _ in range(2):
        call_with_policy("t_cb", always_fail, cb)
    r3 = call_with_policy("t_cb", lambda: "should-not-run", cb)
    assert r3["meta"]["circuit_open"] is True, r3
    print("PASS  circuit opens")

    time.sleep(1.1)
    r4 = call_with_policy("t_cb", lambda: "recovered", cb)
    assert r4["ok"], r4
    print("PASS  circuit half-open recovery")
    print("RESULT PASS")
    return 0


def main():
    if "--selftest" in sys.argv:
        return _selftest()
    print("usage: tool_gateway.py --selftest")
    return 0


if __name__ == "__main__":
    sys.exit(main())
