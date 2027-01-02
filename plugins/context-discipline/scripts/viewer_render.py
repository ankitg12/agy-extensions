#!/usr/bin/env python3
"""ANSI rendering, syntax highlighting, and append-only `.stream.ansi` log for agy_viewer."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

STATE_DIR = Path("/tmp/agy-viewer")
IO_DIR = Path("/tmp/agy-io")
TOOL_OUTPUT_DIR = Path("/tmp/agy-tool-outputs")
THEME_MODE_FILE = Path.home() / ".config/theme/mode"
WEZTERM_THEME_FILE = Path("/tmp/wezterm-theme")
OMP_THEME_FILE = Path.home() / ".omp/agent/current-theme"
OV_SECTION_DELIMITER = "^━━━"
MAX_DISK_RENDER_BYTES = 512 * 1024
MAX_IMAGE_PREVIEW_BYTES = 25 * 1024 * 1024
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    ".tif", ".tiff", ".heic", ".heif", ".svg", ".ico", ".avif",
}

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
_IO_KIND_STYLE = {
    "read": CYAN,
    "edit": YELLOW,
    "write": GREEN,
    "cmd": MAGENTA,
    "image": MAGENTA,
    "user": BLUE,
    "input": BLUE,
    "skill": GREEN,
    "rule": YELLOW,
    "inject": MAGENTA,
}
_INPUT_KINDS = {"user", "input", "skill", "rule", "inject"}
_ABS_IMAGE_PATH_RE = re.compile(
    r"(?:~|/[A-Za-z0-9._/@+-]+)\.(?:png|jpe?g|gif|webp|bmp|tiff?|heic|heif|svg|ico|avif)\b",
    re.I,
)


def _hook(name: str, default: Any) -> Any:
    """Resolve an attribute via `agy_viewer` when loaded so test monkeypatches apply cleanly."""
    facade = sys.modules.get("agy_viewer")
    return getattr(facade, name, default) if facade is not None else default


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
    resolver = _hook("_resolve_single_redirect", _resolve_single_redirect)
    resolved_urls: dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(sources))) as pool:
        futs = {
            pool.submit(resolver, url, timeout): num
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


def _viewer_theme_is_dark() -> bool:
    env = os.environ.get("AGY_VIEWER_THEME", "").strip().lower()
    if env:
        return env == "dark" or "dark" in env
    mode_file: Path = _hook("THEME_MODE_FILE", THEME_MODE_FILE)
    with contextlib.suppress(OSError):
        mode = mode_file.read_text(encoding="utf-8").strip().lower()
        if mode in ("dark", "light"):
            return mode == "dark"
    theme_file: Path = _hook("WEZTERM_THEME_FILE", WEZTERM_THEME_FILE)
    with contextlib.suppress(OSError):
        return theme_file.read_text(encoding="utf-8").strip().lower() == "dark"
    omp_theme_file: Path = _hook("OMP_THEME_FILE", OMP_THEME_FILE)
    with contextlib.suppress(OSError):
        return omp_theme_file.read_text(encoding="utf-8").strip().lower().startswith("dark")
    return False


def _bat_theme() -> str:
    raw = os.environ.get("AGY_VIEWER_THEME", "").strip()
    if raw and raw.lower() not in ("light", "dark"):
        return raw
    return "TwoDark" if _viewer_theme_is_dark() else "GitHub"


def _theme_slug() -> str:
    return re.sub(r"[^a-z0-9_-]", "", _bat_theme().lower()) or "default"


def _render_edit_with_delta(src_path: Path, body: str) -> str | None:
    delta_bin = _hook("_find_cli", _find_cli)("delta")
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
    bat_bin = _hook("_find_cli", _find_cli)("bat")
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
    bat_bin = _hook("_find_cli", _find_cli)("bat")
    lines = body.splitlines()
    cmd_idx = next((i for i, ln in enumerate(lines) if ln.startswith("$ ")), None)
    if cmd_idx is not None and bat_bin:
        cmd_text = lines[cmd_idx][2:]
        rendered = _run_formatter(
            [bat_bin, "--paging=never", "--color=always", "--style=plain", f"--theme={_bat_theme()}", "-l", "bash"],
            input_text=cmd_text + "\n",
        )
        if rendered is not None:
            out = [f"{DIM}{ln}{RESET}" for ln in lines[:cmd_idx]]
            out.append(f"{BOLD}{MAGENTA}${RESET} {rendered}")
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


def _render_image_placeholder(src_path: Path) -> list[str]:
    size_part = ""
    with contextlib.suppress(OSError):
        if src_path.is_file():
            size_part = f" ({max(1, round(src_path.stat().st_size / 1024))} KB)"
    return [
        f"{DIM}Native WezTerm image preview opened below for {src_path.name}{size_part}.{RESET}",
        f"{DIM}Press o in the image pane (or Cmd+Click \"Open image\" above) to open full-res in Preview.{RESET}",
    ]


def _render_markdown_with_bat(body: str) -> list[str]:
    bat_bin = _find_cli("bat")
    if bat_bin and body:
        rendered = _run_formatter(
            [bat_bin, "--paging=never", "--color=always", "--style=plain", f"--theme={_bat_theme()}", "-l", "md"],
            input_text=body + "\n",
        )
        if rendered is not None:
            return rendered.splitlines()
    return body.splitlines()


def _render_io_record_body(kind: str, src_path: Path, rec: dict) -> list[str]:
    body = str(rec.get("body") or "")
    if kind == "image" or (kind in ("read", "write") and src_path.suffix.lower() in IMAGE_EXTS):
        return _render_image_placeholder(src_path)
    if kind in _INPUT_KINDS:
        return _render_markdown_with_bat(body)
    if kind == "edit":
        rendered = _render_edit_with_delta(src_path, body)
        return rendered.splitlines() if rendered is not None else _render_plain_edit_body(body)
    if kind == "cmd":
        return _render_cmd_body(body)
    if kind in ("read", "write"):
        rendered = _render_code_with_bat(src_path, rec)
        return rendered.splitlines() if rendered is not None else _render_plain_code_body(src_path, rec, body)
    return body.splitlines()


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
    is_image = has_src_file and src_path.suffix.lower() in IMAGE_EXTS
    first_kind = str(records[0].get("kind") or "").lower() if records and isinstance(records[0], dict) else ""
    open_label = "Open image" if is_image else ("Open in VS Code" if has_src_file else "Open raw JSON")
    open_link = osc8(file_uri(src_path, line_num), open_label, style=f"{GREEN}{UNDERLINE}")
    short_path = src_str.replace(str(Path.home()), "~", 1) if src_str else io_path.name
    if first_kind in _INPUT_KINDS and data.get("title"):
        compact_title = str(data["title"])
    else:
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
    badge_text = f"[{kind.upper()}]" if kind in ("read", "edit", "write", "cmd", "image") else f"[{tool_name}]"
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


def _build_ov_cmd(ov_bin: str, stream_path: Path | None = None) -> list[str]:
    cmd = [
        ov_bin,
        "--follow-section",
        "--section-delimiter",
        OV_SECTION_DELIMITER,
        "--section-header",
        "--wrap=char",
        "--caption",
        "agy viewer",
    ]
    if stream_path is not None:
        cmd.extend(["--follow-name", str(stream_path)])
    return cmd


def stream_paths_for_list(list_path: Path, theme_slug: str | None = None) -> tuple[Path, Path]:
    slug = theme_slug or _theme_slug()
    stem = list_path.stem
    return (
        list_path.with_name(f"{stem}.{slug}.stream.ansi"),
        list_path.with_name(f"{stem}.{slug}.stream.idx"),
    )


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically replace *path* so `ov --follow-name` picks up theme re-renders without flicker."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def extract_image_path(text: str) -> Path | None:
    """Return the first existing local image path mentioned in *text*, or None."""
    if not text:
        return None
    direct = text.strip()
    if direct and "\n" not in direct and Path(direct).suffix.lower() in IMAGE_EXTS:
        cand = Path(os.path.expanduser(direct))
        if cand.is_file():
            return cand
    for match in _ABS_IMAGE_PATH_RE.finditer(text):
        cand = Path(os.path.expanduser(match.group(0)))
        if cand.is_file():
            return cand
    return None


def active_stream_path_for_list(list_path: Path) -> Path:
    """Theme-agnostic active stream tailed by `ov --follow-name` so theme flips swap in place."""
    return list_path.with_name(f"{list_path.stem}.active.stream.ansi")


def _mirror_active_stream(list_path: Path, stream_path: Path, slug: str, delta: str) -> Path:
    active_path = active_stream_path_for_list(list_path)
    theme_marker = list_path.with_name(f"{list_path.stem}.active.theme")
    current_slug = ""
    with contextlib.suppress(OSError):
        current_slug = theme_marker.read_text(encoding="utf-8").strip()
    if active_path.is_file() and current_slug == slug:
        if delta:
            with active_path.open("a", encoding="utf-8") as af:
                af.write(delta)
                af.flush()
        return active_path
    active_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_active = active_path.with_suffix(f".{os.getpid()}.tmp")
    raw = stream_path.read_bytes() if stream_path.is_file() else b""
    tmp_active.write_bytes(raw)
    os.replace(tmp_active, active_path)
    with contextlib.suppress(OSError):
        theme_marker.write_text(f"{slug}\n", encoding="utf-8")
    return active_path


def _extract_section_meta(entry_path: Path, index: int, line_num: int) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "index": index,
        "line": line_num,
        "kind": "doc",
        "tool": "",
        "path": str(entry_path),
        "target": entry_path.name,
        "start": None,
        "end": None,
    }
    if not entry_path.name.endswith(".io.json"):
        return meta
    with contextlib.suppress(OSError, json.JSONDecodeError):
        data = json.loads(entry_path.read_text(encoding="utf-8", errors="replace"))
        src = str(data.get("path") or "")
        records = data.get("records") or []
        first = records[0] if records and isinstance(records[0], dict) else {}
        meta["kind"] = str(first.get("kind") or "io").lower()
        meta["tool"] = str(first.get("tool") or "")
        meta["path"] = os.path.realpath(os.path.expanduser(src)) if src else ""
        meta["target"] = str(first.get("target") or data.get("title") or entry_path.name)
        meta["start"] = first.get("start") if isinstance(first.get("start"), int) else data.get("line")
        meta["end"] = first.get("end") if isinstance(first.get("end"), int) else None
    return meta


def _load_stream_index(
    stream_path: Path,
    idx_path: Path,
    total_entries: int,
) -> tuple[int, int, list[dict[str, Any]]]:
    if stream_path.is_file() and idx_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError, ValueError, TypeError):
            raw = json.loads(idx_path.read_text(encoding="utf-8"))
            done = int(raw.get("count", 0))
            lines = int(raw.get("lines", 0))
            sections = raw.get("sections")
            if 0 <= done <= total_entries and lines >= 0 and isinstance(sections, list):
                return done, lines, sections
    return 0, 0, []


def _render_entries_batch(
    batch: list[tuple[Path, int]],
    render_fn: Callable[[Path, int], str],
) -> list[str]:
    if len(batch) == 1:
        return [render_fn(batch[0][0], batch[0][1])]
    workers = min(8, len(batch))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda item: render_fn(item[0], item[1]), batch))


def sync_stream_file(list_path: Path) -> Path:
    """Append any unrendered playlist entries to `<stem>.<theme>.stream.ansi` and mirror to `.active.stream.ansi`."""
    slug = _theme_slug()
    stream_path, idx_path = stream_paths_for_list(list_path, theme_slug=slug)
    entries = (
        [
            line.strip()
            for line in list_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        if list_path.is_file()
        else []
    )
    done, cur_lines, sections = _load_stream_index(stream_path, idx_path, len(entries))
    if done == 0 and not stream_path.is_file():
        stream_path.parent.mkdir(parents=True, exist_ok=True)
        stream_path.write_text("", encoding="utf-8")
    elif done == 0 and stream_path.is_file() and cur_lines == 0 and entries:
        stream_path.write_text("", encoding="utf-8")

    if done >= len(entries):
        _mirror_active_stream(list_path, stream_path, slug, "")
        return stream_path

    render_fn: Callable[[Path, int], str] = _hook("render_search_markdown", render_search_markdown)
    batch = [(Path(entries[i]), i + 1) for i in range(done, len(entries))]
    chunks = _render_entries_batch(batch, render_fn)
    normalized: list[str] = []
    for (entry_path, idx), chunk in zip(batch, chunks, strict=True):
        if chunk and not chunk.endswith("\n"):
            chunk += "\n"
        sections.append(_extract_section_meta(entry_path, idx, cur_lines + 1))
        cur_lines += chunk.count("\n")
        normalized.append(chunk)

    delta = "".join(normalized)
    with stream_path.open("a", encoding="utf-8") as sf:
        sf.write(delta)
        sf.flush()

    tmp_idx = idx_path.with_suffix(f".{os.getpid()}.tmp")
    tmp_idx.write_text(
        json.dumps({"count": len(entries), "lines": cur_lines, "sections": sections}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_idx, idx_path)
    _mirror_active_stream(list_path, stream_path, slug, delta)
    return stream_path


def _score_query_match(sec_path: str, sec_target: str, expanded_query: str) -> int:
    low_q = expanded_query.lower()
    low_path = sec_path.lower()
    low_target = sec_target.lower()
    if sec_path and os.path.realpath(expanded_query) == sec_path:
        return 100
    if low_q in low_path or low_q in low_target:
        return 80
    if low_target.startswith("$ ") and low_target[2:].startswith(low_q[:48]):
        return 85
    return 0


def _score_line_bonus(sec: dict[str, Any], line: int | None) -> int:
    if line is None:
        return 0
    start = sec.get("start")
    end = sec.get("end")
    if isinstance(start, int) and isinstance(end, int) and start <= line <= end:
        return 30
    if isinstance(start, int) and start == line:
        return 25
    return 0


def _score_section_match(
    sec: dict[str, Any],
    *,
    kinds: set[str] | None,
    resolved_path: str,
    expanded_query: str,
    line: int | None,
) -> int:
    if kinds and str(sec.get("kind") or "") not in kinds and str(sec.get("tool") or "") not in kinds:
        return 0
    sec_path = str(sec.get("path") or "")
    sec_target = str(sec.get("target") or "")
    score = 0
    if resolved_path and sec_path:
        if sec_path == resolved_path:
            score = 100
        elif Path(sec_path).name == Path(resolved_path).name and Path(resolved_path).name:
            score = 50
    elif expanded_query:
        score = _score_query_match(sec_path, sec_target, expanded_query)
    elif kinds:
        score = 20

    return score + _score_line_bonus(sec, line) if score > 0 else 0


def find_stream_section_line(
    list_path: Path,
    *,
    kinds: set[str] | None = None,
    path: str = "",
    query: str = "",
    line: int | None = None,
) -> int | None:
    """Return the 1-based line number in `.stream.ansi` of the best-matching existing section."""
    if not list_path.is_file():
        return None
    stream_path, idx_path = stream_paths_for_list(list_path)
    if not idx_path.is_file():
        sync_stream_file(list_path)
    if not idx_path.is_file():
        return None
    try:
        sections = json.loads(idx_path.read_text(encoding="utf-8")).get("sections") or []
    except (OSError, json.JSONDecodeError):
        return None

    resolved_path = os.path.realpath(os.path.expanduser(path)) if path else ""
    expanded_query = os.path.expanduser(query.strip()) if query else ""
    best_line: int | None = None
    best_score = 0
    for sec in sections:
        if not isinstance(sec, dict) or not isinstance(sec.get("line"), int):
            continue
        score = _score_section_match(
            sec,
            kinds=kinds,
            resolved_path=resolved_path,
            expanded_query=expanded_query,
            line=line,
        )
        if score >= best_score and score > 0:
            best_score = score
            best_line = sec["line"]
    return best_line


def _drain_playlist_to_writer(list_path: Path, writer: Any, seen: int) -> int:
    if not list_path.exists():
        return seen
    entries = [
        line.strip()
        for line in list_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if seen >= len(entries):
        return seen
    render_fn: Callable[[Path, int], str] = _hook("render_search_markdown", render_search_markdown)
    batch = [(Path(entries[i]), i + 1) for i in range(seen, len(entries))]
    chunks = _render_entries_batch(batch, render_fn)
    writer.write("".join(chunks))
    writer.flush()
    return len(entries)
