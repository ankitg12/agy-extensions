#!/usr/bin/env python3
"""Antigravity CLI PostInvocation hook: post-compaction hook re-arming and summary viewer.

Detects compaction drops using token telemetry written by ``statusline.py``
(``/tmp/agy-ctx-<conv>.json``), resets once-per-session hook latches via
``turn_state.rearm_on_compaction()``, extracts the latest untruncated CHECKPOINT
summary from ``transcript_full.jsonl`` into ``/tmp/agy-tool-outputs/``, pops it
in the WezTerm viewer pane, and injects a compact 2-line status banner.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from turn_state import read_state as read_json  # noqa: E402
from turn_state import rearm_on_compaction, safe_id  # noqa: E402
from turn_state import write_state as write_json  # noqa: E402

DEFAULT_COMPACT_MIN_PREV_TOKENS = 25_000
DEFAULT_COMPACT_DROP_RATIO = 0.65
DEFAULT_COMPACTION_WEZTERM_POPUP = True
DEFAULT_COMPACTION_SPILL_DIR = Path("/tmp/agy-tool-outputs")


def load_config() -> dict:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    ctx_cfg: dict = {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("context"), dict):
            ctx_cfg = raw["context"]
    except Exception:
        pass

    compaction_wezterm_popup = bool(
        ctx_cfg.get("compaction_wezterm_popup", DEFAULT_COMPACTION_WEZTERM_POPUP)
    )
    compaction_spill_dir = Path(
        os.path.expanduser(
            str(ctx_cfg.get("compaction_spill_dir", DEFAULT_COMPACTION_SPILL_DIR))
        )
    )
    return {
        "compaction_wezterm_popup": compaction_wezterm_popup,
        "compaction_spill_dir": compaction_spill_dir,
    }


def resolve_transcript_path(payload: dict, sid: str) -> Path:
    transcript = payload.get("transcriptPath")
    if isinstance(transcript, str) and transcript.strip():
        p = Path(os.path.expanduser(transcript.strip()))
        if p.name == "transcript_full.jsonl":
            compact = p.with_name("transcript.jsonl")
            if compact.is_file():
                return compact
        return p
    artifact_dir = payload.get("artifactDirectoryPath")
    if isinstance(artifact_dir, str) and artifact_dir.strip():
        base = Path(os.path.expanduser(artifact_dir.strip()))
    else:
        base = Path.home() / ".gemini" / "antigravity-cli" / "brain" / sid
    return base / ".system_generated" / "logs" / "transcript.jsonl"


def _read_last_checkpoint_content(path: Path) -> str | None:
    if not path.is_file():
        return None
    last_line: str | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"CHECKPOINT"' in line:
                    last_line = line
    except OSError:
        return None
    if not last_line:
        return None
    try:
        obj = json.loads(last_line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or obj.get("type") != "CHECKPOINT":
        return None
    content = obj.get("content")
    return content.strip() if isinstance(content, str) and content.strip() else None


def extract_latest_checkpoint_summary(transcript_path: Path) -> str | None:
    """Return the latest untruncated CHECKPOINT content from transcript_full.jsonl (fallback: transcript.jsonl)."""
    candidates: list[Path] = []
    full = transcript_path.with_name("transcript_full.jsonl")
    if full != transcript_path:
        candidates.append(full)
    candidates.append(transcript_path)

    for path in candidates:
        content = _read_last_checkpoint_content(path)
        if content:
            return content
    return None


def _format_k(tokens: int) -> str:
    if tokens >= 1000:
        return f"{round(tokens / 1000)}k"
    return str(tokens)


def write_compaction_summary_md(
    *,
    conv_id: str,
    prev_tokens: int,
    tok_i: int,
    rearmed: list[str],
    summary_text: str,
    spill_dir: Path = DEFAULT_COMPACTION_SPILL_DIR,
) -> Path | None:
    """Write a readable compaction summary Markdown file for clicking or WezTerm viewing."""
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        out_path = spill_dir / f"{safe_id(conv_id)[:8]}-compaction-{int(time.time())}.md"
        drop_str = f"{prev_tokens:,} → {tok_i:,}" if prev_tokens > 0 else f"{tok_i:,}"
        rearmed_str = ", ".join(rearmed) if rearmed else "none"
        body = (
            "# Compaction Summary\n\n"
            f"> **Tokens:** {drop_str} · **Re-armed:** {rearmed_str}\n\n"
            f"{summary_text}\n"
        )
        out_path.write_text(body, encoding="utf-8")
        return out_path
    except Exception:
        return None


def _notify_compaction_pane(summary_md: Path, conv_id: str) -> bool:
    """Display the compaction summary in the per-conversation WezTerm viewer pane."""
    if os.environ.get("AGY_NO_WEZTERM_POPUP") or not os.environ.get("WEZTERM_PANE"):
        return False
    try:
        from agy_viewer import notify_search_result

        return bool(notify_search_result(summary_md, conv_id))
    except Exception:
        return False


def inject_message(text: str) -> dict:
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": text,
                    "metadata": {"source": "post-compact"},
                }
            }
        ]
    }


def _handle_compaction(
    *,
    conv_id: str,
    base_dir: str,
    state_file: str,
    prev_tokens: int,
    tok_i: int,
    transcript_path: Path,
    cfg: dict,
) -> dict:
    rearmed = rearm_on_compaction(conv_id, state_dir=base_dir)
    write_json(state_file, {"tokens": tok_i})

    summary_md: Path | None = None
    summary_text = extract_latest_checkpoint_summary(transcript_path)
    if summary_text:
        summary_md = write_compaction_summary_md(
            conv_id=conv_id,
            prev_tokens=prev_tokens,
            tok_i=tok_i,
            rearmed=rearmed,
            summary_text=summary_text,
            spill_dir=cfg["compaction_spill_dir"],
        )
        if summary_md is not None and cfg["compaction_wezterm_popup"]:
            _notify_compaction_pane(summary_md, conv_id)

    drop_str = (
        f"{_format_k(prev_tokens)} → {_format_k(tok_i)}"
        if prev_tokens > 0
        else _format_k(tok_i)
    )
    rearmed_str = ", ".join(rearmed) if rearmed else "none"
    summary_part = (
        f" · **Summary:** [{summary_md.name}](file://{summary_md})"
        if summary_md is not None
        else ""
    )
    banner = (
        f"> **Compacted:** {drop_str} tokens · **Re-armed:** {rearmed_str}{summary_part}"
    )
    return inject_message(
        f"Context compacted ({tok_i:,} tokens). Open your next reply with this exact "
        f"banner verbatim:\n{banner}"
    )


def evaluate(payload: dict, *, state_dir: str | None = None) -> dict:
    conv_id = payload.get("conversationId", "")
    if not conv_id:
        return {}

    sid = safe_id(conv_id)
    base_dir = state_dir or os.environ.get("AGY_CTX_STATE_DIR") or "/tmp"
    ctx_file = os.path.join(base_dir, f"agy-ctx-{sid}.json")
    state_file = os.path.join(base_dir, f"agy-post-compact-{sid}.json")

    ctx = read_json(ctx_file)
    tokens = ctx.get("total_input_tokens")
    if not isinstance(tokens, (int, float)):
        return {}

    tok_i = int(tokens)
    prev_state = read_json(state_file)
    prev_tokens = int(prev_state.get("tokens") or 0)

    compacted = (
        prev_tokens >= DEFAULT_COMPACT_MIN_PREV_TOKENS
        and tok_i <= int(prev_tokens * DEFAULT_COMPACT_DROP_RATIO)
    )
    if compacted:
        cfg = load_config()
        transcript_path = resolve_transcript_path(payload, sid)
        return _handle_compaction(
            conv_id=conv_id,
            base_dir=base_dir,
            state_file=state_file,
            prev_tokens=prev_tokens,
            tok_i=tok_i,
            transcript_path=transcript_path,
            cfg=cfg,
        )

    if tok_i != prev_tokens:
        write_json(state_file, {"tokens": tok_i})
    return {}


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return
    print(json.dumps(evaluate(payload)))


if __name__ == "__main__":
    main()
