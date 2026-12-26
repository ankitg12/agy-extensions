#!/usr/bin/env python3
"""Antigravity CLI hook: hard reuse-freeze gate mirroring OMP reuse-freeze.ts."""

import contextlib
import fcntl
import json
import os
import re
import sys
from pathlib import Path

HOOK_DIR = str(Path(__file__).resolve().parent)
if HOOK_DIR not in sys.path:
    sys.path.insert(0, HOOK_DIR)

from turn_state import (  # noqa: E402
    clear_state,
    last_user_input_step,
    read_state,
    write_state,
)
from turn_state import state_path as _state_path  # noqa: E402

REUSE_RE = re.compile(r"^\s*/reuse(?:\s|$)", re.IGNORECASE)
REUSE_MARKER = "Enter **context-reuse mode**"
ALLOWED_TOOLS = {"ask_question", "update_steps"}
SKILL_PATH = os.path.realpath(
    os.path.expanduser("~/.gemini/config/skills/reuse/SKILL.md")
)


def state_path(conv_id: str) -> str:
    return _state_path("reuse-freeze", conv_id)


def is_reuse_prompt(text) -> bool:
    if not isinstance(text, str):
        return False
    return bool(REUSE_RE.search(text)) or (REUSE_MARKER in text)


OF_THESE_RE = re.compile(r"(\d+)\s+of\s+(?:these|them|the above)", re.IGNORECASE)
NOOP_SELECTION_RE = re.compile(
    r"^(?:\(recommended\)\s*)?(?:user skipped|wrap up\s*/\s*close session|done\s*/\s*nothing else)$",
    re.IGNORECASE,
)


def _extract_answer_lines(raw: str) -> list[str]:
    answers: list[str] = []
    for line in raw.splitlines():
        m = re.match(r"^\s*A\d+:\s*(.+?)\s*$", line)
        if m:
            answers.append(m.group(1).strip())
    return answers


def _is_noop_selection(payload: dict) -> bool:
    """True when ask_question result is strictly skip / wrap-up / done."""
    raw = payload.get("result")
    if not isinstance(raw, str) or not raw.strip():
        return False
    answers = _extract_answer_lines(raw)
    if not answers:
        return False
    return all(bool(NOOP_SELECTION_RE.match(a)) for a in answers)


def _extract_question_options(payload: dict) -> list[str]:
    args = (payload.get("toolCall") or {}).get("args") or {}
    questions = args.get("questions")
    if isinstance(questions, str):
        with contextlib.suppress(Exception):
            questions = json.loads(questions)
    if not isinstance(questions, list):
        return []
    options: list[str] = []
    for q in questions:
        opts = q.get("options") if isinstance(q, dict) else None
        if isinstance(opts, list):
            options.extend(o.strip() for o in opts if isinstance(o, str) and o.strip())
    return options


def _selected_option_count(payload: dict) -> int:
    """Count selected non-noop options from an ask_question PostToolUse payload."""
    n = _selection_count(json.dumps(payload, ensure_ascii=False))
    raw = payload.get("result")
    if not isinstance(raw, str) or not raw.strip():
        return n
    answers = _extract_answer_lines(raw)
    remaining_text = "\n".join(answers) if answers else raw
    matched = 0
    for opt in sorted(_extract_question_options(payload), key=len, reverse=True):
        if opt in remaining_text:
            remaining_text = remaining_text.replace(opt, "", 1)
            if not NOOP_SELECTION_RE.match(opt):
                matched += 1
    return max(n, matched)


@contextlib.contextmanager
def _state_lock(path: str):
    """Serialize read-modify-write updates across parallel PostToolUse calls."""
    lock_path = f"{path}.lock"
    fd = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _selection_count(text: str) -> int:
    """Selected-option count from a selection signal (floor handled by caller)."""
    n = 0
    m = OF_THESE_RE.search(text)
    if m:
        n = max(n, int(m.group(1)))
    n = max(n, text.count("☑"))
    return n


def _handle_stop(payload: dict, path: str) -> dict:
    state = read_state(path)
    fully_idle = payload.get("fullyIdle", True)
    disarmed_step = state.get("disarmed_user_step")
    await_search = state.get("await_search", False)
    if state.get("disarmed_in_turn") and not fully_idle:
        write_state(
            path,
            {
                "armed": False,
                "disarmed_in_turn": True,
                "disarmed_user_step": disarmed_step,
                "await_search": await_search,
            },
        )
    elif disarmed_step is not None:
        write_state(
            path,
            {
                "armed": False,
                "disarmed_in_turn": False,
                "disarmed_user_step": disarmed_step,
                "await_search": await_search,
            },
        )
    else:
        clear_state(path)
    return {"decision": "allow"}


