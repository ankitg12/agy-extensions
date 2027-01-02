#!/usr/bin/env python3
"""Live incremental sync from Antigravity GUI/CLI transcript.jsonl into /tmp/agy-io."""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import re
import textwrap
from collections.abc import Callable, Iterable
from pathlib import Path

DEFAULT_JSONL_DIR = Path("/tmp/agy-io")
DEFAULT_STREAM_LOG = Path("/tmp/agy-io-stream.log")
JSONL_MAX_BYTES = 8 * 1024 * 1024
STREAM_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_WRAP_WIDTH = 96
DEFAULT_WRAP_KINDS = ("think", "assistant", "user", "cmd", "call", "tool", "error")

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
CYAN, GREEN, YELLOW, RED, MAGENTA, BLUE = (
    "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[35m", "\033[34m",
)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_ADD_META_RE = re.compile(r"<ADDITIONAL_METADATA>\s*(.*?)\s*</ADDITIONAL_METADATA>", re.DOTALL)
_SKILL_TAG_RE = re.compile(r"<SKILL>\s*(.*?)\s*</SKILL>", re.DOTALL)
_SKILL_HDR_RE = re.compile(r"([^\n]+?)\s+is a \[([^\]]+)\]:")
_SKILL_PATH_RE = re.compile(r"The path to the skill file is:\s*\n([^\s\n]+)")
_RULE_TAG_RE = re.compile(r"<system-reminder([^>]*)>\s*(.*?)\s*</system-reminder>", re.DOTALL)
_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')
_SYS_WRAP_RE = re.compile(
    r"^The following is a <SYSTEM_MESSAGE>.*?attention to\.\s*<SYSTEM_MESSAGE>\s*(.*?)\s*</SYSTEM_MESSAGE>\s*$",
    re.DOTALL,
)
_TIME_LINE_RE = re.compile(r"^The current local time is:[^\n]*\n?")
_MENTION_BOILERPLATE = (
    "The user has mentioned some items in the form @[ITEM]. "
    "Here is extra information about the items that were mentioned by the user, "
    "in the order that they appear:"
)


def load_watch_config(cfg_path: Path | None = None) -> dict:
    path = cfg_path or Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    defaults = {
        "default_mode": "lnav",
        "wrap_width": DEFAULT_WRAP_WIDTH,
        "wrap_kinds": list(DEFAULT_WRAP_KINDS),
        "fold_lines": {},
        "include_thoughts": True,
        "poll_seconds": 0.3,
    }
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        sec = raw.get("agy_watch") or {}
        if not isinstance(sec, dict):
            return defaults
        wk = sec.get("wrap_kinds", defaults["wrap_kinds"])
        fl = sec.get("fold_lines", defaults["fold_lines"])
        return {
            "default_mode": str(sec.get("default_mode", defaults["default_mode"])).lower(),
            "wrap_width": int(sec.get("wrap_width", defaults["wrap_width"])),
            "wrap_kinds": [str(k).lower() for k in wk] if isinstance(wk, list) else defaults["wrap_kinds"],
            "fold_lines": {str(k).lower(): int(v) for k, v in fl.items()} if isinstance(fl, dict) else {},
            "include_thoughts": bool(sec.get("include_thoughts", defaults["include_thoughts"])),
            "poll_seconds": float(sec.get("poll_seconds", defaults["poll_seconds"])),
        }
    except Exception:
        return defaults


def wrap_text_block(text: str, width: int) -> str:
    """Soft-wrap long lines to width while preserving blank lines and indentation."""
    if not text or width <= 0:
        return text
    out: list[str] = []
    for line in text.splitlines():
        if not line or len(line) <= width:
            out.append(line)
            continue
        indent_len = len(line) - len(line.lstrip(" "))
        indent = " " * min(indent_len, 16)
        out.extend(
            textwrap.wrap(
                line,
                width=width,
                subsequent_indent=indent,
                break_long_words=False,
                break_on_hyphens=False,
            )
            or [line]
        )
    return "\n".join(out)


def apply_wrap_to_record(rec: dict, *, wrap_width: int, wrap_kinds: Iterable[str]) -> dict:
    if wrap_width <= 0:
        return rec
    kind = str(rec.get("kind") or "").lower()
    if kind not in {k.lower() for k in wrap_kinds}:
        return rec
    body = str(rec.get("body") or "")
    if not body:
        return rec
    wrapped = wrap_text_block(body, wrap_width)
    if wrapped == body:
        return rec
    updated = dict(rec)
    updated["body"] = wrapped
    return updated


