#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_harness_escalate_policy.py — 停手上报策略测试（薄壳）

**真源已并入 STA-100 Harness**：$HARNESS_HOME/tests/test_escalate_policy.py
本文件保留原路径仅为兼容既有调用，**不承载任何逻辑**。

用法：python3 scripts/test_harness_escalate_policy.py
"""
import os
import runpy
import sys

HARNESS_HOME = os.environ.get("HARNESS_HOME") or os.path.expanduser(
    "~/.local/share/sta100-harness")
TARGET = os.path.join(HARNESS_HOME, "tests", "test_escalate_policy.py")

if not os.path.isfile(TARGET):
    sys.stderr.write("[test_harness_escalate_policy] 找不到 STA-100 Harness 真源：%s\n" % TARGET)
    raise SystemExit(3)

sys.argv[0] = TARGET
runpy.run_path(TARGET, run_name="__main__")