def _handle_pre_invocation(payload: dict, path: str) -> dict:
    if not is_reuse_prompt(payload.get("lastUserInput", "")):
        state = read_state(path)
        pending = state.get("await_search")
        if pending:
            # Typed selection ("5 of these" / ☑ lines) may raise the count;
            # a plain follow-up must not wipe the post-selection gate.
            n = _selection_count(str(payload.get("lastUserInput", "")))
            if n > int(pending):
                state["await_search"] = n
                write_state(path, state)
            return {}
        clear_state(path)
        return {}
    state = read_state(path)
    cur_user_step = last_user_input_step(payload.get("transcriptPath"))
    disarmed_step = state.get("disarmed_user_step")
    if cur_user_step is not None and disarmed_step == cur_user_step:
        return {}
    if state.get("disarmed_in_turn") and (cur_user_step is None or disarmed_step is None):
        return {}
    write_state(
        path,
        {
            "armed": True,
            "disarmed_in_turn": False,
            "armed_user_step": cur_user_step,
        },
    )
    return {}


def _handle_post_tool_use(payload: dict, path: str) -> dict:
    tool_name = (payload.get("toolCall") or {}).get("name", "")
    if tool_name == "ask_question":
        with _state_lock(path):
            state = read_state(path)
            if state.get("armed"):
                user_step = state.get("armed_user_step")
                if user_step is None:
                    user_step = last_user_input_step(payload.get("transcriptPath"))
                next_state: dict = {
                    "armed": False,
                    "disarmed_in_turn": True,
                    "disarmed_user_step": user_step,
                }
                if not _is_noop_selection(payload):
                    # Selection made: >=1 search_web required, one per selected
                    # option when countable (DRW gate, mirrors reuse-drw-gate.ts).
                    next_state["await_search"] = max(1, _selected_option_count(payload))
                write_state(path, next_state)
    elif tool_name == "search_web":
        with _state_lock(path):
            state = read_state(path)
            if state.get("await_search"):
                remaining = int(state["await_search"]) - 1
                if remaining > 0:
                    state["await_search"] = remaining
                else:
                    state = {k: v for k, v in state.items() if k != "await_search"}
                write_state(path, state)
    return {}


def _handle_pre_tool_use(payload: dict, path: str) -> dict:
    state = read_state(path)
    tool_call = payload.get("toolCall") or {}
    tool_name = tool_call.get("name", "")
    if not state.get("armed"):
        if (
            state.get("await_search")
            and tool_name != "search_web"
            and tool_name not in ALLOWED_TOOLS
            and os.environ.get("AGY_SKIP_REUSE_DRW_GATE") != "1"
        ):
            remaining = int(state["await_search"])
            return {
                "decision": "deny",
                "reason": (
                    f"reuse-drw-gate: a reuse selection was just made. {remaining} web "
                    "search(es) still required — at least one per selected option "
                    "(DRW = web-search first). For EACH selected option: search_web for "
                    "an established/Lindy tool, check ~/Notes/tools-manifest.md plus topic "
                    "files, ~/tools/, ~/.local/bin, and state the reuse/extend/build "
                    "verdict per option. Re-issue this call only after the searches."
                ),
            }
        return {"decision": "allow"}
    if tool_name in ALLOWED_TOOLS:
        return {"decision": "allow"}

    if tool_name == "read_file":
        arg_path = (tool_call.get("args") or {}).get("Path", "")
        if arg_path and os.path.realpath(os.path.expanduser(str(arg_path))) == SKILL_PATH:
            return {"decision": "allow"}

    return {
        "decision": "deny",
        "reason": (
            "reuse-freeze: context-reuse mode is active. Work strictly from warm "
            "context and present options via ask_question (freeze lifts once "
            "ask_question completes)."
        ),
    }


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
        out = {}
    elif event == "Stop":
        out = _handle_stop(payload, path)
    elif event == "PreInvocation":
        out = _handle_pre_invocation(payload, path)
    elif event == "PostToolUse":
        out = _handle_post_tool_use(payload, path)
    elif event == "PreToolUse":
        out = _handle_pre_tool_use(payload, path)
    else:
        out = {}
    print(json.dumps(out))


if __name__ == "__main__":
    main()
