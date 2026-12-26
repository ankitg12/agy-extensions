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

import contextlib
import fcntl
import json
import os
import re
from collections.abc import Callable, Generator
from typing import Any

PathLike = str | os.PathLike[str]


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def state_path(namespace: str, conv_id: str, *, state_dir: str = "/tmp") -> str:
    return os.path.join(state_dir, f"agy-{namespace}-{safe_id(conv_id)}.json")


@contextlib.contextmanager
def state_lock(path: PathLike) -> Generator[None]:
    """Serialize read-modify-write updates across concurrent hook invocations."""
    lock_path = f"{os.fspath(path)}.lock"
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


def read_state(path: PathLike) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(path: PathLike, data: dict[str, Any]) -> None:
    path_str = os.fspath(path)
    tmp = f"{path_str}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path_str)
    except Exception:
        pass


def update_state(
    path: PathLike,
    mutator: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Atomically read, mutate, and write a JSON state file under an exclusive flock.

    If *mutator* returns ``None``, the file is left untouched (no-op).
    """
    with state_lock(path):
        current = read_state(path)
        updated = mutator(current)
        if updated is not None:
            write_state(path, updated)
        return updated


def clear_state(path: PathLike) -> None:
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
    claimed = False

    def _claim(state: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal claimed
        if state.get("last_fired_user_step") == user_step:
            return None
        claimed = True
        return {"last_fired_user_step": user_step}

    update_state(path, _claim)
    return claimed


def _reset_ttsr(ttsr: dict[str, Any]) -> dict[str, Any] | None:
    if not (ttsr.get("fired_at") or ttsr.get("drw_warned_paths") or ttsr.get("pending_guidance")):
        return None
    return {
        "fired_at": {},
        "turn_index": int(ttsr.get("turn_index") or 0),
        "last_user_step": ttsr.get("last_user_step"),
        "last_search_web_ts": float(ttsr.get("last_search_web_ts") or 0.0),
        "drw_warned_paths": [],
        "pending_guidance": [],
    }


def _reset_ask(ask: dict[str, Any]) -> dict[str, Any] | None:
    if not (ask.get("asked") or ask.get("nudged")):
        return None
    return {"asked": False, "nudged": False}


def _reset_reuse(reuse: dict[str, Any]) -> dict[str, Any] | None:
    if not (reuse.get("armed") or reuse.get("disarmed_in_turn")):
        return None
    new_reuse: dict[str, Any] = {"armed": False, "disarmed_in_turn": False}
    if reuse.get("disarmed_user_step") is not None:
        new_reuse["disarmed_user_step"] = reuse["disarmed_user_step"]
    return new_reuse


_REARM_SPECS: tuple[
    tuple[str, str, Callable[[dict[str, Any]], dict[str, Any] | None]], ...
] = (
    ("ttsr", "ttsr-tool-gate", _reset_ttsr),
    ("ask-gate", "ask-gate", _reset_ask),
    ("reuse-freeze", "reuse-freeze", _reset_reuse),
)


def rearm_on_compaction(conv_id: str, *, state_dir: str | None = None) -> list[str]:
    """Re-arm per-session hook gates whose prior reminders were dropped by /compact.

    Resets reminder/dedup latches while preserving monotonic transcript step cursors
    (`last_fired_user_step`, `disarmed_user_step`), time-based reminders, and UI pane state.
    Returns the list of re-armed hook namespaces.
    """
    base_dir = state_dir or "/tmp"
    rearmed: list[str] = []
    for namespace, label, reset_fn in _REARM_SPECS:
        path = state_path(namespace, conv_id, state_dir=base_dir)
        if not os.path.exists(path):
            continue

        def _mutator(state: dict[str, Any], _fn=reset_fn, _label=label) -> dict[str, Any] | None:
            updated = _fn(state)
            if updated is not None:
                rearmed.append(_label)
            return updated

        update_state(path, _mutator)
    return rearmed
