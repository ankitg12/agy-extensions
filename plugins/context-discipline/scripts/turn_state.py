"""Shared turn-state & transcript USER_INPUT step-tracking helpers for agy hooks.

Why this exists:
In Antigravity CLI, background-task wakeups (e.g. a finishing subagent or timer)
trigger a fresh `PreInvocation` with `invocationNum == 0` while `lastUserInput`
still holds the previous user prompt and NO new `USER_INPUT` step was appended
to `transcriptPath`. Gating solely on `invocationNum == 0` + `lastUserInput`
causes one-shot hooks (`reuse-freeze`, `continue-shortcut`, `magic-keywords`) to
re-fire on wakeups. Tracking the latest `USER_INPUT` `step_index` prevents that.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def state_path(namespace: str, conv_id: str, *, state_dir: str = "/tmp") -> str:
    return os.path.join(state_dir, f"agy-{namespace}-{safe_id(conv_id)}.json")


def read_state(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(path: str, data: dict[str, Any]) -> None:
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


def last_user_input_step(transcript_path: Any) -> int | None:
    """Return step_index of the latest USER_INPUT transcript entry, or None."""
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    last_step: int | None = None
    try:
        with open(transcript_path, encoding="utf-8") as f:
            for line in f:
                if '"USER_INPUT"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "USER_INPUT":
                    idx = obj.get("step_index")
                    if isinstance(idx, int):
                        last_step = idx
    except Exception:
        return None
    return last_step


def claim_user_turn(namespace: str, payload: dict[str, Any]) -> bool:
    """Return True once per distinct USER_INPUT step; False on background wakeups.

    Falls back to True when no transcriptPath / USER_INPUT step is available so
    callers without transcripts remain backward-compatible.
    """
    user_step = last_user_input_step(payload.get("transcriptPath"))
    if user_step is None:
        return True
    conv_id = str(payload.get("conversationId") or "default")
    path = state_path(namespace, conv_id)
    state = read_state(path)
    if state.get("last_fired_user_step") == user_step:
        return False
    write_state(path, {"last_fired_user_step": user_step})
    return True


def rearm_on_compaction(conv_id: str, *, state_dir: str | None = None) -> list[str]:
    """Re-arm per-session hook gates whose prior reminders were dropped by /compact.

    Resets reminder/dedup latches while preserving monotonic transcript step cursors
    (`last_fired_user_step`, `disarmed_user_step`), time-based reminders, and UI pane state.
    Returns the list of re-armed hook namespaces.
    """
    base_dir = state_dir or "/tmp"
    rearmed: list[str] = []

    ttsr_path = state_path("ttsr", conv_id, state_dir=base_dir)
    if os.path.exists(ttsr_path):
        ttsr = read_state(ttsr_path)
        if ttsr.get("fired_at") or ttsr.get("drw_warned_paths"):
            write_state(
                ttsr_path,
                {
                    "fired_at": {},
                    "turn_index": int(ttsr.get("turn_index") or 0),
                    "last_user_step": ttsr.get("last_user_step"),
                    "last_search_web_ts": float(ttsr.get("last_search_web_ts") or 0.0),
                    "drw_warned_paths": [],
                },
            )
            rearmed.append("ttsr-tool-gate")

    ask_path = state_path("ask-gate", conv_id, state_dir=base_dir)
    if os.path.exists(ask_path):
        ask = read_state(ask_path)
        if ask.get("asked") or ask.get("nudged"):
            write_state(ask_path, {"asked": False, "nudged": False})
            rearmed.append("ask-gate")

    reuse_path = state_path("reuse-freeze", conv_id, state_dir=base_dir)
    if os.path.exists(reuse_path):
        reuse = read_state(reuse_path)
        if reuse.get("armed") or reuse.get("disarmed_in_turn"):
            new_reuse: dict[str, Any] = {"armed": False, "disarmed_in_turn": False}
            if reuse.get("disarmed_user_step") is not None:
                new_reuse["disarmed_user_step"] = reuse["disarmed_user_step"]
            write_state(reuse_path, new_reuse)
            rearmed.append("reuse-freeze")

    return rearmed
