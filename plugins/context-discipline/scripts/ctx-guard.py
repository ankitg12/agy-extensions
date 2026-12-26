#!/usr/bin/env python3
"""Antigravity CLI SessionStart/PostInvocation hook: repo-local session notes,
post-compaction hook re-arming, and wrap-up nudge."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import contextlib

from turn_state import read_state as read_json  # noqa: E402
from turn_state import (
    rearm_on_compaction,
    safe_id,
)
from turn_state import write_state as write_json

DEFAULT_NOTES_TOKENS = 100_000
DEFAULT_ALERT_TOKENS = 125_000
DEFAULT_RESET_TOKENS = 115_000
DEFAULT_NOTES_FRESH_SECONDS = 300
DEFAULT_NOTES_MAX_BYTES = 16_384
DEFAULT_NOTES_LOCATION = "repo"
DEFAULT_NOTES_LATEST_MAX_AGE_DAYS = 7
DEFAULT_NOTES_INDEX_MAX_ENTRIES = 20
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

    alert = int(ctx_cfg.get("alert_tokens", DEFAULT_ALERT_TOKENS))
    reset = int(ctx_cfg.get("reset_tokens", DEFAULT_RESET_TOKENS))
    default_notes = int(ctx_cfg.get("warn_tokens", DEFAULT_NOTES_TOKENS))
    notes = int(ctx_cfg.get("notes_tokens", default_notes))
    default_notes_reset = min(reset, max(0, notes - 10_000))
    notes_reset = int(ctx_cfg.get("notes_reset_tokens", default_notes_reset))
    fresh_secs = int(ctx_cfg.get("notes_fresh_seconds", DEFAULT_NOTES_FRESH_SECONDS))
    max_bytes = int(ctx_cfg.get("notes_max_bytes", DEFAULT_NOTES_MAX_BYTES))
    notes_enabled = bool(ctx_cfg.get("session_notes_enabled", True))
    notes_location = str(ctx_cfg.get("session_notes_location", DEFAULT_NOTES_LOCATION)).strip().lower()
    if notes_location not in {"repo", "brain"}:
        notes_location = DEFAULT_NOTES_LOCATION
    latest_max_age_days = float(
        ctx_cfg.get("notes_latest_max_age_days", DEFAULT_NOTES_LATEST_MAX_AGE_DAYS)
    )
    compaction_wezterm_popup = bool(
        ctx_cfg.get("compaction_wezterm_popup", DEFAULT_COMPACTION_WEZTERM_POPUP)
    )
    compaction_spill_dir = Path(
        os.path.expanduser(
            str(ctx_cfg.get("compaction_spill_dir", DEFAULT_COMPACTION_SPILL_DIR))
        )
    )
    return {
        "notes_tokens": notes,
        "alert_tokens": alert,
        "reset_tokens": reset,
        "notes_reset_tokens": notes_reset,
        "notes_fresh_seconds": fresh_secs,
        "notes_max_bytes": max_bytes,
        "session_notes_enabled": notes_enabled,
        "session_notes_location": notes_location,
        "notes_latest_max_age_days": latest_max_age_days,
        "compaction_wezterm_popup": compaction_wezterm_popup,
        "compaction_spill_dir": compaction_spill_dir,
    }


def resolve_workspace_dir(payload: dict) -> Path | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        p = Path(os.path.expanduser(cwd.strip()))
        if p.is_dir():
            return p
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for entry in ws_paths:
            if isinstance(entry, str) and entry.strip():
                p = Path(os.path.expanduser(entry.strip()))
                if p.is_dir():
                    return p
    return None


def detect_git_repo(ws_dir: Path) -> tuple[Path, Path] | None:
    """Return (repo_root, git_dir) for ws_dir, or None outside a git repo."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(ws_dir), "rev-parse", "--show-toplevel", "--absolute-git-dir"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    return Path(lines[0]), Path(lines[1])


def is_gitignored(repo_root: Path, rel_name: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "-q", rel_name],
            capture_output=True,
            timeout=1.0,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def resolve_artifact_notes_path(payload: dict, sid: str) -> Path:
    artifact_dir = payload.get("artifactDirectoryPath")
    if isinstance(artifact_dir, str) and artifact_dir.strip():
        return Path(os.path.expanduser(artifact_dir.strip())) / "session_notes.md"
    return Path.home() / ".gemini" / "antigravity-cli" / "brain" / sid / "session_notes.md"


