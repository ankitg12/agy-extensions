#!/usr/bin/env python3
"""Antigravity CLI PreToolUse hook: clamp read_file calls to keep context lean."""

import json
import os
import sys
from pathlib import Path

DEFAULT_LINES = 30
MAX_TARGETED_LINES = 80
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".pdf", ".mp3", ".wav", ".ogg", ".m4a", ".mp4", ".webm", ".mov",
}


def load_config() -> tuple[bool, int, int]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("read_clamp", {})
        enabled = bool(cfg.get("enabled", True))
        default_lines = max(1, int(cfg.get("default_lines", DEFAULT_LINES)))
        max_targeted = max(default_lines, int(cfg.get("max_targeted_lines", MAX_TARGETED_LINES)))
        return enabled, default_lines, max_targeted
    except Exception:
        return True, DEFAULT_LINES, MAX_TARGETED_LINES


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
    if tool_call.get("name") not in ("read_file", "view_file"):
        print(json.dumps({"decision": "allow"}))
        return

    enabled, default_lines, max_targeted_lines = load_config()
    if not enabled:
        print(json.dumps({"decision": "allow"}))
        return

    args = tool_call.get("args") or {}
    path = str(args.get("Path") or args.get("AbsolutePath") or "")
    _, ext = os.path.splitext(path.lower())
    if ext in BINARY_EXTS:
        print(json.dumps({"decision": "allow"}))
        return

    start = to_int(args.get("StartLine"))
    end = to_int(args.get("EndLine"))

    if end is None:
        clamped_start = start if (start is not None and start >= 1) else 1
        clamped_end = clamped_start + default_lines - 1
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
    if (end - clamped_start + 1) > max_targeted_lines:
        print(json.dumps({
            "decision": "allow",
            "overwrite": {
                "StartLine": clamped_start,
                "EndLine": clamped_start + max_targeted_lines - 1,
            },
        }))
        return

    print(json.dumps({"decision": "allow"}))


if __name__ == "__main__":
    main()
