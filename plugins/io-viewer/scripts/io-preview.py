#!/usr/bin/env python3
"""Antigravity CLI hook: live X-ray stream of ALL tool calls/outputs + file reads/writes/edits."""

import contextlib
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_MAX_WRITE_LINES = 200
DEFAULT_MAX_READ_LINES = 80
DEFAULT_MAX_TOOL_LINES = 120
DEFAULT_READ_FALLBACK_LINES = 30
STREAM_LOG_PATH = Path("/tmp/agy-io-stream.log")
STREAM_MAX_BYTES = 4 * 1024 * 1024
JSONL_DIR_PATH = Path("/tmp/agy-io")
JSONL_MAX_BYTES = 8 * 1024 * 1024

IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    ".tif", ".tiff", ".heic", ".heif", ".svg", ".ico", ".avif",
}

BINARY_EXTS = {
    ".pdf", ".mp3", ".wav", ".ogg", ".m4a", ".mp4", ".webm", ".mov",
}

EXT_LANG = {
    ".py": "python", ".ts": "ts", ".tsx": "tsx", ".js": "js", ".jsx": "jsx",
    ".sh": "bash", ".bash": "bash", ".zsh": "zsh", ".json": "json",
    ".yml": "yaml", ".yaml": "yaml", ".toml": "toml", ".md": "markdown",
    ".go": "go", ".rs": "rust", ".c": "c", ".h": "c", ".cpp": "cpp",
    ".hpp": "cpp", ".typ": "typst", ".html": "html", ".css": "css",
    ".sql": "sql", ".ps1": "powershell",
}

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def queue_path(conv_id: str) -> Path:
    return Path(f"/tmp/agy-io-preview-{safe_id(conv_id)}.jsonl")


def to_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def load_config() -> dict:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    defaults = {
        "enabled": True,
        "writes": True,
        "reads": True,
        "edits": True,
        "tools": True,
        "stream_log": str(STREAM_LOG_PATH),
        "jsonl_dir": str(JSONL_DIR_PATH),
        "max_write_lines": DEFAULT_MAX_WRITE_LINES,
        "max_read_lines": DEFAULT_MAX_READ_LINES,
        "max_tool_lines": DEFAULT_MAX_TOOL_LINES,
        "read_fallback_lines": DEFAULT_READ_FALLBACK_LINES,
        "wezterm_popup_writes": True,
        "wezterm_popup_edits": False,
        "wezterm_popup_reads": False,
        "wezterm_popup_cmds": False,
        "wezterm_popup_inputs": True,
        "skip_tools": [],
    }
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg = raw.get("io_preview") or raw.get("write_preview") or {}
        clamp_cfg = raw.get("read_clamp") or {}
        return {
            "enabled": bool(cfg.get("enabled", defaults["enabled"])),
            "writes": bool(cfg.get("writes", defaults["writes"])),
            "reads": bool(cfg.get("reads", defaults["reads"])),
            "edits": bool(cfg.get("edits", defaults["edits"])),
            "tools": bool(cfg.get("tools", defaults["tools"])),
            "stream_log": str(cfg.get("stream_log", defaults["stream_log"])),
            "jsonl_dir": str(cfg.get("jsonl_dir", defaults["jsonl_dir"])),
            "max_write_lines": int(cfg.get("max_write_lines", cfg.get("max_lines", defaults["max_write_lines"]))),
            "max_read_lines": int(cfg.get("max_read_lines", clamp_cfg.get("max_targeted_lines", defaults["max_read_lines"]))),
            "max_tool_lines": int(cfg.get("max_tool_lines", defaults["max_tool_lines"])),
            "read_fallback_lines": int(clamp_cfg.get("default_lines", defaults["read_fallback_lines"])),
            "wezterm_popup_writes": bool(cfg.get("wezterm_popup_writes", defaults["wezterm_popup_writes"])),
            "wezterm_popup_edits": bool(cfg.get("wezterm_popup_edits", defaults["wezterm_popup_edits"])),
            "wezterm_popup_reads": bool(cfg.get("wezterm_popup_reads", defaults["wezterm_popup_reads"])),
            "wezterm_popup_cmds": bool(cfg.get("wezterm_popup_cmds", defaults["wezterm_popup_cmds"])),
            "wezterm_popup_inputs": bool(cfg.get("wezterm_popup_inputs", defaults["wezterm_popup_inputs"])),
            "skip_tools": list(cfg.get("skip_tools", defaults["skip_tools"])),
        }
    except Exception:
        return defaults


