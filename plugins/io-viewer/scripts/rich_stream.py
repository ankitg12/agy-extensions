#!/usr/bin/env python3
"""Rich terminal renderer & live follower for /tmp/agy-io/*.jsonl streams."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import time
from pathlib import Path

from rich import box
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape as _esc
from rich.panel import Panel
from rich.rule import Rule
from rich.syntax import Syntax
from rich.text import Text

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from viewer_render import (  # noqa: E402
    _theme_slug,
    _viewer_theme_is_dark,
    atomic_write_text,
)

EXT_LEXER = {
    ".py": "python", ".ts": "typescript", ".tsx": "tsx", ".js": "javascript", ".jsx": "jsx",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".json": "json", ".jsonl": "json",
    ".yml": "yaml", ".yaml": "yaml", ".toml": "toml", ".md": "markdown",
    ".go": "go", ".rs": "rust", ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp",
    ".html": "html", ".css": "css", ".sql": "sql", ".xml": "xml",
}
_LINE_PREFIX_RE = re.compile(r"^\s*(\d+)\s*\|\s?(.*)$")


def _syntax_theme() -> str:
    return "ansi_dark" if _viewer_theme_is_dark() else "ansi_light"


def _lexer_for(target: str) -> str:
    return EXT_LEXER.get(Path(target).suffix.lower(), "text")


def _strip_numbered_lines(body: str) -> tuple[str, int]:
    lines = body.splitlines()
    if not lines:
        return "", 1
    first_num: int | None = None
    cleaned: list[str] = []
    for ln in lines:
        m = _LINE_PREFIX_RE.match(ln)
        if m:
            if first_num is None:
                first_num = int(m.group(1))
            cleaned.append(m.group(2))
        else:
            cleaned.append(ln)
    return "\n".join(cleaned), first_num if first_num is not None else 1


def _split_cmd_body(body: str) -> tuple[str, str]:
    lines = body.splitlines()
    cmd_lines: list[str] = []
    idx = 0
    if idx < len(lines) and lines[idx].startswith("# "):
        cmd_lines.append(lines[idx])
        idx += 1
    if idx < len(lines) and lines[idx].startswith("$ "):
        cmd_lines.append(lines[idx])
        idx += 1
    return "\n".join(cmd_lines), "\n".join(lines[idx:])


def _apply_fold(body: str, max_lines: int) -> str:
    if not body or max_lines <= 0:
        return body
    lines = body.splitlines()
    if len(lines) <= max_lines:
        return body
    return "\n".join(lines[:max_lines]) + f"\n… (+{len(lines) - max_lines} more lines)"


def _render_panel_kind(console: Console, rec: dict, ts: str, sid: str, body: str) -> bool:
    kind = str(rec.get("kind") or "")
    tool = str(rec.get("tool") or kind.upper())
    target = str(rec.get("target") or "")
    summary = str(rec.get("summary") or "")

    if kind == "session":
        console.print(Rule(f"[bold bright_cyan]SESSION[/] [bold]{_esc(target)}[/] [dim]{ts}[/]", style="bright_cyan", characters="═"))
        return True
    if kind == "user":
        title = f"[bold green]USER[/] [dim]{ts} \\[{_esc(sid)}] ({_esc(summary)})[/]"
        console.print(Panel(Markdown(body), title=title, title_align="left", border_style="green", box=box.ROUNDED))
        return True
    if kind == "think":
        title = f"[dim cyan]THINK[/] [dim]{ts} \\[{_esc(sid)}] ({_esc(summary)})[/]"
        console.print(Panel(Markdown(body), title=title, title_align="left", border_style="dim cyan", style="dim", box=box.ROUNDED))
        return True
    if kind == "assistant":
        meta = f"{target} · {summary}" if target and target != summary else summary
        title = f"[bold blue]ASSISTANT[/] [dim]{ts} \\[{_esc(sid)}] ({_esc(meta)})[/]"
        console.print(Panel(Markdown(body), title=title, title_align="left", border_style="blue", box=box.ROUNDED))
        return True
    if kind == "error":
        title = f"[bold red]{_esc(tool)}[/] [dim]{ts} \\[{_esc(sid)}] ({_esc(summary)})[/]"
        console.print(Panel(Text(body, style="red"), title=title, title_align="left", border_style="red", box=box.ROUNDED))
        return True
    return False


def _render_code_kind(console: Console, rec: dict, ts: str, sid: str, body: str, word_wrap: bool) -> bool:
    kind = str(rec.get("kind") or "")
    target = str(rec.get("target") or "")
    summary = str(rec.get("summary") or "")

    if kind in ("read", "write"):
        color = "cyan" if kind == "read" else "green"
        badge = "READ" if kind == "read" else "WRITE"
        console.print(Rule(f"[bold {color}]{badge}[/] [bold]{_esc(target)}[/] [dim]({_esc(summary)}) {ts} \\[{_esc(sid)}][/]", style=color, align="left"))
        if body:
            code, start_line = _strip_numbered_lines(body)
            console.print(Syntax(code, _lexer_for(target), theme=_syntax_theme(), line_numbers=True, start_line=start_line, word_wrap=word_wrap))
        return True
    if kind == "edit":
        console.print(Rule(f"[bold yellow]EDIT[/] [bold]{_esc(target)}[/] [dim]({_esc(summary)}) {ts} \\[{_esc(sid)}][/]", style="yellow", align="left"))
        if body:
            console.print(Syntax(body, "diff", theme=_syntax_theme(), word_wrap=word_wrap))
        return True
    return False


def render_record(
    console: Console,
    rec: dict,
    *,
    fold_lines: dict[str, int] | None = None,
    word_wrap: bool = True,
) -> None:
    ts_raw = str(rec.get("ts") or "")
    ts = ts_raw[11:19] if len(ts_raw) >= 19 else ts_raw
    sid = str(rec.get("session") or "")[:8]
    kind = str(rec.get("kind") or "").lower()
    raw_body = str(rec.get("body") or "")
    body = _apply_fold(raw_body, int((fold_lines or {}).get(kind, 0)))

    if _render_panel_kind(console, rec, ts, sid, body):
        return
    if _render_code_kind(console, rec, ts, sid, body, word_wrap):
        return

    tool = str(rec.get("tool") or kind.upper() or "TOOL")
    target = str(rec.get("target") or "")
    summary = str(rec.get("summary") or "")
    is_err = str(rec.get("level") or "") == "error"
    overflow = "fold" if word_wrap else "crop"

    if kind == "call":
        console.print(Rule(f"[bold yellow]{_esc(tool)}[/] [dim]{ts} \\[{_esc(sid)}] ({_esc(summary)})[/]", style="yellow", align="left"))
        txt = body or target
        if tool == "CALL:run_command" and txt:
            console.print(Syntax(txt, "bash", theme=_syntax_theme(), word_wrap=word_wrap))
        elif txt.startswith(("{", "[")):
            console.print(Syntax(txt, "json", theme=_syntax_theme(), word_wrap=word_wrap))
        elif txt:
            console.print(Text(txt, style="yellow", overflow=overflow))
        return

    if kind == "cmd":
        color = "red" if is_err else "magenta"
        badge = "CMD ERR" if is_err else "CMD"
        console.print(Rule(f"[bold {color}]{badge}[/] [dim]{ts} \\[{_esc(sid)}] ({_esc(summary)})[/]", style=color, align="left"))
        cmd_block, out_block = _split_cmd_body(body)
        if cmd_block:
            console.print(Syntax(cmd_block, "bash", theme=_syntax_theme(), word_wrap=word_wrap))
        if out_block:
            console.print(Text(out_block, style="red" if is_err else "", overflow=overflow))
        return

    color = "red" if is_err else "magenta"
    console.print(Rule(f"[bold {color}]{_esc(tool)}[/] [dim]{ts} \\[{_esc(sid)}] ({_esc(summary)})[/]", style=color, align="left"))
    if body:
        console.print(Text(body, style="red" if is_err else "", overflow=overflow))


def _parse_lines(lines: list[str], include_thoughts: bool) -> list[dict]:
    out: list[dict] = []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and (include_thoughts or rec.get("kind") != "think"):
            out.append(rec)
    return out


def _render_records_ansi(
    records: list[dict],
    *,
    fold_lines: dict[str, int] | None = None,
    word_wrap: bool = True,
    width: int = 120,
) -> str:
    buf = io.StringIO()
    con = Console(file=buf, width=width, force_terminal=True, color_system="truecolor", highlight=False)
    for rec in records:
        render_record(con, rec, fold_lines=fold_lines, word_wrap=word_wrap)
    return buf.getvalue()


def _emit_records(
    records: list[dict],
    *,
    con: Console,
    active_stream: Path | None,
    conv_id: str,
    fold_lines: dict[str, int] | None,
    word_wrap: bool,
    replace_stream: bool = False,
    show_images: bool = False,
) -> None:
    if active_stream is not None:
        ansi = _render_records_ansi(records, fold_lines=fold_lines, word_wrap=word_wrap)
        if replace_stream:
            atomic_write_text(active_stream, ansi)
        elif ansi:
            with active_stream.open("a", encoding="utf-8") as fh:
                fh.write(ansi)
    else:
        if replace_stream:
            con.clear()
        for rec in records:
            render_record(con, rec, fold_lines=fold_lines, word_wrap=word_wrap)
    if show_images:
        with contextlib.suppress(Exception):
            import viewer_wezterm

            for rec in records:
                viewer_wezterm.maybe_open_image_sidecar(str(rec.get("target") or ""), conv_id)


def _read_appended_records(jsonl_path: Path, offset: int, include_thoughts: bool) -> tuple[int, list[dict]]:
    try:
        size = jsonl_path.stat().st_size
    except OSError:
        return offset, []
    if size < offset:
        offset = 0
    if size == offset:
        return offset, []
    with jsonl_path.open("rb") as f:
        f.seek(offset)
        chunk = f.read()
    nl = chunk.rfind(b"\n")
    if nl < 0:
        return offset, []
    new_offset = offset + nl + 1
    recs = _parse_lines(chunk[: nl + 1].decode("utf-8", errors="replace").splitlines(), include_thoughts)
    return new_offset, recs


def follow_jsonl(
    jsonl_path: Path,
    *,
    initial_events: int = 25,
    include_thoughts: bool = True,
    fold_lines: dict[str, int] | None = None,
    word_wrap: bool = True,
    poll_s: float = 0.15,
    once: bool = False,
    console: Console | None = None,
    active_stream: Path | None = None,
) -> int:
    """Render last initial_events from jsonl_path, then live-follow with zero-flicker theme reload."""
    con = console or Console(highlight=False)
    jsonl_path.touch(exist_ok=True)
    raw = jsonl_path.read_bytes()
    last_nl = raw.rfind(b"\n")
    offset = last_nl + 1 if last_nl >= 0 else 0
    recs = _parse_lines(raw[:offset].decode("utf-8", errors="replace").splitlines(), include_thoughts)
    shown = recs[-initial_events:] if initial_events > 0 else recs
    conv_id = jsonl_path.stem
    theme_slug = _theme_slug()
    _emit_records(
        shown,
        con=con,
        active_stream=active_stream,
        conv_id=conv_id,
        fold_lines=fold_lines,
        word_wrap=word_wrap,
        replace_stream=active_stream is not None,
        show_images=not once,
    )
    count = len(shown)
    if once:
        return count

    history = list(shown)
    max_history = max(initial_events, 60)
    try:
        while True:
            time.sleep(max(0.05, poll_s))
            cur_theme = _theme_slug()
            if cur_theme != theme_slug:
                theme_slug = cur_theme
                _emit_records(
                    history,
                    con=con,
                    active_stream=active_stream,
                    conv_id=conv_id,
                    fold_lines=fold_lines,
                    word_wrap=word_wrap,
                    replace_stream=True,
                )
            offset, new_recs = _read_appended_records(jsonl_path, offset, include_thoughts)
            if not new_recs:
                continue
            history.extend(new_recs)
            if len(history) > max_history:
                history = history[-max_history:]
            _emit_records(
                new_recs,
                con=con,
                active_stream=active_stream,
                conv_id=conv_id,
                fold_lines=fold_lines,
                word_wrap=word_wrap,
                show_images=True,
            )
            count += len(new_recs)
    except KeyboardInterrupt:
        return count