def resolve_notes_path(
    payload: dict, sid: str, location: str = DEFAULT_NOTES_LOCATION
) -> tuple[Path, bool]:
    """Return (notes_path, is_artifact).

    When location == 'repo' and payload points inside a Git repo:
      1. <repo>/local/session-notes/<sid8>.md if <repo>/local/ exists and is gitignored.
      2. <git_dir>/agy/session-notes/<sid8>.md otherwise (automatically untracked by Git).
    Falls back to brain/<sid>/session_notes.md (is_artifact=True) outside Git repos.
    """
    if location == "repo":
        ws_dir = resolve_workspace_dir(payload)
        if ws_dir is not None:
            repo_info = detect_git_repo(ws_dir)
            if repo_info is not None:
                repo_root, git_dir = repo_info
                if (repo_root / "local").is_dir() and is_gitignored(repo_root, "local"):
                    notes_dir = repo_root / "local" / "session-notes"
                else:
                    notes_dir = git_dir / "agy" / "session-notes"
                return notes_dir / f"{sid[:8]}.md", False
    return resolve_artifact_notes_path(payload, sid), True


def resolve_transcript_path(payload: dict, sid: str) -> Path:
    transcript = payload.get("transcriptPath")
    if isinstance(transcript, str) and transcript.strip():
        p = Path(os.path.expanduser(transcript.strip()))
        if p.name == "transcript_full.jsonl":
            compact = p.with_name("transcript.jsonl")
            if compact.is_file():
                return compact
        return p
    return resolve_artifact_notes_path(payload, sid).parent / ".system_generated" / "logs" / "transcript.jsonl"