def short_path(raw_path: str) -> str:
    home = str(Path.home())
    if raw_path == home:
        return "~"
    if raw_path.startswith(home + os.sep):
        return "~" + raw_path[len(home):]
    return raw_path


def pick_fence(content: str) -> str:
    runs = re.findall(r"`{3,}", content)
    longest = max((len(r) for r in runs), default=2)
    return "`" * max(3, longest + 1)


def stringify_result(val) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    try:
        return json.dumps(val, indent=2, ensure_ascii=False)
    except Exception:
        return str(val)


def read_slice(path: str, start_line: int | None, end_line: int | None, fallback_lines: int) -> dict | None:
    p = Path(path)
    if not p.is_file():
        return None
    suffix = p.suffix.lower()
    if suffix in IMAGE_EXTS:
        try:
            size_bytes = p.stat().st_size
        except OSError:
            return None
        return {
            "kind": "image",
            "path": path,
            "ext": suffix.lstrip(".").upper(),
            "size_bytes": size_bytes,
        }
    if suffix in BINARY_EXTS:
        return None
    try:
        raw_bytes = p.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw_bytes[:4096]:
        return None
    text = raw_bytes.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    total = len(all_lines)
    start = start_line if (start_line is not None and start_line >= 1) else 1
    end = (start + fallback_lines - 1) if end_line is None else max(start, end_line)
    end_clamped = min(end, total) if total > 0 else 0
    slice_lines = all_lines[start - 1 : end_clamped] if total > 0 and start <= total else []
    return {
        "kind": "read",
        "path": path,
        "start": start,
        "end": end_clamped,
        "total": total,
        "content": "\n".join(slice_lines),
    }


def build_edit_record(args: dict) -> dict | None:
    path = args.get("Path")
    if not isinstance(path, str) or not path:
        return None
    edits = args.get("Edits")
    if isinstance(edits, list) and edits:
        pairs = [
            {"target": str(e.get("Target", "")), "replacement": str(e.get("Replacement", ""))}
            for e in edits
            if isinstance(e, dict)
        ]
    else:
        pairs = [{"target": str(args.get("Target", "")), "replacement": str(args.get("Replacement", ""))}]
    return {"kind": "edit", "path": path, "edits": pairs}


def build_tool_record(name: str, args: dict, result, error) -> dict:
    if name == "run_command":
        return {
            "kind": "cmd",
            "tool": name,
            "summary": str(args.get("toolSummary") or ""),
            "command": str(args.get("CommandLine") or ""),
            "output": stringify_result(result),
            "error": str(error or ""),
        }
    return {
        "kind": "tool",
        "tool": name,
        "args": args,
        "output": stringify_result(result),
        "error": str(error or ""),
    }


def _render_ansi_edit(entry: dict, cfg: dict, ts: str, rule: str) -> str:
    spath = short_path(str(entry.get("path", "")))
    pairs = entry.get("edits") or []
    hdr = f"{DIM}{ts}{RESET} {BOLD}{YELLOW}[EDIT]{RESET} {BOLD}{spath}{RESET} {DIM}({len(pairs)} hunk{'s' if len(pairs) != 1 else ''}){RESET}"
    out = [f"\n{rule}", hdr]
    cap = cfg["max_write_lines"]
    shown_count = 0
    for idx, pair in enumerate(pairs, 1):
        if len(pairs) > 1:
            out.append(f"{DIM}── hunk {idx} ──{RESET}")
        for prefix, color, key in (("-", RED, "target"), ("+", GREEN, "replacement")):
            for line in str(pair.get(key, "")).splitlines():
                if cap > 0 and shown_count >= cap:
                    out.append(f"{DIM}… (truncated){RESET}")
                    return "\n".join(out) + "\n"
                out.append(f"{color}{prefix} {line}{RESET}")
                shown_count += 1
    return "\n".join(out) + "\n"


