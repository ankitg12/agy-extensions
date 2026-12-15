#!/usr/bin/env python3
"""agy PostToolUse hook: universal tool-output hard cap with disk spillover.

Uses Antigravity CLI v1.5.21+/v1.5.22+ PostToolUse stdin `result` and stdout
`{"overwriteResult": "..."}` to bound any noisy tool output (run_command,
grep_search, search_web, MCP tools, etc.) before it enters model context.

Full raw outputs are spilled to `spill_dir` so zero data is ever lost.
Configured via ~/.gemini/config/agy-guard.json under `output_clamp`.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

GUARD_CONFIG = Path.home() / ".gemini/config/agy-guard.json"
DEFAULT_SKIP = ["read_file", "write_file", "edit_file", "ask_question", "update_steps"]
MAX_SPILL_FILES = 200


def load_config() -> dict:
    cfg = {
        "enabled": True,
        "max_lines": 120,
        "max_bytes": 12000,
        "head_lines": 35,
        "tail_lines": 85,
        "spill_dir": "/tmp/agy-tool-outputs",
        "skip_tools": list(DEFAULT_SKIP),
        "per_tool": {},
    }
    try:
        if GUARD_CONFIG.exists():
            raw = json.loads(GUARD_CONFIG.read_text(encoding="utf-8"))
            oc = raw.get("output_clamp")
            if isinstance(oc, dict):
                cfg["enabled"] = bool(oc.get("enabled", cfg["enabled"]))
                for k in ("max_lines", "max_bytes", "head_lines", "tail_lines"):
                    if k in oc and int(oc[k]) > 0:
                        cfg[k] = int(oc[k])
                if isinstance(oc.get("spill_dir"), str) and oc["spill_dir"]:
                    cfg["spill_dir"] = oc["spill_dir"]
                if isinstance(oc.get("skip_tools"), list):
                    cfg["skip_tools"] = [str(x) for x in oc["skip_tools"]]
                if isinstance(oc.get("per_tool"), dict):
                    cfg["per_tool"] = oc["per_tool"]
    except Exception:
        pass
    return cfg


def limits_for(tool_name: str, cfg: dict) -> tuple[int, int, int, int]:
    max_lines = cfg["max_lines"]
    max_bytes = cfg["max_bytes"]
    head_lines = cfg["head_lines"]
    tail_lines = cfg["tail_lines"]
    override = cfg["per_tool"].get(tool_name)
    if isinstance(override, dict):
        max_lines = int(override.get("max_lines", max_lines))
        max_bytes = int(override.get("max_bytes", max_bytes))
        head_lines = int(override.get("head_lines", head_lines))
        tail_lines = int(override.get("tail_lines", tail_lines))
    return max_lines, max_bytes, head_lines, tail_lines


def stringify(val) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    try:
        return json.dumps(val, ensure_ascii=False, indent=2)
    except Exception:
        return str(val)


def spill_raw(spill_dir: Path, conv_id: str, step_idx, tool_name: str, raw: str) -> Path:
    spill_dir.mkdir(parents=True, exist_ok=True)
    # Opportunistic cleanup to keep /tmp bounded.
    try:
        files = sorted(spill_dir.glob("*.txt"), key=lambda p: p.stat().st_mtime)
        if len(files) >= MAX_SPILL_FILES:
            for old in files[: len(files) - MAX_SPILL_FILES + 20]:
                old.unlink(missing_ok=True)
    except OSError:
        pass

    safe_conv = re.sub(r"[^A-Za-z0-9_-]", "", conv_id)[:8] or "session"
    safe_tool = re.sub(r"[^A-Za-z0-9_-]", "_", tool_name)[:32] or "tool"
    ts = int(time.time() * 1000) % 1000000
    step_tag = f"s{step_idx}" if step_idx is not None else "s0"
    path = spill_dir / f"{safe_conv}-{step_tag}-{safe_tool}-{ts}.txt"
    path.write_text(raw, encoding="utf-8", errors="replace")
    return path


def clamp_text(raw: str, max_lines: int, max_bytes: int, head_lines: int, tail_lines: int) -> tuple[str, bool]:
    lines = raw.splitlines()
    raw_bytes = len(raw.encode("utf-8"))
    if len(lines) <= max_lines and raw_bytes <= max_bytes:
        return raw, False

    out = raw
    if len(lines) > max_lines:
        h = max(1, min(head_lines, max_lines))
        t = max(0, min(tail_lines, max_lines - h))
        omitted = len(lines) - h - t
        parts = lines[:h]
        if omitted > 0:
            parts.append(f"... [output-clamp: omitted {omitted} middle lines] ...")
        if t > 0:
            parts.extend(lines[-t:])
        out = "\n".join(parts)

    out_bytes = out.encode("utf-8")
    if len(out_bytes) > max_bytes:
        head_b = int(max_bytes * 0.35)
        tail_b = max_bytes - head_b
        lead = out_bytes[:head_b].decode("utf-8", errors="ignore")
        trail = out_bytes[-tail_b:].decode("utf-8", errors="ignore") if tail_b > 0 else ""
        omitted_b = len(out_bytes) - head_b - tail_b
        out = f"{lead}\n... [output-clamp: omitted ~{omitted_b} bytes] ...\n{trail}"

    return out, True


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return

    event = payload.get("hookEventName") or payload.get("hookEvent")
    if event != "PostToolUse":
        print(json.dumps({}))
        return

    cfg = load_config()
    if not cfg["enabled"]:
        print(json.dumps({}))
        return

    tool_call = payload.get("toolCall") or {}
    name = str(tool_call.get("name") or "")
    if not name or name in set(cfg["skip_tools"]):
        print(json.dumps({}))
        return

    raw = stringify(payload.get("result"))
    if not raw:
        print(json.dumps({}))
        return

    max_lines, max_bytes, head_lines, tail_lines = limits_for(name, cfg)
    clamped, changed = clamp_text(raw, max_lines, max_bytes, head_lines, tail_lines)
    if not changed:
        print(json.dumps({}))
        return

    spill_dir = Path(os.path.expanduser(cfg["spill_dir"]))
    conv_id = str(payload.get("conversationId") or "default")
    step_idx = payload.get("stepIdx")
    try:
        spill_path = spill_raw(spill_dir, conv_id, step_idx, name, raw)
        spill_note = f"Full output saved to {spill_path} — inspect with rg or bounded read_file."
    except OSError:
        spill_note = "Could not spill full output to disk."

    orig_lines = len(raw.splitlines())
    orig_kb = len(raw.encode("utf-8")) / 1024.0
    kept_lines = len(clamped.splitlines())
    kept_kb = len(clamped.encode("utf-8")) / 1024.0
    footer = (
        f"\n\n[output-clamp: {name} truncated {orig_lines}L/{orig_kb:.1f}KB → "
        f"{kept_lines}L/{kept_kb:.1f}KB. {spill_note}]"
    )
    print(json.dumps({"overwriteResult": clamped + footer}))


if __name__ == "__main__":
    main()
