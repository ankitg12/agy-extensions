#!/usr/bin/env python3
"""Antigravity CLI PostInvocation hook: one-shot wrap-up nudge at token ceiling."""

import json
import os
import re
import sys
from pathlib import Path

DEFAULT_ALERT_TOKENS = 125_000
DEFAULT_RESET_TOKENS = 115_000


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def load_thresholds() -> tuple[int, int]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        ctx_cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("context", {})
        alert = int(ctx_cfg.get("alert_tokens", DEFAULT_ALERT_TOKENS))
        reset = int(ctx_cfg.get("reset_tokens", DEFAULT_RESET_TOKENS))
        return alert, reset
    except Exception:
        return DEFAULT_ALERT_TOKENS, DEFAULT_RESET_TOKENS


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
        print(json.dumps({}))
        return

    conv_id = payload.get("conversationId", "")
    if not conv_id:
        print(json.dumps({}))
        return

    sid = safe_id(conv_id)
    ctx_file = f"/tmp/agy-ctx-{sid}.json"
    warn_file = f"/tmp/agy-ctx-warned-{sid}.json"

    ctx = read_json(ctx_file)
    tokens = ctx.get("total_input_tokens")
    if not isinstance(tokens, (int, float)):
        print(json.dumps({}))
        return

    tok_i = int(tokens)
    alert_tokens, reset_tokens = load_thresholds()
    warn_state = read_json(warn_file)

    if tok_i < reset_tokens:
        if warn_state.get("warned"):
            write_json(warn_file, {"warned": False})
        print(json.dumps({}))
        return

    if tok_i >= alert_tokens and not warn_state.get("warned"):
        true_pct = ctx.get("true_percentage")
        pct_str = f" ({true_pct:.1f}% of window)" if isinstance(true_pct, (int, float)) else ""
        write_json(warn_file, {"warned": True, "tokens": tok_i})
        print(json.dumps({
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            f"Context usage reached {tok_i:,} / {alert_tokens:,} tokens{pct_str}. "
                            "Finish the current step concisely without extra reads and "
                            "explicitly remind the user to run /compact."
                        ),
                        "metadata": {"source": "ctx-guard"},
                    }
                }
            ]
        }))
        return

    print(json.dumps({}))


if __name__ == "__main__":
    main()
