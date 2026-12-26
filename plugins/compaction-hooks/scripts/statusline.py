#!/usr/bin/env python3
"""Antigravity CLI stacked statusLine: token-threshold context alert + reuse-freeze badge."""

import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_WARN_TOKENS = 100_000
DEFAULT_ALERT_TOKENS = 125_000


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def load_context_config() -> tuple[int, int, bool]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        ctx_cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("context", {})
        warn = int(ctx_cfg.get("warn_tokens", DEFAULT_WARN_TOKENS))
        alert = int(ctx_cfg.get("alert_tokens", DEFAULT_ALERT_TOKENS))
        if "statusline_badge" in ctx_cfg:
            show_badge = bool(ctx_cfg.get("statusline_badge"))
        else:
            show_badge = not bool(str(ctx_cfg.get("auto_compact_override") or "").strip())
        return warn, alert, show_badge
    except Exception:
        return DEFAULT_WARN_TOKENS, DEFAULT_ALERT_TOKENS, True


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


def write_ctx_snapshot(conv_id: str, ctx: dict, true_pct: float | None) -> None:
    if not conv_id:
        return
    tokens = ctx.get("total_input_tokens")
    if tokens is None and ctx.get("used_percentage") is None:
        return
    path = f"/tmp/agy-ctx-{safe_id(conv_id)}.json"
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "total_input_tokens": tokens,
                "context_window_size": ctx.get("context_window_size"),
                "true_percentage": true_pct,
                "agy_used_percentage": ctx.get("used_percentage"),
                "ts": time.time(),
            }, f)
        os.replace(tmp, path)
    except Exception:
        pass


def is_reuse_armed(conv_id: str) -> bool:
    if not conv_id:
        return False
    path = f"/tmp/agy-reuse-freeze-{safe_id(conv_id)}.json"
    try:
        with open(path, encoding="utf-8") as f:
            return bool(json.load(f).get("armed"))
    except Exception:
        return False


def format_context_badge(
    tokens: int | float | None,
    win: int | float | None,
    agy_pct: int | float | None,
    warn_tokens: int,
    alert_tokens: int,
) -> str | None:
    if not isinstance(tokens, (int, float)):
        return None
    tok_i = int(tokens)
    true_pct = (
        (float(tokens) / float(win)) * 100.0
        if isinstance(win, (int, float)) and win > 0
        else None
    )
    pct_suffix = (
        f" ({true_pct:.1f}% of {fmt_tokens(int(win))})"
        if true_pct is not None
        else ""
    )
    # agy computes used_percentage against its active auto-compaction ceiling.
    auto_compact_armed = isinstance(agy_pct, (int, float)) and float(agy_pct) >= 100.0
    if auto_compact_armed:
        return (
            f"\033[1;33m⚡ CTX {fmt_tokens(tok_i)}/{fmt_tokens(alert_tokens)}"
            f"{pct_suffix} — auto-compact next turn\033[0m"
        )
    if tok_i >= alert_tokens:
        return (
            f"\033[1;31m⚠ CTX {fmt_tokens(tok_i)}/{fmt_tokens(alert_tokens)}"
            f"{pct_suffix} — run /compact\033[0m"
        )
    if tok_i >= warn_tokens:
        return (
            f"\033[33mctx {fmt_tokens(tok_i)}/{fmt_tokens(alert_tokens)}"
            f"{pct_suffix}\033[0m"
        )
    return None


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return

    conv_id = payload.get("conversation_id") or payload.get("session_id") or ""
    ctx = payload.get("context_window") or {}
    tokens = ctx.get("total_input_tokens")
    win = ctx.get("context_window_size")
    agy_pct = ctx.get("used_percentage")

    true_pct = None
    if isinstance(tokens, (int, float)) and isinstance(win, (int, float)) and win > 0:
        true_pct = (float(tokens) / float(win)) * 100.0

    write_ctx_snapshot(conv_id, ctx, true_pct)

    warn_tokens, alert_tokens, show_ctx_badge = load_context_config()
    parts = []

    if show_ctx_badge:
        ctx_badge = format_context_badge(tokens, win, agy_pct, warn_tokens, alert_tokens)
        if ctx_badge:
            parts.append(ctx_badge)

    if is_reuse_armed(conv_id):
        parts.append("\033[1;36m🔒 REUSE-FREEZE\033[0m")

    if parts:
        print("  │  ".join(parts))


if __name__ == "__main__":
    main()