def _image_summary(entry: dict, path: str) -> str:
    ext = str(entry.get("ext") or Path(path).suffix.lstrip(".")).upper() or "IMG"
    kb = max(1, round(int(entry.get("size_bytes", 0)) / 1024))
    return f"{ext} · {kb} KB"


def _render_ansi_write(entry: dict, cfg: dict, ts: str, rule: str) -> str:
    spath = short_path(str(entry.get("path", "")))
    verb = "APPEND" if entry.get("append") else ("OVERWRITE" if entry.get("overwrite") else "CREATE")
    lines = str(entry.get("content", "")).splitlines()
    cap = cfg["max_write_lines"]
    truncated = cap > 0 and len(lines) > cap
    shown = lines[:cap] if truncated else lines
    hdr = f"{DIM}{ts}{RESET} {BOLD}{GREEN}[{verb}]{RESET} {BOLD}{spath}{RESET} {DIM}({len(lines)} lines){RESET}"
    body = [f"{DIM}{i:>4}│{RESET} {line}" for i, line in enumerate(shown, 1)]
    if truncated:
        body.append(f"{DIM}   … (+{len(lines) - cap} more lines){RESET}")
    return f"\n{rule}\n{hdr}\n" + "\n".join(body) + "\n"


def render_ansi(entry: dict, cfg: dict) -> str:
    ts = time.strftime("%H:%M:%S")
    kind = entry.get("kind")
    rule = f"{DIM}{'─' * 72}{RESET}"

    if kind == "image":
        path = str(entry.get("path", ""))
        hdr = f"{DIM}{ts}{RESET} {BOLD}{MAGENTA}[IMAGE]{RESET} {BOLD}{short_path(path)}{RESET} {DIM}({_image_summary(entry, path)}){RESET}"
        return f"\n{rule}\n{hdr}\n"

    if kind == "read":
        spath = short_path(str(entry.get("path", "")))
        start, end, total = int(entry.get("start", 1)), int(entry.get("end", 0)), int(entry.get("total", 0))
        lines = str(entry.get("content", "")).splitlines()
        cap = cfg["max_read_lines"]
        truncated = cap > 0 and len(lines) > cap
        shown = lines[:cap] if truncated else lines
        span = f"L{start}–L{end} of {total}" if end >= start and total > 0 else f"empty ({total} lines)"
        hdr = f"{DIM}{ts}{RESET} {BOLD}{CYAN}[READ]{RESET} {BOLD}{spath}{RESET} {DIM}({span}){RESET}"
        body = [f"{DIM}{start + i:>4}│{RESET} {line}" for i, line in enumerate(shown)]
        if truncated:
            body.append(f"{DIM}   … (+{len(lines) - cap} more lines){RESET}")
        return f"\n{rule}\n{hdr}\n" + "\n".join(body) + "\n"

    if kind == "edit":
        return _render_ansi_edit(entry, cfg, ts, rule)

    if kind == "write":
        return _render_ansi_write(entry, cfg, ts, rule)

    if kind == "cmd":
        summary = entry.get("summary") or ""
        cmd = str(entry.get("command", ""))
        err = str(entry.get("error", ""))
        badge_color = RED if err else MAGENTA
        badge = "[CMD ERR]" if err else "[CMD]"
        label = f" {DIM}({summary}){RESET}" if summary else ""
        hdr = f"{DIM}{ts}{RESET} {BOLD}{badge_color}{badge}{RESET}{label}"
        out = [f"\n{rule}", hdr, f"{BOLD}$ {cmd}{RESET}"]
        if err:
            out.append(f"{RED}error: {err}{RESET}")
        output_lines = str(entry.get("output", "")).splitlines()
        cap = cfg["max_tool_lines"]
        truncated = cap > 0 and len(output_lines) > cap
        shown = output_lines[:cap] if truncated else output_lines
        out.extend(shown)
        if truncated:
            out.append(f"{DIM}… (+{len(output_lines) - cap} more lines){RESET}")
        return "\n".join(out) + "\n"

    # Generic tool
    tool = str(entry.get("tool", "tool"))
    err = str(entry.get("error", ""))
    badge_color = RED if err else MAGENTA
    hdr = f"{DIM}{ts}{RESET} {BOLD}{badge_color}[TOOL]{RESET} {BOLD}{tool}{RESET}"
    out = [f"\n{rule}", hdr]
    args_str = stringify_result(entry.get("args"))
    if args_str and args_str != "{}":
        args_lines = args_str.splitlines()
        out.extend(f"{DIM}{line}{RESET}" for line in args_lines[:20])
        if len(args_lines) > 20:
            out.append(f"{DIM}… (+{len(args_lines) - 20} arg lines){RESET}")
    if err:
        out.append(f"{RED}error: {err}{RESET}")
    output_lines = str(entry.get("output", "")).splitlines()
    cap = cfg["max_tool_lines"]
    truncated = cap > 0 and len(output_lines) > cap
    shown = output_lines[:cap] if truncated else output_lines
    out.extend(shown)
    if truncated:
        out.append(f"{DIM}… (+{len(output_lines) - cap} more lines){RESET}")
    return "\n".join(out) + "\n"


