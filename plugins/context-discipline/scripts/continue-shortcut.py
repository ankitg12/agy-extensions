#!/usr/bin/env python3
"""Antigravity CLI hook: map '.' and 'c' to continue, mirroring OMP continueShortcuts."""

import json
import os
import sys
from pathlib import Path

HOOK_DIR = str(Path(__file__).resolve().parent)
if HOOK_DIR not in sys.path:
    sys.path.insert(0, HOOK_DIR)

from turn_state import claim_user_turn  # noqa: E402

DEFAULT_SHORTCUTS = [".", "c"]
DEFAULT_PROMPT = (
    "User submitted the continue shortcut ('{shortcut}'). "
    "Resume work on the user's most recent intent from where you left off. "
    "Re-read the recent messages to confirm what the user asked for last; "
    "if their latest request supersedes earlier plans, follow the latest request. "
    "If there is nothing left to do, say so briefly instead of inventing further work."
)


def load_config() -> tuple[bool, list[str], str]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("continue_shortcut", {})
        enabled = bool(cfg.get("enabled", True))
        raw_shortcuts = cfg.get("shortcuts", DEFAULT_SHORTCUTS)
        shortcuts = [s for s in raw_shortcuts if isinstance(s, str) and s.strip()]
        prompt = cfg.get("prompt") if isinstance(cfg.get("prompt"), str) and cfg.get("prompt").strip() else DEFAULT_PROMPT
        return enabled, shortcuts or DEFAULT_SHORTCUTS, prompt
    except Exception:
        return True, DEFAULT_SHORTCUTS, DEFAULT_PROMPT


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return

    if payload.get("hookEventName") != "PreInvocation":
        print(json.dumps({}))
        return

    # Gate on turn start so we inject once per turn, not after every tool call.
    if payload.get("invocationNum", 0) != 0:
        print(json.dumps({}))
        return

    enabled, shortcuts, prompt_tpl = load_config()
    if not enabled:
        print(json.dumps({}))
        return

    raw = payload.get("lastUserInput", "")
    if not isinstance(raw, str):
        print(json.dumps({}))
        return

    text = raw.strip()
    if text not in shortcuts:
        print(json.dumps({}))
        return

    if not claim_user_turn("continue-shortcut", payload):
        print(json.dumps({}))
        return

    msg = prompt_tpl.replace("{shortcut}", text)
    print(
        json.dumps(
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": msg,
                            "metadata": {"source": "continue-shortcut"},
                        }
                    }
                ]
            }
        )
    )


if __name__ == "__main__":
    main()