def default_brain_roots() -> list[tuple[str, Path]]:
    home = Path.home()
    return [
        ("gui", home / ".gemini" / "antigravity" / "brain"),
        ("cli", home / ".gemini" / "antigravity-cli" / "brain"),
    ]


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def short_path(raw_path: str) -> str:
    home = str(Path.home())
    if raw_path == home:
        return "~"
    return "~" + raw_path[len(home):] if raw_path.startswith(home + os.sep) else raw_path


def normalize_ts(raw_ts: str | None) -> str:
    if isinstance(raw_ts, str) and raw_ts.strip():
        s = raw_ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.UTC)
            return dt.astimezone().isoformat(timespec="milliseconds")
        except ValueError:
            pass
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def fmt_tok(n: int | float | None) -> str:
    if not isinstance(n, (int, float)) or n <= 0:
        return ""
    v = int(n)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    return f"{v / 1_000:.1f}k" if v >= 1_000 else str(v)


def extract_user_text(content: str) -> str:
    m = _USER_REQ_RE.search(content)
    return m.group(1).strip() if m else content.strip()


def decode_tool_args(raw_args: object) -> dict:
    if not isinstance(raw_args, dict):
        return {}
    out: dict = {}
    for k, v in raw_args.items():
        if isinstance(v, str):
            try:
                out[k] = json.loads(v)
            except Exception:
                out[k] = v
        else:
            out[k] = v
    return out


def discover_sessions(roots: Iterable[tuple[str, Path]] | None = None, limit: int = 20) -> list[dict]:
    items: list[dict] = []
    for origin, root in (list(roots) if roots is not None else default_brain_roots()):
        if not root.is_dir():
            continue
        for d in root.iterdir():
            if not d.is_dir():
                continue
            tx = d / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = tx.stat()
            except OSError:
                continue
            items.append({
                "id": d.name, "sid": safe_id(d.name)[:8], "origin": origin,
                "transcript": tx, "mtime": st.st_mtime, "size": st.st_size,
            })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:limit] if limit > 0 else items


def find_transcript(conv_id: str, roots: Iterable[tuple[str, Path]] | None = None) -> dict | None:
    needle = (conv_id or "").strip()
    if not needle:
        return None
    exact, prefix = [], []
    for s in discover_sessions(roots=roots, limit=0):
        if s["id"] == needle:
            exact.append(s)
        elif s["id"].startswith(needle) or s["sid"] == needle[:8]:
            prefix.append(s)
    return exact[0] if exact else (prefix[0] if prefix else None)


def resolve_latest_session(roots: Iterable[tuple[str, Path]] | None = None) -> dict | None:
    sessions = discover_sessions(roots=roots, limit=1)
    return sessions[0] if sessions else None


def _format_tool_call(tc: dict) -> tuple[str, str, str, str]:
    name = str(tc.get("name") or "tool")
    args = decode_tool_args(tc.get("args") or tc.get("arguments"))
    label = f"CALL:{name}"
    if name == "run_command":
        cmd = str(args.get("CommandLine") or "").strip()
        desc = str(args.get("toolSummary") or "").strip()
        first = cmd.splitlines()[0] if cmd else ""
        target = f"$ {first}"[:140] if first else (desc[:140] or "run_command")
        body = (f"# {desc}\n" if desc else "") + (f"$ {cmd}" if cmd else "")
        return label, target, desc or "starting", body.strip()
    if name == "read_file":
        path = short_path(str(args.get("Path") or ""))
        start, end = args.get("StartLine"), args.get("EndLine")
        span = f"L{start}-L{end}" if start is not None or end is not None else "default"
        return label, path[:140], span, f"read {path} ({span})"
    if name == "write_file":
        path = short_path(str(args.get("Path") or ""))
        lines = len(str(args.get("Content") or "").splitlines())
        mode = "APPEND" if args.get("Append") else ("OVERWRITE" if args.get("Overwrite") else "CREATE")
        return label, path[:140], f"{mode} {lines}L", f"{mode} {path} ({lines} lines)"
    if name == "edit_file":
        path = short_path(str(args.get("Path") or ""))
        edits = args.get("Edits")
        n = len(edits) if isinstance(edits, list) else 1
        return label, path[:140], f"{n} hunk{'s' if n != 1 else ''}", f"edit {path} ({n} hunk{'s' if n != 1 else ''})"
    if name == "update_focus":
        focus = str(args.get("focus") or "").strip()
        return label, focus[:140], "focus", focus
    if name == "ask_question":
        qs = args.get("questions") if isinstance(args.get("questions"), list) else []
        parts, first_q = [], ""
        for q in qs:
            if isinstance(q, dict):
                qt = str(q.get("question") or "").strip()
                first_q = first_q or qt
                parts.append(qt)
                parts.extend(f"  - {opt}" for opt in (q.get("options") or []))
        return label, first_q[:140] or "ask_question", f"{len(qs)}Q", "\n".join(parts)
    compact = json.dumps(args, ensure_ascii=False) if args else ""
    pretty = json.dumps(args, indent=2, ensure_ascii=False) if args else ""
    return label, compact[:140], "starting", pretty


