#!/usr/bin/env python3
"""Antigravity CLI hook: hard reuse-freeze gate mirroring OMP reuse-freeze.ts."""

import json
import os
import re
import sys

REUSE_RE = re.compile(r"^\s*/reuse(?:\s|$)", re.IGNORECASE)
REUSE_MARKER = "Enter **context-reuse mode**"
ALLOWED_TOOLS = {"ask_question", "update_steps"}
SKILL_PATH = os.path.realpath(
    os.path.expanduser("~/.gemini/config/skills/reuse/SKILL.md")
)


def state_path(conv_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")
    return f"/tmp/agy-reuse-freeze-{safe_id}.json"


def is_reuse_prompt(text) -> bool:
    if not isinstance(text, str):
        return False
    return bool(REUSE_RE.search(text)) or (REUSE_MARKER in text)


def read_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(path: str, data: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        pass


def clear_state(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except Exception:
        pass


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return

    event = payload.get("hookEventName", "")
    conv_id = payload.get("conversationId", "")
    path = state_path(conv_id)

    if event == "SessionStart":
        clear_state(path)
        print(json.dumps({}))
        return

    if event == "Stop":
        clear_state(path)
        print(json.dumps({"decision": "allow"}))
        return

    if event == "PreInvocation":
        state = read_state(path)
        if state.get("disarmed_in_turn"):
            print(json.dumps({}))
            return
        if is_reuse_prompt(payload.get("lastUserInput", "")):
            write_state(path, {"armed": True, "disarmed_in_turn": False})
        else:
            clear_state(path)
        print(json.dumps({}))
        return

    if event == "PostToolUse":
        tool_name = (payload.get("toolCall") or {}).get("name", "")
        if tool_name == "ask_question":
            state = read_state(path)
            if state.get("armed"):
                write_state(path, {"armed": False, "disarmed_in_turn": True})
        print(json.dumps({}))
        return

    if event == "PreToolUse":
        state = read_state(path)
        if not state.get("armed"):
            print(json.dumps({"decision": "allow"}))
            return

        tool_call = payload.get("toolCall") or {}
        tool_name = tool_call.get("name", "")
        if tool_name in ALLOWED_TOOLS:
            print(json.dumps({"decision": "allow"}))
            return

        if tool_name == "read_file":
            arg_path = (tool_call.get("args") or {}).get("Path", "")
            if arg_path and os.path.realpath(os.path.expanduser(str(arg_path))) == SKILL_PATH:
                print(json.dumps({"decision": "allow"}))
                return

        print(json.dumps({
            "decision": "deny",
            "reason": (
                "reuse-freeze: context-reuse mode is active. Work strictly from warm "
                "context and present options via ask_question (freeze lifts once "
                "ask_question completes)."
            ),
        }))
        return

    print(json.dumps({}))


if __name__ == "__main__":
    main()
