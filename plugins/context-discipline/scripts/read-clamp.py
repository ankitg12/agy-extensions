#!/usr/bin/env python3
"""Antigravity CLI PreToolUse hook: clamp read_file calls to keep context lean."""

import json
import os
import sys

DEFAULT_LINES = 30
MAX_TARGETED_LINES = 80
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".pdf", ".mp3", ".wav", ".ogg", ".m4a", ".mp4", ".webm", ".mov",
}


def to_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return

    tool_call = payload.get("toolCall") or {}
    if tool_call.get("name") != "read_file":
        print(json.dumps({"decision": "allow"}))
        return

    args = tool_call.get("args") or {}
    path = str(args.get("Path") or "")
    _, ext = os.path.splitext(path.lower())
    if ext in BINARY_EXTS:
        print(json.dumps({"decision": "allow"}))
        return

    start = to_int(args.get("StartLine"))
    end = to_int(args.get("EndLine"))

    if end is None:
        clamped_start = start if (start is not None and start >= 1) else 1
        clamped_end = clamped_start + DEFAULT_LINES - 1
        print(json.dumps({
            "decision": "allow",
            "overwrite": {
                "StartLine": clamped_start,
                "EndLine": clamped_end,
            },
        }))
        return

    clamped_start = start if (start is not None and start >= 1) else 1
    if end < clamped_start:
        end = clamped_start
    if (end - clamped_start + 1) > MAX_TARGETED_LINES:
        print(json.dumps({
            "decision": "allow",
            "overwrite": {
                "StartLine": clamped_start,
                "EndLine": clamped_start + MAX_TARGETED_LINES - 1,
            },
        }))
        return

    print(json.dumps({"decision": "allow"}))


if __name__ == "__main__":
    main()