def _jsonl_generic_parts(entry: dict, cfg: dict) -> tuple[str, str, str]:
    full_cmd = str(entry.get("command") or "").strip()
    cmd_first = full_cmd.splitlines()[0] if full_cmd else ""
    if cmd_first:
        target = f"$ {cmd_first}"[:160]
    elif entry.get("summary"):
        target = str(entry.get("summary"))[:160]
    elif isinstance(entry.get("args"), dict):
        target = json.dumps(entry["args"], ensure_ascii=False)[:160]
    else:
        target = ""
    raw = str(entry.get("error") or entry.get("output") or "")
    lines = raw.splitlines()
    summary = f"ERROR {len(lines)}L" if entry.get("error") else f"{len(lines)}L"
    cap = cfg["max_tool_lines"]
    shown = lines[:cap] if cap > 0 and len(lines) > cap else lines
    body_parts: list[str] = []
    if full_cmd:
        cmd_desc = str(entry.get("summary") or "").strip()
        if cmd_desc:
            body_parts.append(f"# {cmd_desc}")
        body_parts.append(f"$ {full_cmd}")
    elif isinstance(entry.get("args"), dict) and entry["args"]:
        arg_lines = json.dumps(entry["args"], indent=2, ensure_ascii=False).splitlines()
        body_parts.extend(arg_lines[:15])
        if len(arg_lines) > 15:
            body_parts.append(f"… (+{len(arg_lines) - 15} arg lines)")
    body_parts.extend(shown)
    return target, summary, "\n".join(body_parts)


def _jsonl_write_parts(entry: dict, cfg: dict) -> tuple[str, str]:
    mode = "APPEND" if entry.get("append") else ("OVERWRITE" if entry.get("overwrite") else "CREATE")
    lines = str(entry.get("content", "")).splitlines()
    cap = cfg["max_write_lines"]
    shown = lines[:cap] if cap > 0 and len(lines) > cap else lines
    return f"{mode} {len(lines)}L", "\n".join(f"{i + 1:>4} | {ln}" for i, ln in enumerate(shown))


