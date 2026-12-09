#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 空回复护栏（This reply completed without visible content 的处置层）

三种常见「有流程、没答案」：
1. 纯空白 / 换行
2. 只有 NO_REPLY、[[silent]] 之类的静默标记
3. 只有思考内容或只有工具调用 JSON，没有面向用户的正文

处置顺序：剥离思考 → 判空 → 有配置的恢复命令则请求一次补写 →
仍为空则返回友好兜底文案，绝不再抛出原生系统提示。

CLI：
  echo "" | python3 empty_reply_guard.py --lang zh
  python3 empty_reply_guard.py --file reply.txt --lang en --json
"""

import argparse
import json
import os
import re
import subprocess
import sys

SILENT_MARKERS = {"no_reply", "[[silent]]", "[silent]", "silence", "<silent/>", "no-reply"}

THINK_TAGS = [
    r"<thinking>.*?</thinking>",
    r"<thought>.*?</thought>",
    r"<reasoning>.*?</reasoning>",
    r"<思考>.*?</思考>",
]

FALLBACK = {
    "zh": "我已经完成这一轮的检查，但没能整理出完整答复。"
          "请把问题再具体一点（比如要查的对象、时间范围或要看的结果），我马上重做一遍。",
    "en": "I completed this round of checks but could not assemble a complete answer. "
          "Could you add one detail — the object, the time range, or the result you need — so I can redo it right away?",
}


def strip_thinking(text: str) -> str:
    out = text or ""
    for pat in THINK_TAGS:
        out = re.sub(pat, "", out, flags=re.S | re.I)
    return out


def strip_tool_json(text: str) -> str:
    """去掉只有工具调用、没有正文的情况：整段是 JSON 且含 tool/function 字段。"""
    s = text.strip()
    if not s.startswith("{") or not s.endswith("}"):
        return text
    try:
        obj = json.loads(s)
    except Exception:
        return text
    keys = set(obj.keys()) if isinstance(obj, dict) else set()
    if keys & {"tool_calls", "tool_call", "function_call", "name", "arguments"}:
        return ""
    if keys <= {"role", "content"} and isinstance(obj.get("content"), str):
        return obj["content"]
    return text


def analyze(text: str) -> dict:
    cleaned = strip_thinking(text)
    cleaned = strip_tool_json(cleaned)
    visible = cleaned.strip()
    reason = None

    if not visible:
        reason = "empty"
    elif visible.lower().strip(" .。!！") in SILENT_MARKERS:
        reason = "silent_marker"
    elif len(re.sub(r"[\s\W]+", "", visible)) == 0:
        reason = "punctuation_only"

    return {
        "empty": reason is not None,
        "reason": reason,
        "visible_chars": len(visible),
        "visible_text": visible,
    }


def recover(text: str, lang: str = "zh", recovery_cmd: str = "") -> dict:
    info = analyze(text)
    if not info["empty"]:
        return {"recovered": False, "text": text, "reason": None}

    if recovery_cmd:
        try:
            proc = subprocess.run(
                recovery_cmd, shell=True, capture_output=True, text=True, timeout=60
            )
            candidate = (proc.stdout or "").strip()
            if candidate and not analyze(candidate)["empty"]:
                return {"recovered": True, "text": candidate, "reason": info["reason"], "via": "recovery_cmd"}
        except Exception as e:  # noqa: BLE001
            return {
                "recovered": True,
                "text": FALLBACK.get(lang, FALLBACK["en"]),
                "reason": info["reason"],
                "via": "fallback",
                "note": f"recovery_cmd failed: {e}",
            }

    return {"recovered": True, "text": FALLBACK.get(lang, FALLBACK["en"]), "reason": info["reason"], "via": "fallback"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=None)
    ap.add_argument("--lang", default="zh", choices=["zh", "en"])
    ap.add_argument("--recovery-cmd", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.file and os.path.exists(args.file):
        with open(args.file, encoding="utf-8", errors="replace") as f:
            text = f.read()
    else:
        text = sys.stdin.read()

    result = recover(text, args.lang, args.recovery_cmd)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