def extract_latest_checkpoint_summary(transcript_path: Path) -> str | None:
    """Return the latest untruncated CHECKPOINT content from transcript_full.jsonl (fallback: transcript.jsonl)."""
    candidates: list[Path] = []
    full = transcript_path.with_name("transcript_full.jsonl")
    if full != transcript_path:
        candidates.append(full)
    candidates.append(transcript_path)

    for path in candidates:
        if not path.is_file():
            continue
        last_checkpoint_line: str | None = None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"CHECKPOINT"' in line:
                        last_checkpoint_line = line
        except OSError:
            continue
        if not last_checkpoint_line:
            continue
        try:
            obj = json.loads(last_checkpoint_line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "CHECKPOINT":
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return None


def _format_k(tokens: int) -> str:
    if tokens >= 1000:
        return f"{round(tokens / 1000)}k"
    return str(tokens)


def write_compaction_summary_md(
    conv_id: str,
    prev_tokens: int,
    tok_i: int,
    notes_path: Path,
    notes_exists: bool,
    notes_bytes: int,
    rearmed: list[str],
    summary_text: str,
    spill_dir: Path = DEFAULT_COMPACTION_SPILL_DIR,
) -> Path | None:
    """Write a readable compaction summary Markdown file for clicking or WezTerm viewing."""
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        out_path = spill_dir / f"{safe_id(conv_id)[:8]}-compaction-{int(time.time())}.md"
        drop_str = f"{prev_tokens:,} → {tok_i:,}" if prev_tokens > 0 else f"{tok_i:,}"
        notebook_part = (
            f"[{notes_path.name}](file://{notes_path}) ({notes_bytes:,} B)"
            if notes_exists
            else "none"
        )
        rearmed_str = ", ".join(rearmed) if rearmed else "none"
        body = (
            "# Compaction Summary\n\n"
            f"> **Tokens:** {drop_str} · **Notebook:** {notebook_part} · **Re-armed:** {rearmed_str}\n\n"
            f"{summary_text}\n"
        )
        out_path.write_text(body, encoding="utf-8")
        return out_path
    except OSError:
        return None


def _handle_compaction(
    *,
    conv_id: str,
    base_dir: str,
    warn_file: str,
    prev_tokens: int,
    tok_i: int,
    transcript_path: Path,
    notes_path: Path,
    notes_enabled: bool,
    notes_exists: bool,
    notes_bytes: int,
    cfg: dict,
) -> dict:
    rearmed = rearm_on_compaction(conv_id, state_dir=base_dir)
    write_json(
        warn_file,
        {
            "notes_warned": False,
            "alert_warned": False,
            "warned": False,
            "oversize_warned_size": 0,
            "tokens": tok_i,
        },
    )
    summary_md: Path | None = None
    summary_text = extract_latest_checkpoint_summary(transcript_path)
    if summary_text:
        summary_md = write_compaction_summary_md(
            conv_id=conv_id,
            prev_tokens=prev_tokens,
            tok_i=tok_i,
            notes_path=notes_path,
            notes_exists=notes_enabled and notes_exists,
            notes_bytes=notes_bytes,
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
    notebook_part = (
        f"[{notes_path.name}](file://{notes_path}) ({notes_bytes:,} B)"
        if (notes_enabled and notes_exists)
        else "none"
    )
    rearmed_str = ", ".join(rearmed) if rearmed else "none"
    summary_part = (
        f" · **Summary:** [{summary_md.name}](file://{summary_md})"
        if summary_md is not None
        else ""
    )
    banner = (
        f"> **Compacted:** {drop_str} tokens · **Notebook:** {notebook_part}\n"
        f"> **Re-armed:** {rearmed_str}{summary_part}"
    )
    notebook_guidance = (
        f" Durable session notebook is at {notes_path} ({notes_bytes:,} B) — read it if "
        "pre-compaction details or pending items were truncated, and treat its claims as "
        "historical data until verified against live workspace files."
        if (notes_enabled and notes_exists)
        else ""
    )
    return inject_message(
        f"Context compacted ({tok_i:,} tokens). Open your next reply with this exact 2-line "
        f"banner verbatim:\n{banner}\n{notebook_guidance}".strip()
    )


def _notify_compaction_pane(summary_md: Path, conv_id: str) -> bool:
    """Display the compaction summary in the per-conversation WezTerm viewer pane."""
    if os.environ.get("AGY_NO_WEZTERM_POPUP") or not os.environ.get("WEZTERM_PANE"):
        return False
    try:
        from agy_viewer import notify_search_result

        return bool(notify_search_result(summary_md, conv_id))
    except Exception:
        return False


def _extract_note_summary(path: Path) -> str:
    """Return a concise 1-line topic extracted from a session notebook."""
    generic = {"session notes", "session notebook", "notes"}
    fallback = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for _ in range(25):
                raw = f.readline()
                if not raw:
                    break
                line = raw.strip()
                if not line or line in {"---", "..."}:
                    continue
                if line.startswith("#"):
                    heading = line.lstrip("#").strip()
                    if heading and heading.lower() not in generic:
                        return heading[:90]
                    continue
                cleaned = line.lstrip("-*0123456789. ").strip()
                if cleaned and not fallback:
                    fallback = cleaned[:90]
    except OSError:
        return ""
    return fallback


def _fmt_size(size_bytes: int) -> str:
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes} B"


def update_session_index(
    notes_dir: Path, *, max_entries: int = DEFAULT_NOTES_INDEX_MAX_ENTRIES
) -> Path | None:
    """Maintain a compact reverse-chronological INDEX.md inside notes_dir."""
    try:
        entries: list[tuple[float, int, str, str]] = []
        for entry in notes_dir.iterdir():
            if entry.name in {"latest.md", "INDEX.md"} or entry.suffix != ".md":
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            summary = _extract_note_summary(entry) or "(no summary)"
            entries.append((st.st_mtime, st.st_size, entry.name, summary))
        if not entries:
            return None
        entries.sort(key=lambda item: item[0], reverse=True)
        lines = [
            "# Session Notes Index",
            "",
            f"Auto-maintained short-horizon repo working memory (last {max_entries} sessions; "
            "verify claims against live files).",
            "",
        ]
        for mtime, size_b, name, summary in entries[:max_entries]:
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
            lines.append(f"- `{ts}` | [{name}]({name}) ({_fmt_size(size_b)}) — {summary}")
        content = "\n".join(lines) + "\n"
        index_path = notes_dir / "INDEX.md"
        try:
            if index_path.is_file() and index_path.read_text(encoding="utf-8") == content:
                return index_path
        except OSError:
            pass
        tmp = notes_dir / f".INDEX.{os.getpid()}.tmp"
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, index_path)
        return index_path
    except OSError:
        return None