def to_jsonl_record(entry: dict, cfg: dict, conv_id: str, step_idx, tool_name: str) -> dict:
    kind = entry.get("kind")
    path = str(entry.get("path", ""))
    ts = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
    session = safe_id(conv_id)[:8]
    level = "error" if entry.get("error") else ("warning" if kind in ("write", "edit") else "info")
    target = short_path(path) if path else ""
    summary = ""
    body = ""

    if kind == "image":
        summary, body = _image_summary(entry, path), path
    elif kind == "read":
        start, end, total = int(entry.get("start", 1)), int(entry.get("end", 0)), int(entry.get("total", 0))
        summary = f"L{start}-L{end} of {total}" if end >= start and total > 0 else f"empty ({total}L)"
        lines = str(entry.get("content", "")).splitlines()
        cap = cfg["max_read_lines"]
        shown = lines[:cap] if cap > 0 and len(lines) > cap else lines
        body = "\n".join(f"{start + i:>4} | {ln}" for i, ln in enumerate(shown))
    elif kind == "write":
        summary, body = _jsonl_write_parts(entry, cfg)
    elif kind == "edit":
        hunks = entry.get("edits") or []
        summary = f"{len(hunks)} hunk{'s' if len(hunks) != 1 else ''}"
        parts = []
        for idx, h in enumerate(hunks, 1):
            if len(hunks) > 1:
                parts.append(f"@@ hunk {idx} @@")
            parts.extend(f"- {ln}" for ln in str(h.get("target", "")).splitlines())
            parts.extend(f"+ {ln}" for ln in str(h.get("replacement", "")).splitlines())
        body = "\n".join(parts)
    else:
        target, summary, body = _jsonl_generic_parts(entry, cfg)

    rec = {
        "ts": ts,
        "level": level,
        "session": session,
        "step": int(step_idx) if isinstance(step_idx, int) else 0,
        "tool": tool_name or str(entry.get("tool") or kind or "tool"),
        "kind": str(kind or "tool"),
        "target": target,
        "summary": summary,
        "body": body,
    }
    if path:
        rec["path"] = path
    if kind == "read":
        rec["start"] = int(entry.get("start", 1))
        rec["end"] = int(entry.get("end", 0))
    elif kind == "write":
        rec["start"] = 1
    return rec


def write_pane_conv_pointer(conv_id: str, cfg: dict) -> None:
    pane = os.environ.get("WEZTERM_PANE", "").strip()
    jdir_str = cfg.get("jsonl_dir") or ""
    if not pane or not conv_id or not jdir_str:
        return
    jdir = Path(os.path.expanduser(jdir_str))
    try:
        jdir.mkdir(parents=True, exist_ok=True)
        ptr = jdir / f"pane-{safe_id(pane)}.conv"
        tmp = jdir / f".pane-{safe_id(pane)}.{os.getpid()}.tmp"
        tmp.write_text(safe_id(conv_id) + "\n", encoding="utf-8")
        os.replace(tmp, ptr)
    except OSError:
        pass


def append_jsonl(entry: dict, cfg: dict, conv_id: str, step_idx, tool_name: str) -> dict | None:
    jdir_str = cfg.get("jsonl_dir") or ""
    if not jdir_str:
        return None
    jdir = Path(os.path.expanduser(jdir_str))
    try:
        jdir.mkdir(parents=True, exist_ok=True)
        rec = to_jsonl_record(entry, cfg, conv_id, step_idx, tool_name)
        try:
            hook_dir = str(Path(__file__).resolve().parent)
            if hook_dir not in sys.path:
                sys.path.insert(0, hook_dir)
            import transcript_sync

            wcfg = transcript_sync.load_watch_config()
            rec = transcript_sync.apply_wrap_to_record(
                rec, wrap_width=wcfg["wrap_width"], wrap_kinds=wcfg["wrap_kinds"]
            )
        except Exception:
            pass
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        for fname in (f"{safe_id(conv_id)[:8]}.jsonl", "all.jsonl"):
            p = jdir / fname
            if p.exists() and p.stat().st_size > JSONL_MAX_BYTES:
                p.write_text("", encoding="utf-8")
            with p.open("a", encoding="utf-8") as f:
                f.write(line)
        return rec
    except OSError:
        return None


