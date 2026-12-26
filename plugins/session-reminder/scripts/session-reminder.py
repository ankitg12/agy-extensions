#!/usr/bin/env python3
"""Antigravity CLI PostInvocation hook: config-driven periodic session reminders."""

import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_REMINDERS = [
    {
        "name": "lsq-log",
        "interval_minutes": 10,
        "message": (
            "10m checkpoint: append a concise 1-line Logseq journal entry for meaningful "
            "work since the last log via `lsq -a \"<agent> [<host>:<id8>] — <summary>\"` "
            "only (never edit journal files directly)."
        ),
    }
]


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def load_reminders() -> list[dict]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if "reminders" in data and isinstance(data["reminders"], list):
            return [r for r in data["reminders"] if isinstance(r, dict)]
    except Exception:
        pass
    return DEFAULT_REMINDERS


def read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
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
        print(json.dumps({}))
        return

    conv_id = payload.get("conversationId", "")
    if not conv_id:
        print(json.dumps({}))
        return

    reminders = load_reminders()
    if not reminders:
        print(json.dumps({}))
        return

    now = float(os.environ.get("AGY_NOW_TS") or time.time())
    state_file = f"/tmp/agy-session-reminder-{safe_id(conv_id)}.json"
    state = read_json(state_file)
    dirty = False
    due_messages = []

    for r in reminders:
        name = str(r.get("name") or "").strip()
        msg = str(r.get("message") or "").strip()
        try:
            interval_s = float(r.get("interval_minutes", 0)) * 60.0
        except Exception:
            continue
        if not name or not msg or interval_s <= 0:
            continue

        last = state.get(name)
        if not isinstance(last, (int, float)):
            state[name] = now
            dirty = True
            continue

        if now - last >= interval_s:
            due_messages.append(msg)
            state[name] = now
            dirty = True

    if dirty:
        write_json(state_file, state)

    if due_messages:
        print(json.dumps({
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "\n".join(due_messages),
                        "metadata": {"source": "session-reminder"},
                    }
                }
            ]
        }))
        return

    print(json.dumps({}))


if __name__ == "__main__":
    main()
