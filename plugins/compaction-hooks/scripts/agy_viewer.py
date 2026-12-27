#!/usr/bin/env python3
"""WezTerm split-pane viewer for agy WebSearch, Compaction, IO diffs/reads, and tool calls.

Reuses one adaptive pane per conversation (returning focus immediately to `agy`),
with `delta`/`bat` rendering, clickable OSC-8 links, `z` zoom-to-overlay, and `o`
for VS Code.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

STATE_DIR = Path("/tmp/agy-viewer")
RENDER_CACHE_DIR = STATE_DIR / "render-cache"
IO_DIR = Path("/tmp/agy-io")
TOOL_OUTPUT_DIR = Path("/tmp/agy-tool-outputs")
WIDE_COLS_THRESHOLD = 150
OSC8_START = "\033]8;;"
OSC8_END = "\033\\"

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
UNDERLINE = "\033[4m"
RED = "\033[31m"
CYAN = "\033[36m"
BLUE = "\033[34m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
MAGENTA = "\033[35m"

QUERY_RE = re.compile(r'^The search for "(.+)" returned the following summary:\s*$')
SOURCE_RE = re.compile(r"^\[(\d+)\]\s+\[([^\]]+)\]\((https?://[^)\s]+)\)\s*$")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:https?|file)://[^)\s]+)\)")
CITE_RE = re.compile(r"\[(\d+)\]")
BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
CODE_RE = re.compile(r"`([^`]+)`")
REDIRECT_HOST = "vertexaisearch.cloud.google.com"
MAX_LABEL_LEN = 72


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        del fp, newurl  # signature fixed by HTTPRedirectHandler; redirects unwanted
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def format_url_label(url: str, fallback: str = "") -> str:
    """Turn a resolved URL into a readable `host/path` label for disambiguation."""
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if not host or host == REDIRECT_HOST:
        return fallback or url
    path = parts.path.rstrip("/")
    display = f"{host}{path}"
    if parts.query and len(display) < MAX_LABEL_LEN - 8:
        display = f"{display}?{parts.query}"
    if len(display) > MAX_LABEL_LEN:
        display = display[: MAX_LABEL_LEN - 1] + "…"
    return display


def _resolve_single_redirect(url: str, timeout: float = 1.5) -> str:
    parts = urlsplit(url)
    if parts.netloc.lower() != REDIRECT_HOST:
        return url
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "agy-viewer/1"})
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            loc = resp.headers.get("Location")
            return loc if loc and loc.startswith(("http://", "https://")) else url
    except urllib.error.HTTPError as exc:
        loc = exc.headers.get("Location") if exc.headers else None
        return loc if loc and loc.startswith(("http://", "https://")) else url
    except Exception:
        return url


def resolve_sources(
    sources: dict[str, tuple[str, str]],
    *,
    resolve_redirects: bool = True,
    timeout: float = 1.5,
) -> dict[str, tuple[str, str]]:
    if not sources:
        return {}
    if not resolve_redirects:
        return {
            num: (format_url_label(url, label), url)
            for num, (label, url) in sources.items()
        }
    resolved_urls: dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(sources))) as pool:
        futs = {
            pool.submit(_resolve_single_redirect, url, timeout): num
            for num, (_, url) in sources.items()
        }
        for fut in concurrent.futures.as_completed(futs):
            num = futs[fut]
            try:
                resolved_urls[num] = fut.result()
            except Exception:
                resolved_urls[num] = sources[num][1]
    out: dict[str, tuple[str, str]] = {}
    for num, (orig_label, orig_url) in sources.items():
        final_url = resolved_urls.get(num, orig_url)
        out[num] = (format_url_label(final_url, orig_label), final_url)
    return out


def osc8(url: str, label: str, style: str = f"{CYAN}{UNDERLINE}") -> str:
    return f"{OSC8_START}{url}{OSC8_END}{style}{label}{RESET}{OSC8_START}{OSC8_END}"


def file_uri(path: Path, line: int | None = None) -> str:
    uri = "file://" + quote(str(path.resolve()), safe="/:@")
    if line is not None and line > 0:
        uri += f"#L{line}"
    return uri


def _safe_conv(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", conv_id)[:12] or "session"


def _parse_sources(lines: list[str]) -> tuple[list[str], dict[str, tuple[str, str]]]:
    sources: dict[str, tuple[str, str]] = {}
    body_lines: list[str] = []
    in_sources = False
    for line in lines:
        stripped = line.strip()
        if stripped == "Sources:":
            in_sources = True
            continue
        if in_sources:
            m = SOURCE_RE.match(stripped)
            if m:
                sources[m.group(1)] = (m.group(2), m.group(3))
                continue
        body_lines.append(line)
    return body_lines, sources


def _format_inline(text: str, sources: dict[str, tuple[str, str]]) -> str:
    # Protect inline links before bold/code/citation replacements.
    tokens: list[str] = []

    def _stash(rendered: str) -> str:
        idx = len(tokens)
        tokens.append(rendered)
        return f"\x00TOK{idx}\x00"

    text = MD_LINK_RE.sub(lambda m: _stash(osc8(m.group(2), m.group(1))), text)
    text = CODE_RE.sub(lambda m: _stash(f"{YELLOW}{m.group(1)}{RESET}"), text)

    def _cite(m: re.Match[str]) -> str:
        num = m.group(1)
        if num in sources:
            _, url = sources[num]
            return _stash(osc8(url, f"[{num}]", style=f"{BLUE}{UNDERLINE}"))
        return m.group(0)

    text = CITE_RE.sub(_cite, text)
    text = BOLD_RE.sub(lambda m: f"{BOLD}{m.group(1)}{RESET}", text)

    for idx, rendered in enumerate(tokens):
        text = text.replace(f"\x00TOK{idx}\x00", rendered)
    return text


def _is_compaction_doc(md_path: Path, lines: list[str]) -> bool:
    return "-compaction-" in md_path.name or (
        bool(lines) and lines[0].strip().startswith("# Compaction Summary")
    )


def _render_markdown_lines(
    body_lines: list[str],
    sources: dict[str, tuple[str, str]],
    *,
    is_compaction: bool,
) -> list[str]:
    out: list[str] = []
    for line in body_lines:
        stripped = line.strip()
        if not stripped:
            out.append("")
            continue
        if is_compaction and stripped in {
            "<summary>",
            "</summary>",
            "<CONTEXT_SUMMARY>",
            "</CONTEXT_SUMMARY>",
        }:
            continue
        if stripped.startswith("> "):
            out.append(f"{DIM}│{RESET} {_format_inline(stripped[2:], sources)}")
        elif stripped.startswith("### "):
            out.append(f"{BOLD}{CYAN}{_format_inline(stripped[4:], sources)}{RESET}")
        elif stripped.startswith("## "):
            out.append(f"{BOLD}{CYAN}{_format_inline(stripped[3:], sources)}{RESET}")
        elif stripped.startswith("# "):
            out.append(f"{BOLD}{MAGENTA}{_format_inline(stripped[2:], sources)}{RESET}")
        elif stripped.startswith(("* ", "- ")):
            indent = len(line) - len(line.lstrip(" "))
            out.append(f"{' ' * indent}{CYAN}•{RESET} {_format_inline(stripped[2:], sources)}")
        else:
            out.append(_format_inline(line, sources))
    return out


def _find_cli(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    for prefix in (
        home / ".local/share/mise/shims",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / ".local/bin",
        home / ".cargo/bin",
    ):
        candidate = prefix / name
        if candidate.is_file():
            return str(candidate)
    return None


def _run_formatter(
    cmd: list[str],
    *,
    input_text: str | None = None,
    timeout: float = 2.0,
) -> str | None:
    try:
        proc = subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.rstrip("\n")
    return None


WEZTERM_THEME_FILE = Path("/tmp/wezterm-theme")


def _viewer_theme_is_dark() -> bool:
    env = os.environ.get("AGY_VIEWER_THEME", "").strip().lower()
    if env:
        return env == "dark" or "dark" in env
    with contextlib.suppress(OSError):
        return WEZTERM_THEME_FILE.read_text(encoding="utf-8").strip().lower() == "dark"
    return False


def _bat_theme() -> str:
    raw = os.environ.get("AGY_VIEWER_THEME", "").strip()
    if raw and raw.lower() not in ("light", "dark"):
        return raw
    return "TwoDark" if _viewer_theme_is_dark() else "GitHub"


def _render_edit_with_delta(src_path: Path, body: str) -> str | None:
    delta_bin = _find_cli("delta")
    if not delta_bin or not body.strip():
        return None
    diff_lines = [f"--- a/{src_path.name}", f"+++ b/{src_path.name}", "@@ -1 +1 @@"]
    for bline in body.splitlines():
        if bline.startswith("@@ "):
            diff_lines.append("@@ -1 +1 @@")
        elif bline.startswith(("- ", "+ ")):
            diff_lines.append(bline[0] + bline[2:])
        else:
            diff_lines.append(" " + bline)
    mode_flag = "--dark" if _viewer_theme_is_dark() else "--light"
    return _run_formatter(
        [
            delta_bin,
            "--paging=never",
            mode_flag,
            f"--syntax-theme={_bat_theme()}",
            "--keep-plus-minus-markers",
            "--file-style=omit",
            "--hunk-header-style=omit",
        ],
        input_text="\n".join(diff_lines) + "\n",
    )


MAX_DISK_RENDER_BYTES = 512 * 1024


def _should_render_full_write_from_disk(src_path: Path, rec: dict) -> bool:
    if str(rec.get("kind") or "").lower() != "write":
        return False
    if str(rec.get("summary") or "").upper().startswith("APPEND"):
        return False
    try:
        return src_path.is_file() and 0 < src_path.stat().st_size <= MAX_DISK_RENDER_BYTES
    except OSError:
        return False


def _render_code_with_bat(src_path: Path, rec: dict) -> str | None:
    bat_bin = _find_cli("bat")
    if not bat_bin:
        return None
    start = rec.get("start") if isinstance(rec.get("start"), int) else None
    end = rec.get("end") if isinstance(rec.get("end"), int) else None
    base_cmd = [
        bat_bin,
        "--paging=never",
        "--color=always",
        "--decorations=always",
        "--style=numbers",
        f"--theme={_bat_theme()}",
    ]
    if rec.get("kind") == "read" and src_path.is_file() and start and end and end >= start:
        out = _run_formatter([*base_cmd, "--line-range", f"{start}:{end}", str(src_path)])
        if out is not None:
            return out
    if _should_render_full_write_from_disk(src_path, rec):
        out = _run_formatter([*base_cmd, str(src_path)], timeout=3.0)
        if out is not None:
            return out
    body = str(rec.get("body") or "")
    if not body.strip():
        return None
    code_lines = [
        bline.split(" | ", 1)[1] if " | " in bline and bline.split(" | ", 1)[0].strip().isdigit() else bline
        for bline in body.splitlines()
    ]
    return _run_formatter(
        [*base_cmd, "--file-name", src_path.name],
        input_text="\n".join(code_lines) + "\n",
    )


def _render_cmd_body(body: str) -> list[str]:
    bat_bin = _find_cli("bat")
    lines = body.splitlines()
    cmd_idx = next((i for i, ln in enumerate(lines) if ln.startswith("$ ")), None)
    if cmd_idx is not None and bat_bin:
        cmd_text = lines[cmd_idx][2:]
        rendered = _run_formatter(
            [bat_bin, "--paging=never", "--color=always", "--style=plain", f"--theme={_bat_theme()}", "-l", "bash"],
            input_text=cmd_text + "\n",
        )
        if rendered is not None:
            rendered_cmd = f"{BOLD}{MAGENTA}${RESET} {rendered}"
            out = [f"{DIM}{ln}{RESET}" for ln in lines[:cmd_idx]]
            out.append(rendered_cmd)
            if len(lines) > cmd_idx + 1:
                out.append(f"{DIM}{'─' * 56}{RESET}")
                out.extend(lines[cmd_idx + 1 :])
            return out
    out = []
    for ln in lines:
        if ln.startswith("$ "):
            out.append(f"{BOLD}{MAGENTA}{ln}{RESET}")
        elif ln.startswith("# "):
            out.append(f"{DIM}{ln}{RESET}")
        else:
            out.append(ln)
    return out


def _render_plain_edit_body(body: str) -> list[str]:
    out: list[str] = []
    for bline in body.splitlines():
        if bline.startswith("- "):
            out.append(f"{RED}{bline}{RESET}")
        elif bline.startswith("+ "):
            out.append(f"{GREEN}{bline}{RESET}")
        elif bline.startswith("@@ "):
            out.append(f"{DIM}{bline}{RESET}")
        else:
            out.append(bline)
    return out


def _render_plain_code_body(src_path: Path, rec: dict, body: str) -> list[str]:
    if _should_render_full_write_from_disk(src_path, rec):
        with contextlib.suppress(OSError):
            disk_lines = src_path.read_text(encoding="utf-8", errors="replace").splitlines()
            return [f"{DIM}{i:>4}│{RESET} {code}" for i, code in enumerate(disk_lines, 1)]
    out: list[str] = []
    for bline in body.splitlines():
        if " | " in bline and bline.split(" | ", 1)[0].strip().isdigit():
            num, code = bline.split(" | ", 1)
            out.append(f"{DIM}{num}│{RESET} {code}")
        else:
            out.append(bline)
    return out


def _render_io_record_body(kind: str, src_path: Path, rec: dict) -> list[str]:
    body = str(rec.get("body") or "")
    if kind == "edit":
        rendered = _render_edit_with_delta(src_path, body)
        return rendered.splitlines() if rendered is not None else _render_plain_edit_body(body)
    if kind == "cmd":
        return _render_cmd_body(body)
    if kind in ("read", "write"):
        rendered = _render_code_with_bat(src_path, rec)
        return rendered.splitlines() if rendered is not None else _render_plain_code_body(src_path, rec, body)
    return body.splitlines()


_IO_KIND_STYLE = {"read": CYAN, "edit": YELLOW, "write": GREEN, "cmd": MAGENTA}


def _format_io_header(
    data: dict,
    io_path: Path,
    src_path: Path,
    src_str: str,
    line_num: int | None,
    records: list,
    index: int,
) -> list[str]:
    ts = time.strftime("%H:%M:%S")
    has_src_file = bool(src_str)
    open_label = "Open in VS Code" if has_src_file else "Open raw JSON"
    open_link = osc8(file_uri(src_path, line_num), open_label, style=f"{GREEN}{UNDERLINE}")
    short_path = src_str.replace(str(Path.home()), "~", 1) if src_str else io_path.name
    compact_name = src_path.name if has_src_file else str(data.get("title") or io_path.name)
    if has_src_file and len(records) == 1 and records[0].get("summary"):
        compact_title = f"{compact_name} ({records[0]['summary']})"
    else:
        compact_title = compact_name
    header_line = (
        osc8(file_uri(src_path, line_num), compact_title, style=f"{BOLD}{CYAN}{UNDERLINE}")
        if has_src_file
        else f"{BOLD}{CYAN}{compact_title}{RESET}"
    )
    path_link = (
        f"  {osc8(file_uri(src_path, line_num), short_path, style=f'{DIM}{UNDERLINE}')}"
        if has_src_file
        else ""
    )
    return [
        f"{DIM}━━━{RESET} {BOLD}{CYAN}IO Preview #{index}{RESET} {header_line} {DIM}({ts}){RESET}",
        f"{open_link}{path_link}  {DIM}Space/^ files · Alt+u list · / find · w wrap · q close{RESET}",
    ]


def _render_io_record_entry(
    rec: dict,
    src_path: Path,
    has_src_file: bool,
    line_num: int | None,
) -> list[str]:
    kind = str(rec.get("kind") or "tool").lower()
    tool_name = str(rec.get("tool") or kind)
    color = _IO_KIND_STYLE.get(kind, BLUE)
    summary = str(rec.get("summary") or "")
    rec_ts = str(rec.get("ts") or "")
    rec_time = rec_ts[11:19] if len(rec_ts) >= 19 else rec_ts
    rec_start = rec.get("start") if isinstance(rec.get("start"), int) else None
    badge_text = f"[{kind.upper()}]" if kind in ("read", "edit", "write", "cmd") else f"[{tool_name}]"
    badge = (
        osc8(file_uri(src_path, rec_start or line_num), badge_text, style=f"{BOLD}{color}")
        if has_src_file
        else f"{BOLD}{color}{badge_text}{RESET}"
    )
    return [
        f"{DIM}{rec_time}{RESET} {badge} {DIM}({summary}){RESET}",
        *_render_io_record_body(kind, src_path, rec),
    ]


def _render_io_payload(io_path: Path, index: int = 1) -> str:
    try:
        data = json.loads(io_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"{YELLOW}[IO Preview #{index}] Could not read {io_path}: {exc}{RESET}\n"

    src_str = str(data.get("path") or "")
    src_path = Path(src_str) if src_str else io_path
    line_num = data.get("line") if isinstance(data.get("line"), int) else None
    records = data.get("records") or []
    out = _format_io_header(data, io_path, src_path, src_str, line_num, records, index)
    for rec in records:
        out.extend(_render_io_record_entry(rec, src_path, bool(src_str), line_num))
    out.append("")
    return "\n".join(out) + "\n"


def _parse_search_doc(
    md_path: Path,
    lines: list[str],
    *,
    resolve_redirects: bool,
) -> tuple[bool, str, list[str], dict[str, tuple[str, str]]]:
    is_compaction = _is_compaction_doc(md_path, lines)
    query = ""
    if is_compaction:
        if lines and lines[0].strip().startswith("# "):
            heading = lines[0].strip()[2:].strip()
            if heading.lower() != "compaction summary":
                query = heading
            lines = lines[1:]
        return True, query, lines, {}
    if lines:
        qm = QUERY_RE.match(lines[0].strip())
        if qm:
            query = qm.group(1)
            lines = lines[1:]
    body_lines, raw_sources = _parse_sources(lines)
    sources = resolve_sources(raw_sources, resolve_redirects=resolve_redirects)
    return False, query, body_lines, sources


def render_search_markdown(
    md_path: Path,
    index: int = 1,
    *,
    resolve_redirects: bool = True,
) -> str:
    if md_path.name.endswith(".io.json"):
        return _render_io_payload(md_path, index=index)
    try:
        raw = md_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"{YELLOW}[WebSearch #{index}] Could not read {md_path}: {exc}{RESET}\n"

    is_compaction, query, body_lines, sources = _parse_search_doc(
        md_path, raw.splitlines(), resolve_redirects=resolve_redirects
    )
    ts = time.strftime("%H:%M:%S")
    open_link = osc8(file_uri(md_path), "Open .md", style=f"{GREEN}{UNDERLINE}")
    badge = (
        f"{BOLD}{CYAN}Compaction #{index}{RESET}"
        if is_compaction
        else f"{BOLD}{MAGENTA}WebSearch #{index}{RESET}"
    )

    title_tail = f" {BOLD}{query[:40]}{RESET}" if query else ""
    out: list[str] = [
        f"{DIM}━━━{RESET} {badge}{title_tail} {DIM}({ts}){RESET}",
        f"{open_link}  {DIM}Space/^ files · Alt+u list · / find · w wrap · q close{RESET}",
    ]
    if query:
        out.append(f"{BOLD}{query}{RESET}")
    out.append("")
    out.extend(_render_markdown_lines(body_lines, sources, is_compaction=is_compaction))

    if sources:
        out.append(f"\n{BOLD}Sources{RESET} {DIM}(Cmd+Click any link or [N] above){RESET}")
        for num in sorted(sources, key=lambda n: int(n)):
            label, url = sources[num]
            out.append(f"  {DIM}[{num}]{RESET} {osc8(url, label)}")

    out.append("")
    return "\n".join(out) + "\n"


def _wezterm_bin() -> str | None:
    found = shutil.which("wezterm")
    if found:
        return found
    mac_bin = Path("/Applications/WezTerm.app/Contents/MacOS/wezterm")
    return str(mac_bin) if mac_bin.is_file() else None


def _wezterm_list(wez_bin: str) -> list[dict] | None:
    try:
        proc = subprocess.run(
            [wez_bin, "cli", "list", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else None
    except Exception:
        return None


DEFAULT_VIEWER_TARGET = "window"
VALID_VIEWER_TARGETS = {"window", "tab", "pane", "auto"}
DEFAULT_VIEWER_SIDE = "right"
VALID_VIEWER_SIDES = {"left", "right"}


def _display_count() -> int | None:
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        count = ctypes.c_uint32(0)
        if cg.CGGetActiveDisplayList(0, None, ctypes.byref(count)) == 0 and count.value > 0:
            return int(count.value)
    except Exception:
        pass
    return None


def _viewer_config() -> dict[str, Any]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            viewer_cfg = raw.get("viewer")
            if isinstance(viewer_cfg, dict):
                return viewer_cfg
    except Exception:
        pass
    return {}


def _resolve_viewer_target(target: str | None = None) -> str:
    raw = (
        target.strip().lower()
        if isinstance(target, str) and target.strip().lower() in VALID_VIEWER_TARGETS
        else _viewer_target()
    )
    if raw == "auto":
        displays = _display_count()
        return "window" if displays is not None and displays >= 2 else "pane"
    return raw


def _viewer_target() -> str:
    env_val = (os.environ.get("AGY_VIEWER_TARGET") or "").strip().lower()
    if env_val in VALID_VIEWER_TARGETS:
        return env_val
    val = str(_viewer_config().get("target", "")).strip().lower()
    return val if val in VALID_VIEWER_TARGETS else DEFAULT_VIEWER_TARGET


def _viewer_side() -> str:
    env_val = (os.environ.get("AGY_VIEWER_SIDE") or "").strip().lower()
    if env_val in VALID_VIEWER_SIDES:
        return env_val
    val = str(_viewer_config().get("side", "")).strip().lower()
    return val if val in VALID_VIEWER_SIDES else DEFAULT_VIEWER_SIDE


def choose_split_args(cols: int | None, side: str = DEFAULT_VIEWER_SIDE) -> list[str]:
    side_flag = "--left" if side == "left" else "--right"
    if cols is not None and cols >= WIDE_COLS_THRESHOLD:
        return [side_flag, "--percent", "42"]
    if cols is not None and cols >= 100:
        return [side_flag, "--percent", "48"]
    return ["--bottom", "--percent", "40"]


def _build_viewer_cmd(
    wez_bin: str,
    origin_id: int,
    origin_cols: int | None,
    script_path: str,
    list_path: Path,
    target: str,
    side: str | None = None,
) -> list[str]:
    viewer_argv = [
        sys.executable or "python3",
        script_path,
        "--watch",
        str(list_path),
        "--origin-pane",
        str(origin_id),
    ]
    if target == "pane":
        return [
            wez_bin,
            "cli",
            "split-pane",
            "--pane-id",
            str(origin_id),
            *choose_split_args(origin_cols, side or _viewer_side()),
            "--",
            *viewer_argv,
        ]
    if target == "tab":
        return [
            wez_bin,
            "cli",
            "spawn",
            "--pane-id",
            str(origin_id),
            "--",
            *viewer_argv,
        ]
    return [
        wez_bin,
        "cli",
        "spawn",
        "--new-window",
        "--",
        *viewer_argv,
    ]


def _read_live_pane_id(state_path: Path, live_ids: set[int]) -> int | None:
    if not state_path.exists():
        return None
    try:
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        pane_id = int(saved.get("pane_id", -1))
        return pane_id if pane_id in live_ids else None
    except Exception:
        return None


def _origin_pane_cols(panes: list[dict], origin_id: int) -> int | None:
    for p in panes:
        if p.get("pane_id") == origin_id:
            size = p.get("size") or {}
            if isinstance(size.get("cols"), int):
                return size["cols"]
            break
    return None


def _close_stale_origin_viewer(wez_bin: str, origin_viewer_path: Path, live_ids: set[int], origin_id: int) -> None:
    old_id = _read_live_pane_id(origin_viewer_path, live_ids)
    if old_id is None or old_id == origin_id:
        return
    with contextlib.suppress(Exception):
        subprocess.run(
            [wez_bin, "cli", "kill-pane", "--pane-id", str(old_id)],
            capture_output=True,
            timeout=1.5,
            check=False,
        )


def _resolve_origin_pane(origin_pane: str | None) -> int | None:
    if os.environ.get("AGY_NO_WEZTERM_POPUP"):
        return None
    pane_str = origin_pane if origin_pane is not None else os.environ.get("WEZTERM_PANE")
    if not pane_str:
        return None
    try:
        return int(pane_str)
    except ValueError:
        return None


def _ensure_viewer_pane(
    wez_bin: str,
    origin_id: int,
    key: str,
    state_dir: Path,
    target: str | None,
) -> int | None:
    panes = _wezterm_list(wez_bin)
    if panes is None:
        return None

    live_ids = {int(p["pane_id"]) for p in panes if "pane_id" in p}
    if origin_id not in live_ids:
        return None

    pane_state_path = state_dir / f"{key}.pane"
    existing_id = _read_live_pane_id(pane_state_path, live_ids)
    if existing_id is not None:
        return existing_id

    resolved_target = _resolve_viewer_target(target)
    origin_viewer_path = state_dir / f"origin-{origin_id}.pane"
    if resolved_target == "pane":
        _close_stale_origin_viewer(wez_bin, origin_viewer_path, live_ids, origin_id)
    cmd = _build_viewer_cmd(
        wez_bin=wez_bin,
        origin_id=origin_id,
        origin_cols=_origin_pane_cols(panes, origin_id),
        script_path=str(Path(__file__).resolve()),
        list_path=state_dir / f"{key}.list",
        target=resolved_target,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0, check=False)
    if proc.returncode != 0:
        return None
    try:
        new_pane_id = int(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None

    pane_state_path.write_text(
        json.dumps({"pane_id": new_pane_id, "origin_pane_id": origin_id}),
        encoding="utf-8",
    )
    if resolved_target == "pane":
        origin_viewer_path.write_text(
            json.dumps({"pane_id": new_pane_id, "conv_key": key}),
            encoding="utf-8",
        )
    # Keep keyboard focus in the originating agy pane.
    subprocess.run(
        [wez_bin, "cli", "activate-pane", "--pane-id", str(origin_id)],
        capture_output=True,
        timeout=1.5,
        check=False,
    )
    return new_pane_id


def _resolve_reopen_key(
    origin_id: int,
    state_dir: Path,
    io_dir: Path = Path("/tmp/agy-io"),
) -> str | None:
    origin_file = state_dir / f"origin-{origin_id}.pane"
    with contextlib.suppress(Exception):
        data = json.loads(origin_file.read_text(encoding="utf-8"))
        ck = str(data.get("conv_key") or "").strip()
        if ck and (state_dir / f"{ck}.list").exists():
            return ck
    conv_ptr = io_dir / f"pane-{origin_id}.conv"
    with contextlib.suppress(Exception):
        raw = conv_ptr.read_text(encoding="utf-8").strip()
        ck = _safe_conv(raw) if raw else ""
        if ck and (state_dir / f"{ck}.list").exists():
            return ck
    lists = [p for p in state_dir.glob("*.list") if p.is_file() and p.stat().st_size > 0]
    if not lists:
        return None
    return max(lists, key=lambda p: p.stat().st_mtime).stem


def reopen_viewer(
    origin_pane: str | None = None,
    *,
    state_dir: Path = STATE_DIR,
    target: str | None = None,
    io_dir: Path = Path("/tmp/agy-io"),
) -> int | None:
    origin_id = _resolve_origin_pane(origin_pane)
    if origin_id is None:
        return None
    wez_bin = _wezterm_bin()
    if not wez_bin:
        return None
    key = _resolve_reopen_key(origin_id, state_dir, io_dir)
    if not key:
        return None
    lock_path = state_dir / f"{key}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            return _ensure_viewer_pane(wez_bin, origin_id, key, state_dir, target)
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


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
    lock_path = state_dir / f"{key}.lock"
    list_path = state_dir / f"{key}.list"

    with lock_path.open("a+", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            with list_path.open("a", encoding="utf-8") as lf:
                lf.write(str(md_path) + "\n")
            return _ensure_viewer_pane(wez_bin, origin_id, key, state_dir, target)
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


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
    short_name = (
        rec_path.replace(str(Path.home()), "~", 1)
        if rec_path
        else str(rec.get("target") or "IO")
    )
    title = f"{short_name} ({summary})" if summary else short_name
    payload: dict[str, object] = {
        "path": rec_path,
        "line": open_line,
        "title": title,
        "records": [rec],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    kind = str(rec.get("kind") or "io").lower()
    out_path = out_dir / f"{_safe_conv(conv_id)[:8]}-{kind}-{int(time.time() * 1000)}.io.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return notify_search_result(
        out_path, conv_id, origin_pane=str(origin_id), state_dir=state_dir, target=target
    )


def _open_in_editor(md_path: Path) -> None:
    target = str(md_path)
    line_num: int | None = None
    if md_path.name.endswith(".io.json"):
        with contextlib.suppress(Exception):
            data = json.loads(md_path.read_text(encoding="utf-8", errors="replace"))
            if data.get("path"):
                target = str(data["path"])
            if isinstance(data.get("line"), int) and data["line"] > 0:
                line_num = data["line"]
    code_bin = shutil.which("code") or "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
    if Path(code_bin).is_file():
        cmd = [code_bin, "-g", f"{target}:{line_num}"] if line_num else [code_bin, target]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif shutil.which("open"):
        subprocess.Popen(["open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _toggle_zoom(wez_bin: str | None) -> None:
    pane_id = os.environ.get("WEZTERM_PANE", "").strip()
    if not wez_bin or not pane_id:
        return
    with contextlib.suppress(Exception):
        subprocess.run(
            [wez_bin, "cli", "zoom-pane", "--pane-id", pane_id, "--toggle"],
            capture_output=True,
            timeout=1.5,
            check=False,
        )


def _record_realpath(rec: dict) -> str:
    raw = str(rec.get("path") or rec.get("target") or "").strip()
    if not raw or raw.startswith("$ "):
        return ""
    return os.path.realpath(os.path.expanduser(raw))


def _match_io_records(records: list[dict], target_path: str, line: int | None) -> list[dict]:
    target_real = os.path.realpath(os.path.expanduser(target_path))
    target_name = os.path.basename(target_real)
    io_recs = [r for r in records if r.get("kind") in ("read", "edit", "write")]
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
    ptr = io_dir / f"pane-{_safe_conv(pane_id)}.conv"
    if not ptr.is_file():
        return 2
    conv_id = ptr.read_text(encoding="utf-8", errors="replace").strip()
    if not conv_id:
        return 2
    jsonl_path = io_dir / f"{_safe_conv(conv_id)[:8]}.jsonl"
    if not jsonl_path.is_file():
        return 2

    records: list[dict] = []
    for raw_line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        with contextlib.suppress(json.JSONDecodeError):
            records.append(json.loads(raw_line))

    matched = _match_io_records(records, path, line)
    if not matched:
        return 2

    resolved_src = _record_realpath(matched[-1]) or os.path.realpath(os.path.expanduser(path))
    open_line = line
    if open_line is None:
        last_start = matched[-1].get("start")
        if isinstance(last_start, int) and last_start > 0:
            open_line = last_start

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{_safe_conv(conv_id)[:8]}-io-{int(time.time() * 1000)}.io.json"
    out_path.write_text(
        json.dumps({"path": resolved_src, "line": open_line, "records": matched}, ensure_ascii=False),
        encoding="utf-8",
    )
    pane = notify_search_result(out_path, conv_id, origin_pane=pane_id, state_dir=state_dir)
    return 0 if pane is not None else 2


_TOOL_ALIASES: dict[str, tuple[str, ...]] = {
    "bash": ("run_command",),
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
    low_needle = needle.lower()

    if hay_path and os.path.realpath(os.path.expanduser(needle)) == os.path.realpath(os.path.expanduser(hay_path)):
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

    # For search_web, prefer the spilled Markdown doc so clickable OSC-8 sources render in full.
    if str(best_rec.get("tool") or "").lower() == "search_web":
        spill_path: Path | None = None
        step = best_rec.get("step")
        if isinstance(step, int) and step > 0:
            matches = sorted(out_dir.glob(f"{_safe_conv(conv_id)[:8]}-s{step}-search_web-*.md"))
            if matches:
                spill_path = matches[-1]
        if spill_path is None:
            compact_body = re.sub(r"\s+", " ", str(best_rec.get("body") or ""))
            m = _SPILL_PATH_RE.search(compact_body)
            if m and Path(m.group(1)).is_file():
                spill_path = Path(m.group(1))
        if spill_path is not None:
            pane = notify_search_result(spill_path, conv_id, origin_pane=pane_id, state_dir=state_dir)
            return 0 if pane is not None else 2

    rec_path = _record_realpath(best_rec) if best_rec.get("kind") in ("read", "edit", "write") else ""
    open_line = best_rec.get("start") if isinstance(best_rec.get("start"), int) and best_rec["start"] > 0 else None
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


OV_SECTION_DELIMITER = "^━━━"


def _build_ov_cmd(ov_bin: str) -> list[str]:
    return [
        ov_bin,
        "--follow-section",
        "--section-delimiter",
        OV_SECTION_DELIMITER,
        "--section-header",
        "--wrap=char",
    ]


def _render_cache_path(md_path: Path, index: int, cache_dir: Path) -> Path | None:
    try:
        st = md_path.stat()
    except OSError:
        return None
    sig = f"{md_path}|{st.st_mtime_ns}|{st.st_size}|{index}|{_bat_theme()}"
    digest = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:20]
    return cache_dir / f"{digest}.ansi"


def _render_playlist_entry(
    md_path: Path,
    index: int,
    cache_dir: Path = RENDER_CACHE_DIR,
) -> str:
    cpath = _render_cache_path(md_path, index, cache_dir)
    if cpath is not None:
        with contextlib.suppress(OSError):
            if cpath.is_file():
                return cpath.read_text(encoding="utf-8", errors="replace")
    rendered = render_search_markdown(md_path, index=index)
    if cpath is not None:
        with contextlib.suppress(OSError):
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cpath.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(rendered, encoding="utf-8")
            os.replace(tmp, cpath)
    return rendered


def _drain_playlist_to_writer(
    list_path: Path,
    writer: Any,
    seen: int,
    *,
    cache_dir: Path = RENDER_CACHE_DIR,
) -> int:
    if not list_path.exists():
        return seen
    entries = [
        line.strip()
        for line in list_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if seen >= len(entries):
        return seen
    batch = [(Path(entries[i]), i + 1) for i in range(seen, len(entries))]
    if len(batch) == 1:
        chunks = [_render_playlist_entry(batch[0][0], batch[0][1], cache_dir)]
    else:
        workers = min(8, len(batch))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            chunks = list(
                pool.map(lambda item: _render_playlist_entry(item[0], item[1], cache_dir), batch)
            )
    writer.write("".join(chunks))
    writer.flush()
    return len(entries)


def _origin_pane_alive(wez_bin: str | None, origin_pane: int | None) -> bool:
    if origin_pane is None or not wez_bin:
        return True
    panes = _wezterm_list(wez_bin)
    if panes is None:
        return True
    live_ids = {int(p["pane_id"]) for p in panes if "pane_id" in p}
    return origin_pane in live_ids


def _feed_ov_loop(
    proc: subprocess.Popen[str],
    list_path: Path,
    origin_pane: int | None,
    wez_bin: str | None,
    stop_event: threading.Event,
    seen: int,
) -> None:
    assert proc.stdin is not None
    ticks = 0
    while not stop_event.is_set() and proc.poll() is None:
        try:
            seen = _drain_playlist_to_writer(list_path, proc.stdin, seen)
        except BrokenPipeError:
            return
        except Exception:
            pass
        ticks += 1
        if ticks % 20 == 0 and not _origin_pane_alive(wez_bin, origin_pane):
            with contextlib.suppress(OSError):
                proc.terminate()
            return
        stop_event.wait(0.15)


def _watch_playlist_with_ov(ov_bin: str, list_path: Path, origin_pane: int | None) -> int:
    wez_bin = _wezterm_bin()
    stop_event = threading.Event()
    proc = subprocess.Popen(
        _build_ov_cmd(ov_bin),
        stdin=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.stdin is not None
    seen = _drain_playlist_to_writer(list_path, proc.stdin, 0)
    feeder = threading.Thread(
        target=_feed_ov_loop,
        args=(proc, list_path, origin_pane, wez_bin, stop_event, seen),
        daemon=True,
    )
    feeder.start()
    try:
        return proc.wait()
    except KeyboardInterrupt:
        with contextlib.suppress(OSError):
            proc.terminate()
        return 0
    finally:
        stop_event.set()
        with contextlib.suppress(OSError):
            proc.stdin.close()
        feeder.join(timeout=1.0)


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


def _watch_playlist_fallback(list_path: Path, origin_pane: int | None) -> int:
    wez_bin = _wezterm_bin()
    seen = 0
    latest_md: Path | None = None
    ticks = 0
    stdin_fd = sys.stdin.fileno() if sys.stdin.isatty() else None
    old_tty = termios.tcgetattr(stdin_fd) if stdin_fd is not None else None
    try:
        if stdin_fd is not None:
            tty.setcbreak(stdin_fd)
        while True:
            seen, latest_md = _drain_playlist_fallback(list_path, seen, latest_md)
            if stdin_fd is not None:
                ready, _, _ = select.select([stdin_fd], [], [], 0.2)
                if ready and _handle_playlist_key(os.read(stdin_fd, 8), latest_md, wez_bin):
                    return 0
            else:
                time.sleep(0.2)
            ticks += 1
            if ticks % 15 == 0 and not _origin_pane_alive(wez_bin, origin_pane):
                return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if stdin_fd is not None and old_tty is not None:
            with contextlib.suppress(Exception):
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_tty)


def watch_playlist(list_path: Path, origin_pane: int | None) -> int:
    # Set WezTerm pane title.
    sys.stdout.write("\033]2;agy viewer\007")
    sys.stdout.flush()

    ov_bin = _find_cli("ov") if sys.stdin.isatty() and not os.environ.get("AGY_VIEWER_NO_OV") else None
    if ov_bin:
        return _watch_playlist_with_ov(ov_bin, list_path, origin_pane)
    return _watch_playlist_fallback(list_path, origin_pane)


def main() -> int:
    parser = argparse.ArgumentParser(description="WezTerm split-pane viewer for agy WebSearch, Compaction, IO, and tool calls.")
    parser.add_argument("--watch", type=Path, help="Playlist file of spilled .md/.io.json paths to watch.")
    parser.add_argument("--origin-pane", type=int, default=None, help="Originating WezTerm pane ID.")
    parser.add_argument("--reopen", action="store_true", help="Reopen the saved live viewer split for --origin-pane.")
    parser.add_argument("--notify", type=Path, help="Append a spilled .md file and open/reuse the viewer pane.")
    parser.add_argument("--conv", default="session", help="Conversation ID for --notify.")
    parser.add_argument("--render", type=Path, help="Render a single spilled .md/.io.json file to stdout and exit.")
    parser.add_argument("--show-io", action="store_true", help="Show recorded read/edit/write ops for a file in the WezTerm split.")
    parser.add_argument("--show-tool", action="store_true", help="Show a clicked agy tool call (Bash, Edit, WebSearch, etc.) in the WezTerm split.")
    parser.add_argument("--pane", default="", help="Originating WezTerm pane ID for --show-io/--show-tool.")
    parser.add_argument("--path", default="", help="Clicked file path for --show-io.")
    parser.add_argument("--tool", default="", help="Clicked tool label for --show-tool (e.g. Bash, Edit, WebSearch).")
    parser.add_argument("--query", default="", help="Argument snippet captured next to the clicked tool label.")
    parser.add_argument("--line", type=int, default=None, help="Optional line number for --show-io.")
    args = parser.parse_args()

    if args.show_io:
        if not args.pane or not args.path:
            return 2
        return show_io_for_path(args.pane, args.path, args.line)
    if args.show_tool:
        if not args.pane or not args.tool:
            return 2
        return show_tool_for_query(args.pane, args.tool, args.query)
    if args.render is not None:
        sys.stdout.write(render_search_markdown(args.render, index=1))
        return 0
    if args.reopen:
        origin_arg = str(args.origin_pane) if args.origin_pane is not None else None
        return 0 if reopen_viewer(origin_arg) is not None else 1
    if args.notify is not None:
        notify_search_result(args.notify, args.conv)
        return 0
    if args.watch is not None:
        return watch_playlist(args.watch, args.origin_pane)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