def _parse_user_injected_meta(raw: str, prompt: str, ts: str, sid: str, step: int) -> list[dict]:
    meta_m = _ADD_META_RE.search(raw)
    if not meta_m:
        return []
    meta = meta_m.group(1).strip()
    skills = _SKILL_TAG_RE.findall(meta)
    if skills:
        hdr_m = _SKILL_HDR_RE.search(meta)
        label = hdr_m.group(1).strip() if hdr_m else (prompt.splitlines()[0][:32] if prompt else "skill")
        path_m = _SKILL_PATH_RE.search(meta)
        skill_path = path_m.group(1).strip() if path_m else ""
        body = "\n\n---\n\n".join(b.strip() for b in skills)
        return [{
            "ts": ts, "level": "notice", "session": sid, "step": step,
            "tool": f"SKILL:{label}", "kind": "skill", "target": skill_path,
            "summary": f"{len(body.splitlines()) or 1}L", "body": body,
        }]
    if _MENTION_BOILERPLATE not in meta:
        return []
    extra = _TIME_LINE_RE.sub("", meta).replace(_MENTION_BOILERPLATE, "").strip()
    if not extra:
        return []
    return [{
        "ts": ts, "level": "notice", "session": sid, "step": step,
        "tool": "USER+META", "kind": "input", "target": "",
        "summary": f"{len(extra.splitlines()) or 1}L", "body": extra,
    }]


def _parse_system_message(raw: str, ts: str, sid: str, step: int) -> list[dict]:
    cleaned = raw.strip()
    if len(cleaned) < 24 or cleaned.lower() == "null" or '"source": "io-preview"' in cleaned:
        return []
    wrap_m = _SYS_WRAP_RE.match(cleaned)
    inner = wrap_m.group(1).strip() if wrap_m else cleaned
    if len(inner) < 24:
        return []
    rule_m = _RULE_TAG_RE.search(inner)
    if rule_m:
        attrs = dict(_ATTR_RE.findall(rule_m.group(1)))
        rule_name = attrs.get("rule") or attrs.get("reason") or "reminder"
        body = rule_m.group(2).strip()
        return [{
            "ts": ts, "level": "warning", "session": sid, "step": step,
            "tool": f"RULE:{rule_name}", "kind": "rule", "target": attrs.get("path") or "",
            "summary": f"{len(body.splitlines()) or 1}L", "body": body,
        }]
    return [{
        "ts": ts, "level": "info", "session": sid, "step": step,
        "tool": "SYSTEM_INJECT", "kind": "inject", "target": "",
        "summary": f"{len(inner.splitlines()) or 1}L", "body": inner,
    }]


def _parse_user_entry(obj: dict, ts: str, sid: str, step: int) -> list[dict]:
    recs: list[dict] = []
    raw_content = str(obj.get("content") or "")
    text = extract_user_text(raw_content)
    if text:
        lines = text.splitlines()
        recs.append({
            "ts": ts, "level": "notice", "session": sid, "step": step,
            "tool": "USER", "kind": "user", "target": lines[0][:140],
            "summary": f"{len(lines)}L", "body": text,
        })
    recs.extend(_parse_user_injected_meta(raw_content, text, ts, sid, step))
    return recs


def _parse_planner_entry(obj: dict, ts: str, sid: str, step: int, include_thoughts: bool) -> list[dict]:
    recs: list[dict] = []
    model = str(obj.get("model") or "").strip()
    toks = " ".join(
        f"{lbl}={fv}" for lbl, k in (("in", "input_tokens"), ("out", "output_tokens"), ("cache", "cache_read_tokens"))
        if (fv := fmt_tok(obj.get(k)))
    )
    thinking = str(obj.get("thinking") or "").strip()
    if include_thoughts and thinking:
        tlines = thinking.splitlines()
        recs.append({
            "ts": ts, "level": "debug", "session": sid, "step": step,
            "tool": "THINK", "kind": "think", "target": tlines[0][:140],
            "summary": toks or f"{len(tlines)}L", "body": thinking,
        })
    content = str(obj.get("content") or "").strip()
    if content:
        clines = content.splitlines()
        summary = f"{len(clines)}L" + (f" · {toks}" if toks else "")
        recs.append({
            "ts": ts, "level": "notice", "session": sid, "step": step,
            "tool": "ASSISTANT", "kind": "assistant", "target": (model or clines[0])[:140],
            "summary": summary, "body": content,
        })
    for tc in obj.get("tool_calls") or []:
        if isinstance(tc, dict):
            tool_label, target, summary, body = _format_tool_call(tc)
            recs.append({
                "ts": ts, "level": "warning", "session": sid, "step": step,
                "tool": tool_label, "kind": "call", "target": target,
                "summary": summary, "body": body,
            })
    return recs


