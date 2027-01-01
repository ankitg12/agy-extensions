#!/usr/bin/env python3
"""Antigravity CLI PostInvocation hook: post-compaction hook re-arming and summary viewer.

Detects compaction primarily via new ``CHECKPOINT`` ``step_index`` entries in
``transcript.jsonl`` (works standalone without ``statusline.py``), with optional
token-drop enrichment/fallback from ``/tmp/agy-ctx-<conv>.json``. On compaction,
resets once-per-session hook latches via ``turn_state.rearm_on_compaction()``,
extracts the latest untruncated CHECKPOINT summary from ``transcript_full.jsonl``
into ``/tmp/agy-tool-outputs/``, pops it in the WezTerm viewer pane, and injects
a compact status banner.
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


def _read_last_checkpoint_record(path: Path) -> dict | None:
    if not path.is_file():
        return None
    last_obj: dict | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"CHECKPOINT"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "CHECKPOINT":
                    last_obj = obj
    except OSError:
        return None
    return last_obj


def _checkpoint_content(record: dict | None) -> str | None:
    if not record:
        return None
    content = record.get("content")
    return content.strip() if isinstance(content, str) and content.strip() else None


def _checkpoint_step(record: dict | None) -> int | None:
    if not record:
        return None
    step = record.get("step_index")
    return step if isinstance(step, int) and not isinstance(step, bool) else None


def extract_latest_checkpoint(transcript_path: Path) -> tuple[int | None, str | None]:
    """Return ``(step_index, content)`` for the latest CHECKPOINT across compact/full transcripts."""
    full = transcript_path.with_name("transcript_full.jsonl")
    compact_rec = _read_last_checkpoint_record(transcript_path)
    full_rec = _read_last_checkpoint_record(full) if full != transcript_path else None

    step = _checkpoint_step(compact_rec)
    if step is None:
        step = _checkpoint_step(full_rec)
    content = _checkpoint_content(full_rec) or _checkpoint_content(compact_rec)
    return step, content


def extract_latest_checkpoint_summary(transcript_path: Path) -> str | None:
    """Return the latest untruncated CHECKPOINT content from transcript_full.jsonl (fallback: transcript.jsonl)."""
    return extract_latest_checkpoint(transcript_path)[1]


def _format_k(tokens: int) -> str:
    if tokens >= 1000:
        return f"{round(tokens / 1000)}k"
    return str(tokens)


def _format_compaction_label(prev_tokens: int, tok_i: int | None, checkpoint_step: int | None) -> str:
    if tok_i is not None and prev_tokens > 0 and tok_i < prev_tokens:
        return f"{_format_k(prev_tokens)} → {_format_k(tok_i)} tokens"
    if checkpoint_step is not None:
        return f"checkpoint #{checkpoint_step}"
    if tok_i is not None:
        return f"{_format_k(tok_i)} tokens"
    return "session compacted"


def write_compaction_summary_md(
    *,
    conv_id: str,
    prev_tokens: int,
    tok_i: int | None,
    checkpoint_step: int | None = None,
    rearmed: list[str],
    summary_text: str,
    spill_dir: Path = DEFAULT_COMPACTION_SPILL_DIR,
) -> Path | None:
    """Write a readable compaction summary Markdown file for clicking or WezTerm viewing."""
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        out_path = spill_dir / f"{safe_id(conv_id)[:8]}-compaction-{int(time.time())}.md"
        if tok_i is not None and prev_tokens > 0:
            header_metric = f"**Tokens:** {prev_tokens:,} → {tok_i:,}"
        elif tok_i is not None:
            header_metric = f"**Tokens:** {tok_i:,}"
        else:
            header_metric = f"**Checkpoint:** #{checkpoint_step}" if checkpoint_step is not None else "**Compaction:** detected"
        rearmed_str = ", ".join(rearmed) if rearmed else "none"
        body = (
            "# Compaction Summary\n\n"
            f"> {header_metric} · **Re-armed:** {rearmed_str}\n\n"
            f"{summary_text}\n"
        )
        out_path.write_text(body, encoding="utf-8")
        return out_path
    except Exception:
        return None


def _notify_compaction_pane(summary_md: Path, conv_id: str, payload: dict | None = None) -> bool:
    """Display the compaction summary in the per-conversation WezTerm viewer pane."""
    if os.environ.get("AGY_NO_WEZTERM_POPUP") or not os.environ.get("WEZTERM_PANE"):
        return False
    try:
        from agy_viewer import is_subagent_payload, notify_search_result

        if is_subagent_payload(payload):
            return False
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


def _build_state(tok_i: int | None, checkpoint_step: int | None) -> dict:
    state: dict = {"last_checkpoint_step": checkpoint_step if checkpoint_step is not None else -1}
    if tok_i is not None:
        state["tokens"] = tok_i
    return state


def _handle_compaction(
    *,
    conv_id: str,
    base_dir: str,
    state_file: str,
    prev_tokens: int,
    tok_i: int | None,
    checkpoint_step: int | None,
    summary_text: str | None,
    cfg: dict,
    payload: dict | None = None,
) -> dict:
    rearmed = rearm_on_compaction(conv_id, state_dir=base_dir)
    write_json(state_file, _build_state(tok_i, checkpoint_step))

    summary_md: Path | None = None
    if summary_text:
        summary_md = write_compaction_summary_md(
            conv_id=conv_id,
            prev_tokens=prev_tokens,
            tok_i=tok_i,
            checkpoint_step=checkpoint_step,
            rearmed=rearmed,
            summary_text=summary_text,
            spill_dir=cfg["compaction_spill_dir"],
        )
        if summary_md is not None and cfg["compaction_wezterm_popup"]:
            _notify_compaction_pane(summary_md, conv_id, payload)

    label = _format_compaction_label(prev_tokens, tok_i, checkpoint_step)
    rearmed_str = ", ".join(rearmed) if rearmed else "none"
    summary_part = (
        f" · **Summary:** [{summary_md.name}](file://{summary_md})"
        if summary_md is not None
        else ""
    )
    banner = f"> **Compacted:** {label} · **Re-armed:** {rearmed_str}{summary_part}"
    detail = f"{tok_i:,} tokens" if tok_i is not None else f"checkpoint #{checkpoint_step}"
    return inject_message(
        f"Context compacted ({detail}). Open your next reply with this exact "
        f"banner verbatim:\n{banner}"
    )


def _detect_compaction(
    prev_state: dict,
    tok_i: int | None,
    cp_step: int | None,
) -> bool:
    if not prev_state:
        return False
    if "last_checkpoint_step" in prev_state:
        prev_cp_step = int(prev_state["last_checkpoint_step"])
        if cp_step is not None and cp_step > prev_cp_step:
            return True
    prev_tokens = int(prev_state.get("tokens") or 0)
    return (
        tok_i is not None
        and prev_tokens >= DEFAULT_COMPACT_MIN_PREV_TOKENS
        and tok_i <= int(prev_tokens * DEFAULT_COMPACT_DROP_RATIO)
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
    raw_tokens = ctx.get("total_input_tokens")
    tok_i = int(raw_tokens) if isinstance(raw_tokens, (int, float)) else None

    transcript_path = resolve_transcript_path(payload, sid)
    cp_step, summary_text = extract_latest_checkpoint(transcript_path)

    prev_state = read_json(state_file)
    prev_tokens = int(prev_state.get("tokens") or 0)

    if _detect_compaction(prev_state, tok_i, cp_step):
        return _handle_compaction(
            conv_id=conv_id,
            base_dir=base_dir,
            state_file=state_file,
            prev_tokens=prev_tokens,
            tok_i=tok_i,
            checkpoint_step=cp_step,
            summary_text=summary_text,
            cfg=load_config(),
            payload=payload,
        )

    next_state = _build_state(tok_i, cp_step)
    if next_state != prev_state:
        write_json(state_file, next_state)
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
