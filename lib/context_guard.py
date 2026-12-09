#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STA-100 Harness / 上下文治理（SaaS 式预算 + 提前压缩 + 大结果落盘）

两个能力：
1. check_context()  估算占用比例，返回是否需要压缩、是否还有输出预算
2. archive_large()  工具返回超长时落盘，只回摘要 + 引用路径

CLI：
  echo "长文本" | python3 context_guard.py --limit 20000 --threshold 0.7
  python3 context_guard.py --text-file out.txt --archive-dir /var/lib/sta100-harness/archive
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

DEFAULT_LIMIT = 20000
DEFAULT_THRESHOLD = 0.7
DEFAULT_RESERVE = 1000
DEFAULT_MAX_CHARS = 4000


def estimate_tokens(text: str) -> int:
    """不依赖第三方库的保守估算：CJK 字符按 1 token，其余按 4 字符 1 token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + max(1, other // 4)


def check_context(text: str, limit: int = DEFAULT_LIMIT, threshold: float = DEFAULT_THRESHOLD,
                  reserve: int = DEFAULT_RESERVE) -> dict:
    used = estimate_tokens(text)
    ratio = used / limit if limit > 0 else 0.0
    remaining = limit - used
    return {
        "used_tokens": used,
        "limit": limit,
        "ratio": round(ratio, 4),
        "need_compress": ratio >= threshold,
        "reserve_ok": remaining >= reserve,
        "remaining_tokens": remaining,
        "action": _action(ratio, threshold, remaining, reserve),
    }


def _action(ratio: float, threshold: float, remaining: int, reserve: int) -> str:
    if remaining < reserve:
        return "compress_now"      # 连输出预算都没了，必须先压缩
    if ratio >= threshold:
        return "compress_soon"     # 到阈值，下一轮前压缩
    if ratio >= threshold * 0.85:
        return "watch"             # 接近阈值，标记提醒
    return "ok"


def archive_large(text: str, archive_dir: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    if len(text) <= max_chars:
        return {"archived": False, "summary": text, "ref": None, "chars": len(text)}

    os.makedirs(archive_dir, exist_ok=True)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = os.path.join(archive_dir, f"tool_{stamp}_{digest}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)

    head = text[:1200]
    return {
        "archived": True,
        "summary": head + "\n...[完整内容已归档，按 ref 读取]",
        "ref": path,
        "chars": len(text),
        "archive_chars": len(text),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--text-file", default=None)
    ap.add_argument("--archive-dir", default=None)
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    ap.add_argument("--reserve", type=int, default=DEFAULT_RESERVE)
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    args = ap.parse_args()

    if args.text_file:
        with open(args.text_file, encoding="utf-8", errors="replace") as f:
            text = f.read()
    else:
        text = sys.stdin.read()

    result = {"context": check_context(text, args.limit, args.threshold, args.reserve)}
    if args.archive_dir:
        result["archive"] = archive_large(text, args.archive_dir, args.max_chars)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