def parse_transcript_entry(obj: dict, sid: str, *, include_thoughts: bool = True) -> list[dict]:
    if not isinstance(obj, dict):
        return []
    etype = str(obj.get("type") or "")
    ts = normalize_ts(obj.get("created_at"))
    step = int(obj["step_index"]) if isinstance(obj.get("step_index"), int) else 0
    if etype == "USER_INPUT":
        return _parse_user_entry(obj, ts, sid, step)
    if etype == "SYSTEM_MESSAGE":
        return _parse_system_message(str(obj.get("content") or ""), ts, sid, step)
    if etype == "PLANNER_RESPONSE":
        return _parse_planner_entry(obj, ts, sid, step, include_thoughts)
    if etype == "GENERIC" and (obj.get("status") == "ERROR" or obj.get("error")):
        err_text = str(obj.get("error") or obj.get("content") or "").strip()
        if err_text:
            elines = err_text.splitlines()
            return [{
                "ts": ts, "level": "error", "session": sid, "step": step,
                "tool": "TOOL_ERR", "kind": "error", "target": elines[0][:140],
                "summary": f"ERROR {len(elines)}L", "body": "\n".join(elines[:60]),
            }]
    return []


def render_ansi_record(rec: dict) -> str:
    ts_raw = str(rec.get("ts") or "")
    ts_short = ts_raw[11:19] if len(ts_raw) >= 19 else ts_raw
    kind, tool = str(rec.get("kind") or ""), str(rec.get("tool") or "EVENT")
    target, summary, body = str(rec.get("target") or ""), str(rec.get("summary") or ""), str(rec.get("body") or "")
    rule = f"{DIM}{'─' * 72}{RESET}"
    if kind == "user":
        return f"\n{rule}\n{DIM}{ts_short}{RESET} {BOLD}{GREEN}[USER]{RESET} {DIM}({summary}){RESET}\n{BOLD}{body}{RESET}\n"
    if kind == "think":
        lines = "\n".join(f"{DIM}  {ln}{RESET}" for ln in body.splitlines())
        return f"\n{rule}\n{DIM}{ts_short}{RESET} {DIM}{CYAN}[THINK]{RESET} {DIM}({summary}){RESET}\n{lines}\n"
    if kind == "assistant":
        return f"\n{rule}\n{DIM}{ts_short}{RESET} {BOLD}{BLUE}[ASSISTANT]{RESET} {DIM}({summary}){RESET}\n{body}\n"
    if kind == "call":
        txt = body or target
        return f"\n{rule}\n{DIM}{ts_short}{RESET} {BOLD}{YELLOW}[{tool}]{RESET} {DIM}({summary}){RESET}\n{YELLOW}{txt}{RESET}\n"
    if kind == "error":
        return f"\n{rule}\n{DIM}{ts_short}{RESET} {BOLD}{RED}[{tool}]{RESET} {DIM}({summary}){RESET}\n{RED}{body}{RESET}\n"
    hdr = f"{DIM}{ts_short}{RESET} {BOLD}{MAGENTA}[{tool}]{RESET} {target} {DIM}({summary}){RESET}"
    return f"\n{rule}\n{hdr}\n{body}\n" if body else f"\n{rule}\n{hdr}\n"


def _append_bounded(path: Path, text: str, max_bytes: int) -> None:
    if path.exists() and path.stat().st_size > max_bytes:
        path.write_text("", encoding="utf-8")
    with path.open("a", encoding="utf-8") as f:
        f.write(text)


def _load_sync_state(state_path: Path, tx_path: Path) -> tuple[int, int]:
    if not state_path.exists():
        return 0, -1
    with contextlib.suppress(Exception):
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and loaded.get("path") == str(tx_path):
            return int(loaded.get("offset", 0)), int(loaded.get("last_step", -1))
    return 0, -1