def append_stream(entry: dict, cfg: dict, conv_id: str = "") -> None:
    rendered = render_ansi(entry, cfg)
    targets: list[Path] = []
    log_str = cfg.get("stream_log") or ""
    if log_str:
        targets.append(Path(os.path.expanduser(log_str)))
    jdir_str = cfg.get("jsonl_dir") or ""
    if jdir_str and conv_id:
        jdir = Path(os.path.expanduser(jdir_str))
        try:
            jdir.mkdir(parents=True, exist_ok=True)
            targets.append(jdir / f"{safe_id(conv_id)[:8]}.ansi.log")
        except OSError:
            pass
    for p in targets:
        try:
            if p.exists() and p.stat().st_size > STREAM_MAX_BYTES:
                p.write_text("", encoding="utf-8")
            with p.open("a", encoding="utf-8") as f:
                f.write(rendered)
        except OSError:
            pass


def _sync_transcript_best_effort(
    conv_id: str,
    cfg: dict,
    *,
    notify_inputs: bool = False,
    transcript_path: str | None = None,
) -> None:
    if not conv_id:
        return
    try:
        transcript_sync = _load_hook_module("transcript_sync")
        jdir = Path(os.path.expanduser(cfg.get("jsonl_dir") or str(JSONL_DIR_PATH)))
        slog = Path(os.path.expanduser(cfg.get("stream_log") or str(STREAM_LOG_PATH)))
        tx = Path(transcript_path) if isinstance(transcript_path, str) and transcript_path else None
        on_rec = (
            (lambda rec: _maybe_notify_viewer(rec, conv_id, cfg))
            if notify_inputs and cfg.get("wezterm_popup_inputs", True)
            else None
        )
        transcript_sync.sync_session_transcript(
            conv_id,
            jsonl_dir=jdir,
            stream_log=slog,
            transcript_path=tx,
            on_record=on_rec,
        )
    except Exception:
        pass


def _render_md_write(entry: dict, cfg: dict, path: str, lang: str) -> str:
    content = str(entry.get("content", ""))
    verb = "Appended" if entry.get("append") else ("Overwrote" if entry.get("overwrite") else "Created")
    lines = content.splitlines()
    cap = cfg["max_write_lines"]
    truncated = cap > 0 and len(lines) > cap
    shown = "\n".join(lines[:cap]) if truncated else content.rstrip("\n")
    fence = pick_fence(shown)
    body = f"**{verb}** `{short_path(path)}` ({len(lines)} line{'s' if len(lines) != 1 else ''})\n{fence}{lang}\n{shown}\n{fence}"
    return body + (f"\n*… (+{len(lines) - cap} more lines)*" if truncated else "")


def render_md_entry(entry: dict, cfg: dict) -> str:
    kind = entry.get("kind")
    path = str(entry.get("path", ""))
    lang = EXT_LANG.get(Path(path).suffix.lower(), "")

    if kind == "image":
        return f"**Image** `{short_path(path)}` ({_image_summary(entry, path)})"

    if kind == "read":
        content = str(entry.get("content", ""))
        start, end, total = int(entry.get("start", 1)), int(entry.get("end", 0)), int(entry.get("total", 0))
        lines = content.splitlines()
        cap = cfg["max_read_lines"]
        truncated = cap > 0 and len(lines) > cap
        shown = "\n".join(lines[:cap]) if truncated else content
        fence = pick_fence(shown)
        span = f"L{start}–L{end} of {total}" if end >= start and total > 0 else f"empty ({total} lines)"
        body = f"**Read** `{short_path(path)}` ({span})\n{fence}{lang}\n{shown}\n{fence}"
        return body + (f"\n*… (+{len(lines) - cap} more lines)*" if truncated else "")

    if kind == "edit":
        pairs = entry.get("edits") or []
        diff_lines = []
        for pair in pairs:
            diff_lines.extend(f"- {line}" for line in str(pair.get("target", "")).splitlines())
            diff_lines.extend(f"+ {line}" for line in str(pair.get("replacement", "")).splitlines())
        cap = cfg["max_write_lines"]
        truncated = cap > 0 and len(diff_lines) > cap
        shown = "\n".join(diff_lines[:cap] if truncated else diff_lines)
        fence = pick_fence(shown)
        body = f"**Edited** `{short_path(path)}` ({len(pairs)} hunk{'s' if len(pairs) != 1 else ''})\n{fence}diff\n{shown}\n{fence}"
        return body + (f"\n*… (+{len(diff_lines) - cap} more lines)*" if truncated else "")

    if kind == "write":
        return _render_md_write(entry, cfg, path, lang)

    if kind == "tool" and entry.get("tool") == "search_web":
        raw_out = str(entry.get("output", "")).strip()
        args = entry.get("args") or {}
        query = str(args.get("query") or "")
        hdr = f"**WebSearch** `{query}`" if query else "**WebSearch**"
        return f"{hdr}\n\n{raw_out}" if raw_out else hdr

    output_lines = str(entry.get("output", "")).splitlines()
    cap = cfg["max_tool_lines"]
    truncated = cap > 0 and len(output_lines) > cap
    shown = "\n".join(output_lines[:cap] if truncated else output_lines)
    fence = pick_fence(shown)
    title = f"**Command** `{entry.get('command', '')}`" if kind == "cmd" else f"**Tool** `{entry.get('tool', '')}`"
    body = f"{title}\n{fence}\n{shown}\n{fence}"
    return body + (f"\n*… (+{len(output_lines) - cap} more lines)*" if truncated else "")


