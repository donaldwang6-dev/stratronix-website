#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hconf.py — 统一读取 harness.conf（零模型调用 · 纯标准库）

规则：
  * 只解析 `KEY="VALUE"` / `KEY=VALUE` 形式，**不执行 shell**（无命令注入面）。
  * `$HOME` 会被展开成当前用户家目录。
  * 环境变量优先级高于配置文件（便于离线自测注入）。
  * 读不到文件就返回空字典，调用方一律带默认值 → 缺配置不会崩。
"""
import os

HARNESS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_PATH = os.path.join(HARNESS_ROOT, "conf", "harness.conf")
HOME = os.path.expanduser("~")


def load_conf(path: str = CONF_PATH) -> dict:
    """解析 harness.conf → dict（不执行 shell；$HOME 展开）"""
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


def env_or_conf(env_key: str, conf_key: str, default=None):
    """环境变量优先，其次配置文件，最后默认值"""
    raw = os.environ.get(env_key)
    if raw is None:
        raw = load_conf().get(conf_key)
    if raw is None:
        return default
    return raw