def _decode_chunk_records(
    chunk: bytes,
    sid: str,
    last_step: int,
    include_thoughts: bool,
    wrap_width: int = DEFAULT_WRAP_WIDTH,
    wrap_kinds: Iterable[str] = DEFAULT_WRAP_KINDS,
    on_record: Callable[[dict], None] | None = None,
) -> tuple[list[str], list[str], int]:
    jsonl_lines, ansi_blocks = [], []
    for line in chunk.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        step = obj.get("step_index")
        if isinstance(step, int) and step <= last_step:
            continue
        for rec in parse_transcript_entry(obj, sid, include_thoughts=include_thoughts):
            if on_record is not None:
                on_record(rec)
            rec = apply_wrap_to_record(rec, wrap_width=wrap_width, wrap_kinds=wrap_kinds)
            jsonl_lines.append(json.dumps(rec, ensure_ascii=False) + "\n")
            ansi_blocks.append(render_ansi_record(rec))
        if isinstance(step, int) and step > last_step:
            last_step = step
    return jsonl_lines, ansi_blocks, last_step


def sync_session_transcript(
    conv_id: str,
    *,
    jsonl_dir: Path = DEFAULT_JSONL_DIR,
    stream_log: Path = DEFAULT_STREAM_LOG,
    roots: Iterable[tuple[str, Path]] | None = None,
    transcript_path: Path | None = None,
    include_thoughts: bool = True,
    wrap_width: int | None = None,
    wrap_kinds: Iterable[str] | None = None,
    on_record: Callable[[dict], None] | None = None,
) -> int:
    tx_path, full_id = transcript_path, conv_id
    if tx_path is None:
        info = find_transcript(conv_id, roots=roots)
        if not info:
            return 0
        tx_path, full_id = info["transcript"], info["id"]
    if not tx_path.exists():
        return 0

    wcfg = load_watch_config() if (wrap_width is None or wrap_kinds is None) else {}
    eff_width = wcfg["wrap_width"] if wrap_width is None else wrap_width
    eff_kinds = wcfg["wrap_kinds"] if wrap_kinds is None else list(wrap_kinds)

    sid = safe_id(full_id)[:8]
    jsonl_dir.mkdir(parents=True, exist_ok=True)
    lock_path, state_path = jsonl_dir / f"{sid}.tx.lock", jsonl_dir / f"{sid}.tx.json"
    with lock_path.open("a+", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            offset, last_step = _load_sync_state(state_path, tx_path)
            size = tx_path.stat().st_size
            if offset > size:
                offset, last_step = 0, -1
            if offset == size:
                return 0
            with tx_path.open("rb") as f:
                f.seek(offset)
                raw = f.read()
            last_nl = raw.rfind(b"\n")
            if last_nl < 0:
                return 0
            chunk = raw[: last_nl + 1]
            jsonl_lines, ansi_blocks, last_step = _decode_chunk_records(
                chunk, sid, last_step, include_thoughts, eff_width, eff_kinds, on_record=on_record
            )
            if jsonl_lines:
                payload = "".join(jsonl_lines)
                for fname in (f"{sid}.jsonl", "all.jsonl"):
                    _append_bounded(jsonl_dir / fname, payload, JSONL_MAX_BYTES)
            if ansi_blocks:
                ansi_payload = "".join(ansi_blocks)
                _append_bounded(jsonl_dir / f"{sid}.ansi.log", ansi_payload, STREAM_MAX_BYTES)
                if stream_log:
                    _append_bounded(stream_log, ansi_payload, STREAM_MAX_BYTES)
            tmp = state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({"path": str(tx_path), "offset": offset + len(chunk), "last_step": last_step}),
                encoding="utf-8",
            )
            os.replace(tmp, state_path)
            return len(jsonl_lines)
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def sync_recent_transcripts(
    *,
    max_age_seconds: float = 1800.0,
    jsonl_dir: Path = DEFAULT_JSONL_DIR,
    stream_log: Path = DEFAULT_STREAM_LOG,
    roots: Iterable[tuple[str, Path]] | None = None,
    include_thoughts: bool = True,
    wrap_width: int | None = None,
    wrap_kinds: Iterable[str] | None = None,
) -> int:
    now = datetime.datetime.now().timestamp()
    total = 0
    for s in discover_sessions(roots=roots, limit=15):
        if now - s["mtime"] <= max_age_seconds:
            total += sync_session_transcript(
                s["id"], jsonl_dir=jsonl_dir, stream_log=stream_log,
                transcript_path=s["transcript"], include_thoughts=include_thoughts,
                wrap_width=wrap_width, wrap_kinds=wrap_kinds,
            )
    return total