def _record_for_tool_call(
    name: str, args: dict, result: object, error: object, cfg: dict
) -> dict | None:
    if name == "write_file" and cfg["writes"] and not error:
        path, content = args.get("Path"), args.get("Content")
        if isinstance(path, str) and isinstance(content, str):
            return {
                "kind": "write",
                "path": path,
                "content": content,
                "append": bool(args.get("Append")),
                "overwrite": bool(args.get("Overwrite")),
            }
        return None
    if name == "read_file" and cfg["reads"] and not error:
        path = args.get("Path")
        if isinstance(path, str) and path:
            return read_slice(
                path,
                to_int(args.get("StartLine")),
                to_int(args.get("EndLine")),
                cfg["read_fallback_lines"],
            )
        return None
    if name == "edit_file" and cfg["edits"] and not error:
        return build_edit_record(args)
    if cfg["tools"]:
        return build_tool_record(name, args, result, error)
    return None


def _maybe_notify_viewer(rec: dict | None, conv_id: str, cfg: dict) -> None:
    if not rec or os.environ.get("AGY_NO_WEZTERM_POPUP") or not os.environ.get("WEZTERM_PANE"):
        return
    kind = str(rec.get("kind") or "").lower()
    popup_flags = {
        "write": ("wezterm_popup_writes", True),
        "edit": ("wezterm_popup_edits", False),
        "read": ("wezterm_popup_reads", False),
        "image": ("wezterm_popup_reads", True),
        "cmd": ("wezterm_popup_cmds", False),
        "user": ("wezterm_popup_inputs", True),
        "input": ("wezterm_popup_inputs", True),
        "skill": ("wezterm_popup_inputs", True),
        "rule": ("wezterm_popup_inputs", True),
        "inject": ("wezterm_popup_inputs", True),
    }
    flag = popup_flags.get(kind)
    if not flag or not cfg.get(flag[0], flag[1]):
        return
    try:
        hook_dir = str(Path(__file__).resolve().parent)
        if hook_dir not in sys.path:
            sys.path.insert(0, hook_dir)
        import agy_viewer

        agy_viewer.notify_io_record(rec, conv_id)
    except Exception:
        pass


