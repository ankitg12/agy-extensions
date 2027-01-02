#!/usr/bin/env python3
"""WezTerm split-pane viewer for agy WebSearch, Compaction, IO diffs/reads, and tool calls.

Thin CLI & public facade over `viewer_render.py` (rendering + append-only `.stream.ansi`)
and `viewer_wezterm.py` (WezTerm pane management, theme refresh, side swap, and `ov` jumps).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import select
import shutil  # noqa: F401
import subprocess  # noqa: F401
import sys
import termios
import time
import tty
from collections.abc import Callable
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from viewer_render import (  # noqa: E402, F401
    BLUE,
    BOLD,
    BOLD_RE,
    CITE_RE,
    CODE_RE,
    CYAN,
    DIM,
    GREEN,
    IMAGE_EXTS,
    IO_DIR,
    MAGENTA,
    MAX_DISK_RENDER_BYTES,
    MAX_LABEL_LEN,
    MD_LINK_RE,
    OMP_THEME_FILE,
    OSC8_END,
    OSC8_START,
    OV_SECTION_DELIMITER,
    QUERY_RE,
    RED,
    REDIRECT_HOST,
    RESET,
    SOURCE_RE,
    STATE_DIR,
    THEME_MODE_FILE,
    TOOL_OUTPUT_DIR,
    UNDERLINE,
    WEZTERM_THEME_FILE,
    YELLOW,
    _bat_theme,
    _build_ov_cmd,
    _drain_playlist_to_writer,
    _find_cli,
    _format_inline,
    _format_io_header,
    _is_compaction_doc,
    _parse_search_doc,
    _parse_sources,
    _render_cmd_body,
    _render_code_with_bat,
    _render_edit_with_delta,
    _render_image_placeholder,
    _render_io_payload,
    _render_io_record_body,
    _render_io_record_entry,
    _render_markdown_lines,
    _render_plain_code_body,
    _render_plain_edit_body,
    _resolve_single_redirect,
    _run_formatter,
    _safe_conv,
    _should_render_full_write_from_disk,
    _theme_slug,
    _viewer_theme_is_dark,
    active_stream_path_for_list,
    file_uri,
    find_stream_section_line,
    format_url_label,
    osc8,
    render_search_markdown,
    resolve_sources,
    stream_paths_for_list,
    sync_stream_file,
)
from viewer_wezterm import (  # noqa: E402, F401
    DEFAULT_VIEWER_SIDE,
    DEFAULT_VIEWER_TARGET,
    VALID_VIEWER_SIDES,
    VALID_VIEWER_TARGETS,
    WIDE_COLS_THRESHOLD,
    _build_viewer_cmd,
    _close_stale_origin_viewer,
    _display_count,
    _ensure_viewer_pane,
    _guard_config_path,
    _kill_pane,
    _open_in_editor,
    _origin_lock,
    _origin_pane_alive,
    _origin_pane_cols,
    _read_live_pane_id,
    _read_origin_viewer,
    _resolve_origin_pane,
    _resolve_reopen_key,
    _resolve_viewer_target,
    _toggle_zoom,
    _viewer_config,
    _viewer_side,
    _viewer_target,
    _wezterm_bin,
    _wezterm_list,
    choose_split_args,
    close_viewer,
    ensure_image_pane,
    ensure_session_viewer,
    find_live_viewer_pane,
    flip_viewer_side,
    flip_viewer_target,
    is_subagent_payload,
    jump_viewer_to_line,
    reopen_viewer,
)


def notify_search_result(
    md_path: Path,
    conv_id: str,
    origin_pane: str | None = None,
    state_dir: Path = STATE_DIR,
    target: str | None = None,
) -> int | None:
    origin_id = _resolve_origin_pane(origin_pane)
    if origin_id is None:
        return None

    wez_bin = _wezterm_bin()
    if not wez_bin:
        return None

    state_dir.mkdir(parents=True, exist_ok=True)
    key = _safe_conv(conv_id)
    list_path = state_dir / f"{key}.list"

    with _origin_lock(state_dir, origin_id):
        with list_path.open("a", encoding="utf-8") as lf:
            lf.write(str(md_path) + "\n")
        sync_stream_file(list_path)
        return _ensure_viewer_pane(
            wez_bin,
            origin_id,
            key,
            state_dir,
            target,
            script_path=str(Path(__file__).resolve()),
        )


def notify_io_record(
    rec: dict,
    conv_id: str,
    *,
    origin_pane: str | None = None,
    out_dir: Path = TOOL_OUTPUT_DIR,
    state_dir: Path = STATE_DIR,
    target: str | None = None,
) -> int | None:
    origin_id = _resolve_origin_pane(origin_pane)
    if origin_id is None:
        return None
    rec_path = _record_realpath(rec)
    open_line = rec.get("start") if isinstance(rec.get("start"), int) and rec["start"] > 0 else None
    summary = str(rec.get("summary") or "")
    kind = str(rec.get("kind") or "io").lower()
    if kind in ("user", "input", "skill", "rule", "inject"):
        short_name = str(rec.get("tool") or kind.upper())
    elif rec_path:
        short_name = rec_path.replace(str(Path.home()), "~", 1)
    else:
        short_name = str(rec.get("target") or "IO")
    title = f"{short_name} ({summary})" if summary else short_name
    payload: dict[str, object] = {
        "path": rec_path,
        "line": open_line,
        "title": title,
        "records": [rec],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{_safe_conv(conv_id)[:8]}-{kind}-{time.time_ns()}-{os.getpid()}.io.json"
    tmp_path = out_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, out_path)
    pane_id = notify_search_result(
        out_path, conv_id, origin_pane=str(origin_id), state_dir=state_dir, target=target
    )
    if rec_path and (kind == "image" or Path(rec_path).suffix.lower() in IMAGE_EXTS):
        ensure_image_pane(
            Path(rec_path),
            conv_id,
            origin_pane=str(origin_id),
            state_dir=state_dir,
            script_path=str(Path(__file__).resolve()),
        )
    return pane_id


def _record_realpath(rec: dict) -> str:
    raw = str(rec.get("path") or rec.get("target") or "").strip()
    if not raw or raw.startswith("$ "):
        return ""
    return os.path.realpath(os.path.expanduser(raw))


def _try_jump_live_viewer(
    pane_id: str,
    conv_id: str,
    state_dir: Path,
    *,
    kinds: set[str] | None = None,
    path: str = "",
    query: str = "",
    line: int | None = None,
) -> bool:
    """Jump the currently open viewer pane straight to a matching existing section if present."""
    origin_id = _resolve_origin_pane(pane_id)
    if origin_id is None:
        return False
    key = _safe_conv(conv_id)
    live = find_live_viewer_pane(origin_id, key, state_dir)
    if live is None:
        return False
    wez_bin, viewer_pane_id = live
    list_path = state_dir / f"{key}.list"
    if not list_path.is_file():
        return False
    section_line = find_stream_section_line(
        list_path,
        kinds=kinds,
        path=path,
        query=query,
        line=line,
    )
    if section_line is None:
        return False
    return jump_viewer_to_line(viewer_pane_id, section_line, wez_bin=wez_bin)


def _match_io_records(records: list[dict], target_path: str, line: int | None) -> list[dict]:
    target_real = os.path.realpath(os.path.expanduser(target_path))
    target_name = os.path.basename(target_real)
    io_recs = [r for r in records if r.get("kind") in ("read", "edit", "write", "image")]
    exact = [r for r in io_recs if _record_realpath(r) == target_real]
    matched = exact
    if not matched and target_name:
        by_name = [r for r in io_recs if os.path.basename(_record_realpath(r)) == target_name]
        unique_paths = {_record_realpath(r) for r in by_name if _record_realpath(r)}
        if len(unique_paths) == 1:
            matched = by_name
    if not matched:
        return []
    if line is not None and line > 0:
        in_range = [
            r
            for r in matched
            if isinstance(r.get("start"), int)
            and isinstance(r.get("end"), int)
            and r["start"] <= line <= max(r["end"], r["start"])
        ]
        if in_range:
            return in_range[-3:]
    return matched[-3:]


def show_io_for_path(
    pane_id: str,
    path: str,
    line: int | None = None,
    *,
    io_dir: Path = IO_DIR,
    out_dir: Path = TOOL_OUTPUT_DIR,
    state_dir: Path = STATE_DIR,
) -> int:
    loaded = _load_conv_records(pane_id, io_dir)
    if loaded is None:
        return 2
    conv_id, records = loaded
    matched = _match_io_records(records, path, line)
    if not matched:
        return 2

    resolved_src = _record_realpath(matched[-1]) or os.path.realpath(os.path.expanduser(path))
    open_line = line
    if open_line is None:
        last_start = matched[-1].get("start")
        if isinstance(last_start, int) and last_start > 0:
            open_line = last_start

    if _try_jump_live_viewer(
        pane_id,
        conv_id,
        state_dir,
        kinds={"read", "edit", "write", "image"},
        path=resolved_src,
        line=open_line,
    ):
        if Path(resolved_src).suffix.lower() in IMAGE_EXTS:
            ensure_image_pane(
                Path(resolved_src),
                conv_id,
                origin_pane=pane_id,
                state_dir=state_dir,
                script_path=str(Path(__file__).resolve()),
            )
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{_safe_conv(conv_id)[:8]}-io-{time.time_ns()}-{os.getpid()}.io.json"
    tmp_path = out_path.with_suffix(".tmp")
    tmp_path.write_text(
        json.dumps({"path": resolved_src, "line": open_line, "records": matched}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_path, out_path)
    pane = notify_search_result(out_path, conv_id, origin_pane=pane_id, state_dir=state_dir)
    if Path(resolved_src).suffix.lower() in IMAGE_EXTS:
        ensure_image_pane(
            Path(resolved_src),
            conv_id,
            origin_pane=pane_id,
            state_dir=state_dir,
            script_path=str(Path(__file__).resolve()),
        )
    return 0 if pane is not None else 2


_TOOL_ALIASES: dict[str, tuple[str, ...]] = {
    "bash": ("run_command",),
    "run": ("run_command",),
    "runcommand": ("run_command",),
    "read": ("read_file",),
    "readfile": ("read_file",),
    "edit": ("edit_file",),
    "editfile": ("edit_file",),
    "update": ("edit_file",),
    "write": ("write_file",),
    "writefile": ("write_file",),
    "create": ("write_file",),
    "websearch": ("search_web",),
    "searchweb": ("search_web",),
}
_SPILL_PATH_RE = re.compile(r"saved search_web output to (/[^\s\]]+\.md)")


def _normalize_tool_names(tool_label: str) -> set[str]:
    raw = tool_label.strip()
    if not raw:
        return set()
    lower = raw.lower()
    if lower in _TOOL_ALIASES:
        return set(_TOOL_ALIASES[lower])
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", raw).lower()
    return {lower, snake}


def _clean_tool_arg(arg_snippet: str) -> str:
    cleaned = re.sub(r"\s*\(ctrl\+o to (?:collapse|expand)\)\s*$", "", arg_snippet.strip())
    if cleaned.endswith(")") and cleaned.count(")") > cleaned.count("("):
        cleaned = cleaned[:-1].strip()
    return cleaned.strip("\"' ")


def _score_tool_record(rec: dict, needle: str) -> int:
    if not needle:
        return 1
    hay_target = str(rec.get("target") or "")
    hay_path = str(rec.get("path") or "")
    hay_body = str(rec.get("body") or "")
    hay_cmd = hay_target[2:].strip() if hay_target.startswith("$ ") else hay_target
    expanded = os.path.expanduser(needle)
    low_needle = expanded.lower()

    if hay_path and os.path.realpath(expanded) == os.path.realpath(os.path.expanduser(hay_path)):
        return 100
    if hay_cmd.lower().startswith(low_needle[:48]):
        return 90
    if low_needle in hay_target.lower() or low_needle in hay_path.lower():
        return 80
    if low_needle[:48] in hay_body.lower():
        return 60
    tokens = [tok for tok in re.split(r"[\s/,=:()\"']+", low_needle) if len(tok) >= 3]
    if not tokens:
        return 0
    combined = f"{hay_target} {hay_path} {hay_body[:800]}".lower()
    hits = sum(1 for tok in tokens if tok in combined)
    return int(50 * hits / len(tokens)) if hits else 0


def _load_conv_records(pane_id: str, io_dir: Path) -> tuple[str, list[dict]] | None:
    ptr = io_dir / f"pane-{_safe_conv(pane_id)}.conv"
    if not ptr.is_file():
        return None
    conv_id = ptr.read_text(encoding="utf-8", errors="replace").strip()
    if not conv_id:
        return None
    jsonl_path = io_dir / f"{_safe_conv(conv_id)[:8]}.jsonl"
    if not jsonl_path.is_file():
        return None
    records: list[dict] = []
    for raw_line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        with contextlib.suppress(json.JSONDecodeError):
            records.append(json.loads(raw_line))
    return conv_id, records


def _resolve_search_spill(best_rec: dict, conv_id: str, out_dir: Path) -> Path | None:
    step = best_rec.get("step")
    if isinstance(step, int) and step > 0:
        matches = sorted(out_dir.glob(f"{_safe_conv(conv_id)[:8]}-s{step}-search_web-*.md"))
        if matches:
            return matches[-1]
    compact_body = re.sub(r"\s+", " ", str(best_rec.get("body") or ""))
    m = _SPILL_PATH_RE.search(compact_body)
    if m and Path(m.group(1)).is_file():
        return Path(m.group(1))
    return None


def show_tool_for_query(
    pane_id: str,
    tool_label: str,
    arg_snippet: str = "",
    *,
    io_dir: Path = IO_DIR,
    out_dir: Path = TOOL_OUTPUT_DIR,
    state_dir: Path = STATE_DIR,
) -> int:
    loaded = _load_conv_records(pane_id, io_dir)
    if loaded is None:
        return 2
    conv_id, records = loaded
    names = _normalize_tool_names(tool_label)
    candidates = [
        r
        for r in records
        if r.get("kind") not in ("call", "think", "assistant")
        and str(r.get("tool") or "").lower() in names
    ]
    if not candidates:
        return 2

    needle = _clean_tool_arg(arg_snippet)
    scored = [(i, _score_tool_record(rec, needle), rec) for i, rec in enumerate(candidates)]
    best_score = max(s for _, s, _ in scored)
    best_rec = max((item for item in scored if item[1] == best_score), key=lambda item: item[0])[2]

    if str(best_rec.get("tool") or "").lower() == "search_web":
        spill_path = _resolve_search_spill(best_rec, conv_id, out_dir)
        if spill_path is not None:
            if _try_jump_live_viewer(pane_id, conv_id, state_dir, path=str(spill_path)):
                return 0
            pane = notify_search_result(spill_path, conv_id, origin_pane=pane_id, state_dir=state_dir)
            return 0 if pane is not None else 2

    rec_kind = str(best_rec.get("kind") or "").lower()
    rec_tool = str(best_rec.get("tool") or "")
    rec_path = _record_realpath(best_rec) if rec_kind in ("read", "edit", "write") else ""
    open_line = best_rec.get("start") if isinstance(best_rec.get("start"), int) and best_rec["start"] > 0 else None

    if _try_jump_live_viewer(
        pane_id,
        conv_id,
        state_dir,
        kinds={k for k in (rec_kind, rec_tool) if k},
        path=rec_path,
        query=str(best_rec.get("target") or needle),
        line=open_line,
    ):
        return 0

    payload: dict[str, object] = {
        "path": rec_path,
        "line": open_line,
        "title": f"{tool_label}({needle[:64]})" if needle else tool_label,
        "records": [best_rec],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{_safe_conv(conv_id)[:8]}-tool-{int(time.time() * 1000)}.io.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    pane = notify_search_result(out_path, conv_id, origin_pane=pane_id, state_dir=state_dir)
    return 0 if pane is not None else 2


def _playlist_title(md_path: Path) -> str:
    if md_path.name.endswith(".io.json"):
        return "IO Preview"
    if "-compaction-" in md_path.name:
        return "Compaction Summary"
    return "WebSearch"


def _handle_playlist_key(ch: bytes, latest_md: Path | None, wez_bin: str | None) -> bool:
    """Return True if the viewer should exit."""
    if not ch or ch in (b"q", b"Q", b"\x1b", b"\x03", b"\x04"):
        return True
    if ch in (b"o", b"O") and latest_md is not None:
        _open_in_editor(latest_md)
    elif ch in (b"z", b"Z"):
        _toggle_zoom(wez_bin)
    return False


def _drain_playlist_fallback(
    list_path: Path,
    seen: int,
    latest_md: Path | None,
) -> tuple[int, Path | None]:
    if not list_path.exists():
        return seen, latest_md
    entries = [
        line.strip()
        for line in list_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    while seen < len(entries):
        md_path = Path(entries[seen])
        seen += 1
        latest_md = md_path
        sys.stdout.write(f"\033]2;{_playlist_title(md_path)}\007")
        sys.stdout.write(render_search_markdown(md_path, index=seen))
        sys.stdout.flush()
    return seen, latest_md


def _run_cbreak_watch_loop(
    step_fn: Callable[[], None],
    key_fn: Callable[[bytes], bool],
    origin_pane: int | None,
    wez_bin: str | None,
    *,
    interval: float = 0.25,
    alive_every: int = 12,
) -> int:
    stdin_fd = sys.stdin.fileno() if sys.stdin.isatty() else None
    old_tty = termios.tcgetattr(stdin_fd) if stdin_fd is not None else None
    ticks = 0
    try:
        if stdin_fd is not None:
            tty.setcbreak(stdin_fd)
        while True:
            step_fn()
            if stdin_fd is not None:
                ready, _, _ = select.select([stdin_fd], [], [], interval)
                if ready and key_fn(os.read(stdin_fd, 8)):
                    return 0
            else:
                time.sleep(interval)
            ticks += 1
            if ticks % alive_every == 0 and not _origin_pane_alive(wez_bin, origin_pane):
                return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if stdin_fd is not None and old_tty is not None:
            with contextlib.suppress(Exception):
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_tty)


def _watch_playlist_fallback(list_path: Path, origin_pane: int | None) -> int:
    wez_bin = _wezterm_bin()
    state: dict[str, Any] = {"seen": 0, "latest": None}

    def step() -> None:
        state["seen"], state["latest"] = _drain_playlist_fallback(list_path, state["seen"], state["latest"])

    return _run_cbreak_watch_loop(
        step,
        lambda ch: _handle_playlist_key(ch, state["latest"], wez_bin),
        origin_pane,
        wez_bin,
        interval=0.2,
        alive_every=15,
    )


def _draw_native_image(wez_bin: str | None, img_path: Path) -> None:
    sys.stdout.write("\033[2J\033[H")
    kb = 0
    with contextlib.suppress(OSError):
        kb = max(1, round(img_path.stat().st_size / 1024))
    sys.stdout.write(
        f"{DIM}━━━{RESET} {BOLD}{MAGENTA}Image Preview{RESET} {BOLD}{img_path.name}{RESET} "
        f"{DIM}({kb} KB · o open · q close){RESET}\n"
    )
    sys.stdout.flush()
    if wez_bin and img_path.is_file():
        subprocess.run(
            [wez_bin, "imgcat", "--width", "100%", "--height", "90%", str(img_path)],
            check=False,
        )
    else:
        sys.stdout.write(f"{img_path}\n")
        sys.stdout.flush()


def _read_image_pointer(state_path: Path) -> tuple[float, Path | None]:
    if not state_path.is_file():
        return 0.0, None
    with contextlib.suppress(OSError):
        mtime = state_path.stat().st_mtime
        raw = state_path.read_text(encoding="utf-8").strip()
        return mtime, (Path(raw) if raw else None)
    return 0.0, None


def _handle_image_key(ch: bytes, current_img: Path | None) -> bool:
    if ch in (b"q", b"Q", b"\x03", b"\x04"):
        return True
    if ch in (b"o", b"O") and current_img and current_img.is_file():
        opener = shutil.which("open") or shutil.which("xdg-open")
        if opener:
            subprocess.Popen([opener, str(current_img)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return False


def watch_image(image_state_path: Path, origin_pane: int | None) -> int:
    sys.stdout.write("\033]2;agy image\007")
    sys.stdout.flush()
    wez_bin = _wezterm_bin()
    state: dict[str, Any] = {"mtime": -1.0, "img": None}

    def step() -> None:
        mtime, img = _read_image_pointer(image_state_path)
        if img is not None and mtime != state["mtime"]:
            state["mtime"] = mtime
            state["img"] = img
            _draw_native_image(wez_bin, img)

    return _run_cbreak_watch_loop(
        step,
        lambda ch: _handle_image_key(ch, state["img"]),
        origin_pane,
        wez_bin,
        interval=0.25,
        alive_every=12,
    )


def watch_playlist(list_path: Path, origin_pane: int | None) -> int:
    sys.stdout.write("\033]2;agy viewer\007")
    sys.stdout.flush()
    ov_bin = _find_cli("ov") if sys.stdin.isatty() and not os.environ.get("AGY_VIEWER_NO_OV") else None
    if ov_bin:
        sync_stream_file(list_path)
        cmd = _build_ov_cmd(ov_bin, active_stream_path_for_list(list_path))
        os.execv(ov_bin, cmd)
    return _watch_playlist_fallback(list_path, origin_pane)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="WezTerm split-pane viewer for agy WebSearch, Compaction, IO, and tool calls.")
    parser.add_argument("--watch", type=Path, help="Playlist file of spilled .md/.io.json paths to watch.")
    parser.add_argument("--watch-image", type=Path, help="Image pointer file to render natively via `wezterm imgcat`.")
    parser.add_argument("--origin-pane", type=int, default=None, help="Originating WezTerm pane ID.")
    parser.add_argument("--reopen", action="store_true", help="Reopen the saved live viewer split for --origin-pane.")
    parser.add_argument("--refresh", action="store_true", help="With --reopen, close any open viewer and respawn with current theme/side.")
    parser.add_argument("--only-if-open", action="store_true", help="With --reopen, no-op unless a viewer pane is already open.")
    parser.add_argument("--flip-side", action="store_true", help="With --reopen, flip viewer.side (left<->right) in agy-guard.json and reopen.")
    parser.add_argument("--flip-target", action="store_true", help="With --reopen, toggle viewer.target (pane<->window) in agy-guard.json and move viewer.")
    parser.add_argument("--close", action="store_true", help="Close any live viewer split owned by --origin-pane.")
    parser.add_argument("--keep-conv", default="", help="With --close, keep the viewer open if it already shows this conversation ID.")
    parser.add_argument("--notify", type=Path, help="Append a spilled .md file and open/reuse the viewer pane.")
    parser.add_argument("--conv", default="", help="Conversation ID for --notify or --reopen.")
    parser.add_argument("--render", type=Path, help="Render a single spilled .md/.io.json file to stdout and exit.")
    parser.add_argument("--show-io", action="store_true", help="Show or jump to recorded read/edit/write ops for a file in the WezTerm split.")
    parser.add_argument("--show-tool", action="store_true", help="Show or jump to a clicked agy tool call (Bash, Read, Edit, Create, WebSearch).")
    parser.add_argument("--pane", default="", help="Originating WezTerm pane ID for --show-io/--show-tool.")
    parser.add_argument("--path", default="", help="Clicked file path for --show-io.")
    parser.add_argument("--tool", default="", help="Clicked tool label for --show-tool (e.g. Bash, Read, Edit, WebSearch).")
    parser.add_argument("--query", default="", help="Argument snippet captured next to the clicked tool label.")
    parser.add_argument("--line", type=int, default=None, help="Optional line number for --show-io.")
    return parser


def _dispatch_pane_lifecycle(args: argparse.Namespace) -> int | None:
    origin_arg = str(args.origin_pane) if args.origin_pane is not None else None
    if args.close:
        keep_key = _safe_conv(args.keep_conv) if args.keep_conv else None
        close_viewer(origin_arg, keep_conv_key=keep_key)
        return 0
    if args.reopen:
        if args.conv and not (args.refresh or args.only_if_open or args.flip_side or args.flip_target):
            pane = ensure_session_viewer(args.conv, origin_arg)
            return 0 if pane is not None else 1
        pane = reopen_viewer(
            origin_arg,
            refresh=args.refresh,
            only_if_open=args.only_if_open,
            flip_side=args.flip_side,
            flip_target=args.flip_target,
        )
        return 0 if pane is not None or args.only_if_open else 1
    return None


def main() -> int:
    parser = _build_arg_parser()
    args = parser.parse_args()

    if args.show_io:
        return show_io_for_path(args.pane, args.path, args.line) if (args.pane and args.path) else 2
    if args.show_tool:
        return show_tool_for_query(args.pane, args.tool, args.query) if (args.pane and args.tool) else 2
    if args.render is not None:
        sys.stdout.write(render_search_markdown(args.render, index=1))
        return 0
    lifecycle_rc = _dispatch_pane_lifecycle(args)
    if lifecycle_rc is not None:
        return lifecycle_rc
    if args.notify is not None:
        notify_search_result(args.notify, args.conv or "session")
        return 0
    if args.watch_image is not None:
        return watch_image(args.watch_image, args.origin_pane)
    if args.watch is not None:
        return watch_playlist(args.watch, args.origin_pane)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
