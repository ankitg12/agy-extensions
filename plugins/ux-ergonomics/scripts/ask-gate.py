#!/usr/bin/env python3
"""Antigravity CLI hook: enforce ending every user-facing turn with ask_question."""

import json
import os
import re
import sys
from pathlib import Path

HOOK_DIR = str(Path(__file__).resolve().parent)
if HOOK_DIR not in sys.path:
    sys.path.insert(0, HOOK_DIR)

from turn_state import state_path, update_state  # noqa: E402

BOOKKEEPING_TOOLS = {"update_steps"}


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


def _handle_pre_tool_use(payload: dict, force_multiselect: bool) -> dict:
    tool_call = payload.get("toolCall") or {}
    if tool_call.get("name") == "ask_question" and force_multiselect:
        questions = (tool_call.get("args") or {}).get("questions")
        if isinstance(questions, list):
            new_questions, changed = rewrite_multiselect(questions)
            if changed:
                return {"decision": "allow", "overwrite": {"questions": new_questions}}
    return {"decision": "allow"}


def _handle_post_tool_use(payload: dict, state_file: str) -> dict:
    tool_name = (payload.get("toolCall") or {}).get("name", "")
    if tool_name == "ask_question":
        update_state(state_file, lambda _s: {"asked": True, "nudged": False})
    elif tool_name and tool_name not in BOOKKEEPING_TOOLS:
        update_state(state_file, lambda s: {"asked": False, "nudged": bool(s.get("nudged"))})
    return {}


def _handle_stop(payload: dict, state_file: str) -> dict:
    reason = payload.get("terminationReason", "")
    fully_idle = payload.get("fullyIdle", True)
    continuation_active = payload.get("continuationActive", False)

    if reason != "NO_TOOL_CALL" or not fully_idle:
        if not continuation_active:
            update_state(state_file, lambda _s: {"asked": False, "nudged": False})
        return {"decision": "allow"}

    should_nudge = False

    def _on_stop(state: dict) -> dict:
        nonlocal should_nudge
        if state.get("asked") or (continuation_active and state.get("nudged")):
            return {"asked": False, "nudged": False}
        should_nudge = True
        return {"asked": False, "nudged": True}

    update_state(state_file, _on_stop)
    if not should_nudge:
        return {"decision": "allow"}
    return {
        "decision": "continue",
        "reason": (
            "Before finishing this turn, call `ask_question` with 2-4 concrete "
            "next-step options (put the recommended option first prefixed with "
            "'(Recommended)', and include a 'Done / nothing else' option) so the "
            "user can click to proceed."
        ),
    }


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
        print(json.dumps(_handle_pre_tool_use(payload, force_multiselect)))
        return

    state_file = state_path("ask-gate", conv_id)
    if event == "PostToolUse":
        print(json.dumps(_handle_post_tool_use(payload, state_file)))
        return
    if event == "Stop":
        print(json.dumps(_handle_stop(payload, state_file)))
        return
    print(json.dumps({}))


if __name__ == "__main__":
    main()