def update_latest_pointer(notes_path: Path) -> None:
    """Atomically point <notes_dir>/latest.md at notes_path.name and refresh INDEX.md."""
    latest = notes_path.parent / "latest.md"
    target = notes_path.name
    try:
        if not (latest.is_symlink() and os.readlink(latest) == target):
            notes_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = notes_path.parent / f".latest.{os.getpid()}.tmp"
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            os.symlink(target, tmp)
            os.replace(tmp, latest)
    except OSError:
        pass
    update_session_index(notes_path.parent)


def format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def evaluate_session_start(payload: dict, sid: str, cfg: dict, now_ts: float) -> dict:
    if not cfg["session_notes_enabled"] or cfg["session_notes_location"] == "brain":
        return {}
    notes_path, is_artifact = resolve_notes_path(payload, sid, cfg["session_notes_location"])
    if is_artifact:
        return {}
    latest = notes_path.parent / "latest.md"
    if not latest.is_file():
        return {}
    try:
        target = latest.resolve()
        if target == notes_path.resolve():
            return {}
        st = target.stat()
    except OSError:
        return {}
    if st.st_size <= 0:
        return {}
    max_age_days = cfg["notes_latest_max_age_days"]
    age_secs = max(0.0, now_ts - st.st_mtime)
    if max_age_days > 0 and age_secs > max_age_days * 86400:
        return {}
    index_path = notes_path.parent / "INDEX.md"
    index_hint = f"; recent index at {index_path}" if index_path.is_file() else ""
    return inject_message(
        f"Prior repo session notebook available at {latest} -> {target.name} "
        f"({st.st_size:,} B, updated {format_age(age_secs)}){index_hint}. Read it only if continuing "
        "recent work in this repo, and treat its claims as historical until verified against live files."
    )


def notes_state(notes_path: Path, now: float, fresh_seconds: int) -> tuple[bool, bool, int]:
    """Return (exists_nonempty, is_fresh, size_bytes)."""
    try:
        st = notes_path.stat()
        size = st.st_size
        exists = size > 0
        is_fresh = exists and (now - st.st_mtime) <= fresh_seconds
        return exists, is_fresh, size
    except OSError:
        return False, False, 0


def inject_message(text: str) -> dict:
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": text,
                    "metadata": {"source": "ctx-guard"},
                }
            }
        ]
    }


def _handle_oversize_notes(
    *,
    warn_file: str,
    notes_warned: bool,
    alert_warned: bool,
    notes_path: Path,
    notes_bytes: int,
    max_bytes: int,
    tok_i: int,
) -> dict:
    write_json(
        warn_file,
        {
            "notes_warned": notes_warned,
            "alert_warned": alert_warned,
            "warned": alert_warned,
            "oversize_warned_size": notes_bytes,
            "tokens": tok_i,
        },
    )
    return inject_message(
        f"Session notebook {notes_path} is {notes_bytes:,} bytes, exceeding the "
        f"{max_bytes:,}-byte (16 KiB) cap. Prune it in place now: keep a 1-line-per-item "
        "index (decisions, verified paths/commits, blockers, next steps), replace stale "
        "entries instead of appending, remove copied logs/file bodies, and point to "
        "transcript.jsonl for raw detail."
    )