def _handle_post_tool_use(
    payload: dict, conv_id: str, qpath: Path, cfg: dict, *, is_subagent: bool = False
) -> None:
    tool_call = payload.get("toolCall") or {}
    name = str(tool_call.get("name") or "")
    if not name or name in set(cfg["skip_tools"]):
        return
    record = _record_for_tool_call(
        name,
        tool_call.get("args") or {},
        payload.get("result"),
        payload.get("error"),
        cfg,
    )
    if record is None:
        return
    _sync_transcript_best_effort(
        conv_id,
        cfg,
        notify_inputs=not is_subagent,
        transcript_path=payload.get("transcriptPath"),
    )
    append_stream(record, cfg, conv_id)
    jsonl_rec = append_jsonl(record, cfg, conv_id, payload.get("stepIdx"), name)
    if not is_subagent:
        _maybe_notify_viewer(jsonl_rec, conv_id, cfg)
    with contextlib.suppress(Exception), qpath.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def _drain_queue_response(
    event: str,
    conv_id: str,
    qpath: Path,
    cfg: dict,
    *,
    notify_inputs: bool = False,
    transcript_path: str | None = None,
) -> dict:
    _sync_transcript_best_effort(
        conv_id,
        cfg,
        notify_inputs=notify_inputs,
        transcript_path=transcript_path,
    )
    if event == "Stop" or not qpath.exists():
        return {}
    draining = qpath.with_suffix(f".{os.getpid()}.drain")
    try:
        os.replace(qpath, draining)
    except Exception:
        return {}

    entries = []
    try:
        for line in draining.read_text(encoding="utf-8").splitlines():
            if line.strip():
                with contextlib.suppress(Exception):
                    entries.append(json.loads(line))
    finally:
        with contextlib.suppress(Exception):
            draining.unlink()

    if not entries:
        return {}

    rendered = "\n\n".join(render_md_entry(e, cfg) for e in entries)
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {
                        "source": "io-preview",
                        "user_markdown": rendered,
                    },
                }
            }
        ]
    }


def _load_hook_module(module_name: str):
    hook_dir = str(Path(__file__).resolve().parent)
    if hook_dir not in sys.path:
        sys.path.insert(0, hook_dir)
    return __import__(module_name)


def _load_viewer_module():
    return _load_hook_module("agy_viewer")


def _is_subagent(payload: dict) -> bool:
    try:
        return _load_viewer_module().is_subagent_payload(payload)
    except Exception:
        return False


def _any_wezterm_popup_enabled(cfg: dict) -> bool:
    return any(
        cfg.get(flag, default)
        for flag, default in (
            ("wezterm_popup_writes", True),
            ("wezterm_popup_edits", False),
            ("wezterm_popup_reads", False),
            ("wezterm_popup_cmds", False),
        )
    )


def _sync_session_viewer(conv_id: str, cfg: dict) -> None:
    if (
        not conv_id
        or os.environ.get("AGY_NO_WEZTERM_POPUP")
        or not os.environ.get("WEZTERM_PANE")
        or not _any_wezterm_popup_enabled(cfg)
    ):
        return
    with contextlib.suppress(Exception):
        _load_viewer_module().ensure_session_viewer(conv_id)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return

    event = payload.get("hookEventName", "")
    conv_id = payload.get("conversationId", "")
    qpath = queue_path(conv_id)
    is_sub = _is_subagent(payload)

    cfg = load_config()
    if event == "SessionStart":
        with contextlib.suppress(FileNotFoundError):
            qpath.unlink()
        if cfg["enabled"] and not is_sub:
            write_pane_conv_pointer(conv_id, cfg)
            _sync_session_viewer(conv_id, cfg)
        print(json.dumps({}))
        return

    if not cfg["enabled"]:
        print(json.dumps({}))
        return

    if not is_sub:
        write_pane_conv_pointer(conv_id, cfg)

    if event == "PostToolUse":
        _handle_post_tool_use(payload, conv_id, qpath, cfg, is_subagent=is_sub)
        print(json.dumps({}))
        return

    if event in ("PreInvocation", "PostInvocation", "Stop"):
        print(
            json.dumps(
                _drain_queue_response(
                    event,
                    conv_id,
                    qpath,
                    cfg,
                    notify_inputs=(event == "PreInvocation" and not is_sub),
                    transcript_path=payload.get("transcriptPath"),
                )
            )
        )
        return

    print(json.dumps({}))


if __name__ == "__main__":
    main()
