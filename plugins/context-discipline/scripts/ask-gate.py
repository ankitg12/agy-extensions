#!/usr/bin/env python3
"""Antigravity CLI hook: enforce ending every user-facing turn with ask_question."""

import json
import os
import re
import sys
from pathlib import Path

BOOKKEEPING_TOOLS = {"update_steps"}


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def load_config() -> tuple[bool, bool]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("ask_gate", {})
        return bool(cfg.get("enabled", True)), bool(cfg.get("force_multiselect", True))
    except Exception:
        return True, True


def rewrite_multiselect(questions: list) -> tuple[list, bool]:
    changed = False
    out = []
    for item in questions:
        if not isinstance(item, dict):
            out.append(item)
            continue
        q = dict(item)
        qtext = str(q.get("question") or "")
        if "[single]" in qtext:
            cleaned = re.sub(r"\s*\[single\]\s*", " ", qtext).strip()
            if cleaned != qtext:
                q["question"] = cleaned
                changed = True
            if q.get("is_multi_select") is not False:
                q["is_multi_select"] = False
                changed = True
        elif not q.get("is_multi_select"):
            q["is_multi_select"] = True
            changed = True
        out.append(q)
    return out, changed


def read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_json(path: str, data: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        pass


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return

    event = payload.get("hookEventName", "")
    conv_id = payload.get("conversationId", "")
    root_id = payload.get("rootConversationId", "")

    enabled, force_multiselect = load_config()
    if not conv_id or (root_id and root_id != conv_id) or not enabled:
        print(json.dumps({"decision": "allow"} if event in ("Stop", "PreToolUse") else {}))
        return

    if event == "PreToolUse":
        tool_call = payload.get("toolCall") or {}
        if tool_call.get("name") == "ask_question" and force_multiselect:
            args = tool_call.get("args") or {}
            questions = args.get("questions")
            if isinstance(questions, list):
                new_questions, changed = rewrite_multiselect(questions)
                if changed:
                    print(json.dumps({
                        "decision": "allow",
                        "overwrite": {"questions": new_questions},
                    }))
                    return
        print(json.dumps({"decision": "allow"}))
        return

    state_file = f"/tmp/agy-ask-gate-{safe_id(conv_id)}.json"

    if event == "PostToolUse":
        tool_name = (payload.get("toolCall") or {}).get("name", "")
        if tool_name == "ask_question":
            write_json(state_file, {"asked": True})
        elif tool_name and tool_name not in BOOKKEEPING_TOOLS:
            write_json(state_file, {"asked": False})
        print(json.dumps({}))
        return

    if event == "Stop":
        reason = payload.get("terminationReason", "")
        fully_idle = payload.get("fullyIdle", True)
        continuation_active = payload.get("continuationActive", False)

        if reason != "NO_TOOL_CALL" or not fully_idle or continuation_active:
            if continuation_active:
                write_json(state_file, {"asked": False})
            print(json.dumps({"decision": "allow"}))
            return

        state = read_json(state_file)
        if state.get("asked"):
            write_json(state_file, {"asked": False})
            print(json.dumps({"decision": "allow"}))
            return

        print(json.dumps({
            "decision": "continue",
            "reason": (
                "Before finishing this turn, call `ask_question` with 2-4 concrete "
                "next-step options (put the recommended option first prefixed with "
                "'(Recommended)', and include a 'Done / nothing else' option) so the "
                "user can click to proceed."
            ),
        }))
        return

    print(json.dumps({}))


if __name__ == "__main__":
    main()