def evaluate(
    payload: dict,
    *,
    state_dir: str | None = None,
    now: float | None = None,
) -> dict:
    conv_id = payload.get("conversationId", "")
    if not conv_id:
        return {}

    sid = safe_id(conv_id)
    now_ts = time.time() if now is None else now
    cfg = load_config()

    if payload.get("hookEventName") == "SessionStart":
        return evaluate_session_start(payload, sid, cfg, now_ts)

    base_dir = state_dir or os.environ.get("AGY_CTX_STATE_DIR") or "/tmp"
    ctx_file = os.path.join(base_dir, f"agy-ctx-{sid}.json")
    warn_file = os.path.join(base_dir, f"agy-ctx-warned-{sid}.json")

    ctx = read_json(ctx_file)
    tokens = ctx.get("total_input_tokens")
    if not isinstance(tokens, (int, float)):
        return {}

    tok_i = int(tokens)
    notes_tokens = cfg["notes_tokens"]
    alert_tokens = cfg["alert_tokens"]
    reset_tokens = cfg["reset_tokens"]
    notes_reset_tokens = cfg["notes_reset_tokens"]
    fresh_secs = cfg["notes_fresh_seconds"]
    max_bytes = cfg["notes_max_bytes"]
    notes_enabled = cfg["session_notes_enabled"]
    notes_location = cfg["session_notes_location"]

    warn_state = read_json(warn_file)
    alert_warned = bool(warn_state.get("alert_warned", warn_state.get("warned", False)))
    notes_warned = bool(warn_state.get("notes_warned", False))
    oversize_warned_size = int(warn_state.get("oversize_warned_size", 0))
    prev_tokens = int(warn_state.get("tokens") or 0)
    was_high = alert_warned or notes_warned

    notes_path, is_artifact = resolve_notes_path(payload, sid, notes_location)
    transcript_path = resolve_transcript_path(payload, sid)
    notes_exists, notes_fresh, notes_bytes = notes_state(notes_path, now_ts, fresh_secs)
    if notes_exists and not is_artifact:
        update_latest_pointer(notes_path)
    notes_oversized = max_bytes > 0 and notes_bytes > max_bytes

    if notes_enabled and notes_oversized and notes_bytes != oversize_warned_size:
        return _handle_oversize_notes(
            warn_file=warn_file,
            notes_warned=notes_warned,
            alert_warned=alert_warned,
            notes_path=notes_path,
            notes_bytes=notes_bytes,
            max_bytes=max_bytes,
            tok_i=tok_i,
        )

    high_compacted = was_high and tok_i < notes_reset_tokens
    manual_compacted = (
        prev_tokens >= DEFAULT_COMPACT_MIN_PREV_TOKENS
        and tok_i <= int(prev_tokens * DEFAULT_COMPACT_DROP_RATIO)
    )
    if high_compacted or manual_compacted:
        return _handle_compaction(
            conv_id=conv_id,
            base_dir=base_dir,
            warn_file=warn_file,
            prev_tokens=prev_tokens,
            tok_i=tok_i,
            transcript_path=transcript_path,
            notes_path=notes_path,
            notes_enabled=notes_enabled,
            notes_exists=notes_exists,
            notes_bytes=notes_bytes,
            cfg=cfg,
        )

    if tok_i < notes_reset_tokens:
        if oversize_warned_size or tok_i != prev_tokens:
            write_json(
                warn_file,
                {
                    "notes_warned": False,
                    "alert_warned": False,
                    "warned": False,
                    "oversize_warned_size": 0,
                    "tokens": tok_i,
                },
            )
        return {}

    if tok_i < reset_tokens and alert_warned:
        alert_warned = False
        write_json(
            warn_file,
            {
                "notes_warned": notes_warned,
                "alert_warned": False,
                "warned": False,
                "oversize_warned_size": 0 if not notes_oversized else oversize_warned_size,
                "tokens": tok_i,
            },
        )

    return _evaluate_high_water(
        ctx=ctx,
        tok_i=tok_i,
        prev_tokens=prev_tokens,
        warn_file=warn_file,
        notes_tokens=notes_tokens,
        alert_tokens=alert_tokens,
        max_bytes=max_bytes,
        notes_enabled=notes_enabled,
        notes_warned=notes_warned,
        alert_warned=alert_warned,
        notes_fresh=notes_fresh,
        notes_oversized=notes_oversized,
        oversize_warned_size=oversize_warned_size,
        notes_path=notes_path,
        notes_bytes=notes_bytes,
        is_artifact=is_artifact,
        transcript_path=transcript_path,
    )


def _build_alert_message(
    *,
    tok_i: int,
    alert_tokens: int,
    pct_str: str,
    notes_enabled: bool,
    notes_fresh: bool,
    notes_oversized: bool,
    notes_path: Path,
    notes_bytes: int,
    subagent_brief: str,
) -> str:
    if not notes_enabled:
        return (
            f"Context usage reached {tok_i:,} / {alert_tokens:,} tokens{pct_str}. "
            "Finish the current step concisely without extra reads and "
            "explicitly remind the user to run /compact."
        )
    if notes_fresh and not notes_oversized:
        return (
            f"Context usage reached {tok_i:,} / {alert_tokens:,} tokens{pct_str}. "
            f"{notes_path} ({notes_bytes:,} B) was updated recently; finish the current "
            "step concisely without extra reads and explicitly remind the user to run /compact."
        )
    return (
        f"Context usage reached {tok_i:,} / {alert_tokens:,} tokens{pct_str}. "
        f"If no note-keeper subagent is already running, launch {subagent_brief} "
        "(or write a minimal inline update if subagents are unavailable), then "
        "finish concisely without extra reads and explicitly remind the user to run /compact."
    )


def _evaluate_high_water(
    *,
    ctx: dict,
    tok_i: int,
    prev_tokens: int,
    warn_file: str,
    notes_tokens: int,
    alert_tokens: int,
    max_bytes: int,
    notes_enabled: bool,
    notes_warned: bool,
    alert_warned: bool,
    notes_fresh: bool,
    notes_oversized: bool,
    oversize_warned_size: int,
    notes_path: Path,
    notes_bytes: int,
    is_artifact: bool,
    transcript_path: Path,
) -> dict:
    true_pct = ctx.get("true_percentage")
    pct_str = f" ({true_pct:.1f}% of window)" if isinstance(true_pct, (int, float)) else ""
    write_rule = (
        "written with ArtifactMetadata"
        if is_artifact
        else "written with write_file (omit ArtifactMetadata — repo-local path)"
    )
    notebook_rules = (
        f"target <= 4 KiB (hard cap {max_bytes:,} B); store ONLY non-duplicated facts/pointers "
        "that native <CONTEXT_SUMMARY> loses — exact paths/lines, commit SHAs, verified config "
        "keys/values, DO-NOT-TOUCH dirty files, verbatim open user asks, and transcript.jsonl "
        "line pointers; 1 line per item, replace stale entries in place, no narrative recap or "
        f"copied logs/file bodies, {write_rule}"
    )
    subagent_brief = (
        'invoke_subagent(TypeName="self", Model="flash", Role="Session Note Keeper") '
        f"to read {transcript_path} and update {notes_path} in place ({notebook_rules})"
    )

    if tok_i >= alert_tokens and not alert_warned:
        write_json(
            warn_file,
            {
                "notes_warned": True,
                "alert_warned": True,
                "warned": True,
                "oversize_warned_size": notes_bytes if notes_oversized else 0,
                "tokens": tok_i,
            },
        )
        return inject_message(
            _build_alert_message(
                tok_i=tok_i,
                alert_tokens=alert_tokens,
                pct_str=pct_str,
                notes_enabled=notes_enabled,
                notes_fresh=notes_fresh,
                notes_oversized=notes_oversized,
                notes_path=notes_path,
                notes_bytes=notes_bytes,
                subagent_brief=subagent_brief,
            )
        )

    if (
        notes_enabled
        and 0 < notes_tokens < alert_tokens
        and tok_i >= notes_tokens
        and not notes_warned
    ):
        write_json(
            warn_file,
            {
                "notes_warned": True,
                "alert_warned": alert_warned,
                "warned": alert_warned,
                "oversize_warned_size": notes_bytes if notes_oversized else 0,
                "tokens": tok_i,
            },
        )
        if notes_fresh and not notes_oversized:
            return {}
        return inject_message(
            f"Context usage reached {tok_i:,} / {alert_tokens:,} tokens{pct_str} "
            f"(approaching compaction). Offload notebook maintenance in parallel: launch "
            f"{subagent_brief}. Do not write the notebook inline or wait for it — keep working."
        )

    if tok_i != prev_tokens:
        write_json(
            warn_file,
            {
                "notes_warned": notes_warned,
                "alert_warned": alert_warned,
                "warned": alert_warned,
                "oversize_warned_size": notes_bytes if notes_oversized else oversize_warned_size,
                "tokens": tok_i,
            },
        )
    return {}


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return
    print(json.dumps(evaluate(payload)))


if __name__ == "__main__":
    main()
