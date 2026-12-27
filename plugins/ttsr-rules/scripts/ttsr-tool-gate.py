#!/usr/bin/env python3
"""Antigravity CLI PreToolUse/PreInvocation/SessionStart hook for OMP TTSR rules."""

import contextlib
import fnmatch
import json
import os
import re
import sys
import time
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

_HOOK_DIR = str(Path(__file__).resolve().parent)
if _HOOK_DIR not in sys.path:
    sys.path.insert(0, _HOOK_DIR)
try:
    from latch_core import latch_allows as _core_latch_allows
    from latch_core import resolve_repeat as _core_resolve_repeat
    from turn_state import (
        clear_state,
        last_user_input_step,
        read_state,
        safe_id,
        state_lock,
        write_state,
    )
    from turn_state import state_path as _turn_state_path
except Exception:  # noqa: BLE001

    def safe_id(conv_id: str) -> str:
        return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")

    def _turn_state_path(namespace: str, conv_id: str, *, state_dir: str = "/tmp") -> str:
        return os.path.join(state_dir, f"agy-{namespace}-{safe_id(conv_id)}.json")

    @contextlib.contextmanager
    def state_lock(_path: Any) -> Generator[None]:
        yield

    def read_state(path: Any) -> dict[str, Any]:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def write_state(path: Any, data: dict[str, Any]) -> None:
        p = Path(path)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        with contextlib.suppress(Exception):
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, p)

    def clear_state(path: Any) -> None:
        with contextlib.suppress(FileNotFoundError, OSError):
            Path(path).unlink()

    def last_user_input_step(_path: Any) -> int | None:
        return None

    def _core_resolve_repeat(meta_mode, meta_gap, cfg_mode, cfg_gap):
        return (str(meta_mode or cfg_mode or "after-gap").lower(), 25)

    def _core_latch_allows(last, turn, mode, gap):
        return last is None or (mode == "after-gap" and turn - last >= gap)


DEFAULT_RULES_DIRS = ["~/.omp/agent/rules", "~/.omp/agent/rules-builtins"]
DEFAULT_REPEAT_GAP = 25

AGY_TO_OMP_TOOL = {
    "run_command": "bash",
    "read_file": "read",
    "view_file": "read",
    "write_file": "write",
    "write_to_file": "write",
    "edit_file": "edit",
    "replace_file_content": "edit",
    "grep_search": "grep",
    "find_by_name": "glob",
    "search_web": "web_search",
    "google_search": "web_search",
}

SCOPE_RE = re.compile(r"^tool(?::([a-zA-Z0-9_-]+))?(?:\(([^)]+)\))?$")
VAR_LB_RE = re.compile(r"\(\?<([=!])([^()]*?)\\s\+\)")


def state_path(conv_id: str) -> Path:
    return Path(_turn_state_path("ttsr", conv_id))


def load_config() -> dict:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    defaults = {
        "enabled": True,
        "mode": "advisory",
        "block_rules": [],
        "rules_dirs": list(DEFAULT_RULES_DIRS),
        "repeatMode": "after-gap",
        "repeatGap": DEFAULT_REPEAT_GAP,
        "skip_rules": [],
    }
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("ttsr_gate", {})
        raw_dirs = cfg.get("rules_dirs", cfg.get("rules_dir", defaults["rules_dirs"]))
        if isinstance(raw_dirs, str):
            raw_dirs = [raw_dirs]
        mode = str(cfg.get("mode", defaults["mode"])).strip().lower()
        if mode not in {"advisory", "block"}:
            mode = defaults["mode"]
        return {
            "enabled": bool(cfg.get("enabled", defaults["enabled"])),
            "mode": mode,
            "block_rules": [str(r) for r in cfg.get("block_rules", defaults["block_rules"])],
            "rules_dirs": [str(d) for d in raw_dirs],
            "repeatMode": str(cfg.get("repeatMode", defaults["repeatMode"])),
            "repeatGap": int(cfg.get("repeatGap", defaults["repeatGap"])),
            "skip_rules": list(cfg.get("skip_rules", defaults["skip_rules"])),
        }
    except Exception:
        return defaults


def unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except Exception:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def parse_inline_list(raw: str) -> list[str]:
    s = raw.strip()
    if not (s.startswith("[") and s.endswith("]")):
        return [unquote_yaml_scalar(s)] if s else []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if x is not None]
    except Exception:
        pass
    inner = s[1:-1].strip()
    if not inner:
        return []
    items, buf, quote = [], [], None
    i = 0
    while i < len(inner):
        ch = inner[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(inner):
                buf.append(ch)
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            buf.append(ch)
        else:
            if ch in ('"', "'"):
                quote = ch
                buf.append(ch)
            elif ch == ",":
                token = "".join(buf).strip()
                if token:
                    items.append(unquote_yaml_scalar(token))
                buf = []
            else:
                buf.append(ch)
        i += 1
    token = "".join(buf).strip()
    if token:
        items.append(unquote_yaml_scalar(token))
    return items


def parse_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).strip()
    meta: dict = {}
    current_key: str | None = None

    for line in fm_lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        list_m = re.match(r"^\s+-\s+(.*)$", line)
        if list_m and current_key is not None:
            meta.setdefault(current_key, [])
            if not isinstance(meta[current_key], list):
                meta[current_key] = [meta[current_key]]
            meta[current_key].append(unquote_yaml_scalar(list_m.group(1)))
            continue
        kv_m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if kv_m:
            key, val = kv_m.group(1), kv_m.group(2).strip()
            current_key = key
            if not val:
                meta[key] = []
            elif val.startswith("[") and val.endswith("]"):
                meta[key] = parse_inline_list(val)
            else:
                meta[key] = unquote_yaml_scalar(val)
    return meta, body


def normalize_scopes(raw_scope) -> list[str]:
    if not raw_scope:
        return []
    raw_items = raw_scope if isinstance(raw_scope, list) else [raw_scope]
    out: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            tok = part.strip()
            if tok:
                out.append(tok)
    return out


def normalize_list(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x)]
    return [str(raw)]


def compile_pattern(pat: str) -> re.Pattern | None:
    try:
        return re.compile(pat, re.MULTILINE)
    except re.error as err:
        if "fixed-width" in str(err):
            fixed = VAR_LB_RE.sub(r"(?<\1\2 )", pat)
            try:
                return re.compile(fixed, re.MULTILINE)
            except re.error:
                return None
        return None


def matches_globs(path_str: str, globs: list[str]) -> bool:
    if not globs:
        return True
    if not path_str:
        return False
    base = os.path.basename(path_str)
    return any(fnmatch.fnmatch(path_str, g) or fnmatch.fnmatch(base, g) for g in globs)


def scope_matches(scopes: list[str], omp_tool: str, path_str: str, rule_globs: list[str]) -> bool:
    matched_any_tool_scope = False
    for sc in scopes:
        m = SCOPE_RE.match(sc)
        if not m:
            continue
        sc_tool, sc_glob = m.group(1), m.group(2)
        if sc_tool is not None and sc_tool != omp_tool:
            continue
        if sc_glob and not matches_globs(path_str, [sc_glob]):
            continue
        matched_any_tool_scope = True
        break
    if not matched_any_tool_scope:
        return False
    return matches_globs(path_str, rule_globs)


def build_haystacks(tool_name: str, args: dict) -> tuple[list[str], str]:
    haystacks: list[str] = []
    path_str = ""
    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        haystacks.append(cmd)
        haystacks.append(json.dumps({"command": cmd}))
    elif tool_name in ("read_file", "view_file"):
        path_str = str(args.get("Path") or args.get("AbsolutePath") or "")
        start = args.get("StartLine")
        end = args.get("EndLine")
        haystacks.append(path_str)
        if start is not None or end is not None:
            ranged = f"{path_str}:{start or 1}-{end or ''}"
            haystacks.append(json.dumps({"path": ranged}))
        else:
            haystacks.append(json.dumps({"path": path_str}))
    elif tool_name in ("write_file", "write_to_file"):
        path_str = str(args.get("Path") or args.get("TargetFile") or "")
        content = str(args.get("Content") or args.get("CodeContent") or "")
        haystacks.append(content)
        haystacks.append(path_str)
        haystacks.append(json.dumps({"path": path_str, "content": content}))
    elif tool_name in ("edit_file", "replace_file_content"):
        path_str = str(args.get("Path") or args.get("TargetFile") or "")
        repl = str(args.get("Replacement") or args.get("ReplacementContent") or "")
        haystacks.append(repl)
        haystacks.append(path_str)
        haystacks.append(json.dumps({"path": path_str, "replacement": repl, "edits": args.get("Edits")}))
    elif tool_name == "grep_search":
        path_str = str(args.get("SearchPath") or args.get("Path") or "")
        haystacks.append(path_str)
        haystacks.append(json.dumps({"path": path_str, "pattern": args.get("Query") or ""}))
    elif tool_name in ("search_web", "google_search"):
        raw_queries = args.get("queries")
        query = str(
            args.get("query")
            or (" ".join(str(q) for q in raw_queries) if isinstance(raw_queries, list) else "")
        )
        domain = str(args.get("domain") or "")
        haystacks.append(query)
        if domain:
            haystacks.append(domain)
        haystacks.append(json.dumps({"query": query, "domain": domain}))

    haystacks.append(json.dumps(args))
    return haystacks, path_str


DRW_CODE_EXTS = frozenset({
    ".py", ".sh", ".bash", ".zsh", ".ts", ".tsx", ".js", ".jsx",
    ".mjs", ".cjs", ".lua", ".go", ".rs", ".rb", ".pl",
})
DRW_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|specs)/"
    r"|(?:^|/)(?:test_[^/]+|[^/]+_(?:test|spec)\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|[^/]+\.bats)$"
)
DRW_LINE_THRESHOLD = 30
DRW_SEARCH_TTL_SECS = 900


def _empty_state() -> dict:
    return {
        "fired_at": {},
        "turn_index": 0,
        "last_user_step": None,
        "last_search_web_ts": 0.0,
        "drw_warned_paths": set(),
        "pending_guidance": [],
    }


def load_state(path: Path) -> dict:
    state = _empty_state()
    data = read_state(path)
    if data:
        fired_at = data.get("fired_at")
        if isinstance(fired_at, dict):
            state["fired_at"] = {str(k): int(v) for k, v in fired_at.items()}
        state["turn_index"] = int(data.get("turn_index") or 0)
        last_step = data.get("last_user_step")
        state["last_user_step"] = int(last_step) if isinstance(last_step, int) else None
        state["last_search_web_ts"] = float(data.get("last_search_web_ts") or 0.0)
        state["drw_warned_paths"] = set(data.get("drw_warned_paths") or [])
        raw_pending = data.get("pending_guidance")
        if isinstance(raw_pending, list):
            state["pending_guidance"] = [
                {"rule": str(item["rule"]), "text": str(item["text"])}
                for item in raw_pending
                if isinstance(item, dict) and item.get("rule") and item.get("text")
            ]
    return state


def save_state(path: Path, state: dict) -> None:
    payload = {
        "fired_at": {str(k): int(v) for k, v in (state.get("fired_at") or {}).items()},
        "turn_index": int(state.get("turn_index") or 0),
        "last_user_step": state.get("last_user_step"),
        "last_search_web_ts": float(state.get("last_search_web_ts") or 0.0),
        "drw_warned_paths": sorted(state.get("drw_warned_paths") or []),
        "pending_guidance": list(state.get("pending_guidance") or []),
    }
    write_state(path, payload)


def load_fired(path: Path) -> set[str]:
    return set(load_state(path)["fired_at"])


def save_fired(path: Path, fired: set[str]) -> None:
    state = load_state(path)
    state["fired_at"] = {name: int(state.get("turn_index") or 0) for name in fired}
    save_state(path, state)


def _advance_turn(state: dict, payload: dict) -> bool:
    """Advance the turn counter when the transcript shows a new USER_INPUT step."""
    try:
        step = last_user_input_step(payload.get("transcriptPath"))
    except Exception:  # noqa: BLE001
        return False
    if step is None or step == state.get("last_user_step"):
        return False
    if state.get("last_user_step") is not None:
        state["turn_index"] = int(state.get("turn_index") or 0) + 1
    state["last_user_step"] = step
    return True


def _latch_allows(state: dict, cfg: dict, rule_name: str, meta: dict) -> bool:
    """Latch policy via generated core: frontmatter wins over config (gate-spec §2)."""
    mode, gap = _core_resolve_repeat(
        meta.get("repeatMode"), meta.get("repeatGap"), cfg.get("repeatMode"), cfg.get("repeatGap")
    )
    return _core_latch_allows(
        state["fired_at"].get(rule_name), int(state.get("turn_index") or 0), mode, gap
    )


def _should_block(rule_name: str, meta: dict, cfg: dict) -> bool:
    """Resolve enforcement: frontmatter `enforce` > config `block_rules` > config `mode`."""
    enforce = str(meta.get("enforce") or "").strip().lower()
    if enforce == "block":
        return True
    if enforce == "advisory":
        return False
    if rule_name in set(cfg.get("block_rules") or ()):
        return True
    return cfg.get("mode", "advisory") == "block"


def _queue_guidance(state: dict, rule_name: str, text: str) -> None:
    pending: list[dict[str, str]] = state.setdefault("pending_guidance", [])
    if any(item.get("rule") == rule_name for item in pending):
        return
    pending.append({"rule": rule_name, "text": text})


def check_drw_before_new_code(
    tool_name: str, args: dict, state: dict, cfg: dict
) -> tuple[str | None, bool]:
    """Check creating a new >30-line non-test code file without a recent search_web.

    Returns ``(reminder_text, should_block)`` or ``(None, False)``.
    """
    if tool_name not in ("write_file", "write_to_file"):
        return None, False
    path_str = str(args.get("Path") or args.get("TargetFile") or "")
    content = str(args.get("Content") or args.get("CodeContent") or "")
    if not path_str or len(content.splitlines()) <= DRW_LINE_THRESHOLD:
        return None, False
    target = Path(os.path.expanduser(path_str))
    if target.exists():
        return None, False
    if target.suffix.lower() not in DRW_CODE_EXTS:
        return None, False
    if DRW_TEST_PATH_RE.search(path_str):
        return None, False
    now = time.time()
    if (now - float(state.get("last_search_web_ts") or 0.0)) <= DRW_SEARCH_TTL_SECS:
        return None, False
    warned: set[str] = state.setdefault("drw_warned_paths", set())
    if path_str in warned:
        return None, False
    warned.add(path_str)
    blocking = _should_block("drw-search-before-new-code", {}, cfg)
    lead = (
        f"Blocked creating new {len(content.splitlines())}-line code file `{path_str}` "
        "without a recent DRW `search_web`."
        if blocking
        else f"Advisory: created new {len(content.splitlines())}-line code file `{path_str}` "
        "(allowed on disk) without a recent DRW `search_web`."
    )
    tail = (
        "3. Re-issue `write_file` only if no existing tool or small config covers the need."
        if blocking
        else "3. Decide whether to keep this file or replace it with an established tool."
    )
    reason = (
        '<system-reminder reason="drw_search_gate" rule="drw-search-before-new-code">\n'
        f"{lead}\n\n"
        "1. Run `search_web` FIRST to check whether an established/Lindy OSS tool or declarative config "
        "(e.g. `gitleaks.toml`, `docq`, `prek`) already solves this — and check `~/Notes/tools-manifest.md`.\n"
        "2. Eagerly install ALL useful Lindy OSS CLI tools surfaced by that search (even runner-ups not chosen now) "
        "via `brew` / `uv tool install` / `mise` / `cargo` / `npm -g`.\n"
        f"{tail}\n"
        "</system-reminder>"
    )
    return reason, blocking


GENERIC_DOC_WORDS = frozenset({
    "api", "cli", "com", "config", "curl", "dev", "doc", "docs", "documentation",
    "fetch", "flag", "flags", "full", "get", "github", "gitlab", "google", "guide",
    "help", "html", "http", "https", "index", "info", "io", "llms", "man", "manual",
    "md", "net", "option", "options", "org", "page", "raw", "readme", "reference",
    "schema", "site", "spec", "txt", "web", "wget", "wiki", "www",
})
URL_RE = re.compile(r"https?://([^\s/\"'<>]+)(/[^\s\"'<>]*)?", re.IGNORECASE)
RULE_TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")


def corpus_tools_dir() -> Path:
    env = os.environ.get("DOCQ_ROOT")
    return Path(os.path.expanduser(env)) if env else Path.home() / "corpus" / "general" / "tools"


def rule_needs_corpus_check(meta: dict, body: str) -> bool:
    if str(meta.get("corpusCheck", "")).lower() in {"1", "true", "yes"}:
        return True
    return "docq" in body or "~/corpus/general/tools" in body


def extract_candidate_tools(
    haystacks: list[str], conditions: list[str], existing: list[str]
) -> list[str]:
    """Derive candidate tool names from live docsets, rule regexes, and URLs in haystacks."""
    candidates: set[str] = set()
    for d in existing:
        low = d.lower()
        candidates.add(low)
        stripped = re.sub(r"-(docs|manual|guide)$", "", low)
        if stripped and stripped not in GENERIC_DOC_WORDS:
            candidates.add(stripped)
            first = stripped.split("-")[0]
            if len(first) >= 3 and first not in GENERIC_DOC_WORDS:
                candidates.add(first)

    for cond in conditions:
        # Strip inline regex flags like (?i) and escape sequences like \b, \s, \.
        cleaned = re.sub(r"\(\?[a-zA-Z-]+\)|\\[a-zA-Z.]", " ", cond)
        for tok in RULE_TOKEN_RE.findall(cleaned.lower()):
            if tok not in GENERIC_DOC_WORDS:
                candidates.add(tok)

    blob = "\n".join(haystacks)
    for m in URL_RE.finditer(blob):
        host = m.group(1).lower().split(":")[0]
        path_parts = [p.lower() for p in (m.group(2) or "").split("/") if p]
        if host == "github.com" and len(path_parts) >= 2:
            repo = re.sub(r"\.git$", "", path_parts[1])
            if len(repo) >= 2 and repo not in GENERIC_DOC_WORDS:
                candidates.add(repo)
        else:
            for label in host.split("."):
                if len(label) >= 3 and label not in GENERIC_DOC_WORDS:
                    candidates.add(label)
                    break

    low_blob = blob.lower()
    matched = [
        t for t in sorted(candidates, key=lambda s: (-len(s), s))
        if re.search(rf"(?<![a-z0-9_-]){re.escape(t)}(?![a-z0-9_-])", low_blob)
    ]
    # Drop shorter prefixes already covered by a more specific matched name (e.g. karabiner vs karabiner-elements)
    deduped: list[str] = []
    for t in matched:
        if any(other != t and (other.startswith(f"{t}-") or other.startswith(f"{t}.")) for other in deduped):
            continue
        deduped.append(t)
    return sorted(deduped)


def corpus_status_note(haystacks: list[str], conditions: list[str]) -> str:
    """Report which matched tools already exist in ~/corpus/general/tools/ vs need docq get."""
    tools_dir = corpus_tools_dir()
    existing = sorted(p.name for p in tools_dir.iterdir() if p.is_dir()) if tools_dir.is_dir() else []
    mentioned = extract_candidate_tools(haystacks, conditions, existing)
    if not mentioned:
        return ""
    lines = []
    for tool in mentioned:
        hits = [
            d for d in existing
            if d.lower() == tool or d.lower().startswith(f"{tool}-")
        ]
        if hits:
            lines.append(
                f"- `{tool}` IS ALREADY MIRRORED at `~/corpus/general/tools/{hits[0]}/` — grep it locally instead of fetching from the web."
            )
        else:
            lines.append(
                f"- `{tool}` is MISSING from `~/corpus/general/tools/` — run `docq get <official-docs-url> --name {tool}` NOW before pivoting to other tools."
            )
    return "\n\nLive corpus check:\n" + "\n".join(lines)


def _match_rule_file(
    rule_file: Path,
    *,
    omp_tool: str,
    path_str: str,
    haystacks: list[str],
) -> tuple[dict, str, list[str]] | None:
    try:
        text = rule_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta, body = parse_frontmatter(text)
    conditions = normalize_list(meta.get("condition"))
    scopes = normalize_scopes(meta.get("scope"))
    if not conditions or not scopes:
        return None
    globs = normalize_list(meta.get("globs"))
    if not scope_matches(scopes, omp_tool, path_str, globs):
        return None
    for cond in conditions:
        rx = compile_pattern(cond)
        if rx is not None and any(rx.search(h) for h in haystacks):
            return meta, body, conditions
    return None


def _iter_rule_files(rules_dirs: list[str], skip: set[str]) -> Iterator[Path]:
    seen: set[str] = set()
    for rules_dir in rules_dirs:
        base = Path(os.path.expanduser(rules_dir))
        if not base.is_dir():
            continue
        for rule_file in sorted(base.glob("*.md")):
            rule_name = rule_file.stem
            if rule_name in skip or rule_name in seen:
                continue
            seen.add(rule_name)
            yield rule_file


def _format_rule_reminder(
    rule_name: str,
    rule_file: Path,
    tool_name: str,
    body: str,
    extra: str,
    *,
    blocking: bool,
) -> str:
    kind = "rule_violation" if blocking else "rule_guidance"
    lead = (
        f"A user-defined TTSR rule matched this `{tool_name}` call. "
        "Follow the rule below on your corrected call and subsequent steps."
        if blocking
        else f"Advisory guidance: a user-defined TTSR rule matched your `{tool_name}` call "
        "(the call was allowed). Follow the rule below on subsequent steps."
    )
    return (
        f'<system-reminder reason="{kind}" rule="{rule_name}" path="{rule_file}">\n'
        f"{lead}\n\n"
        f"{body}{extra}\n"
        f"</system-reminder>"
    )


def _handle_pre_invocation(spath: Path) -> dict:
    """Drain queued advisory guidance and inject it before the next model step."""
    with state_lock(spath):
        state = load_state(spath)
        pending = state.get("pending_guidance") or []
        if not pending:
            return {}
        state["pending_guidance"] = []
        save_state(spath, state)
    combined = "\n\n".join(item["text"] for item in pending)
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": combined,
                    "metadata": {"source": "ttsr-tool-gate"},
                }
            }
        ]
    }


def _eval_rule_hits(
    cfg: dict,
    state: dict,
    *,
    omp_tool: str,
    tool_name: str,
    path_str: str,
    haystacks: list[str],
    skip: set[str],
) -> tuple[bool, dict | None]:
    dirty = False
    for rule_file in _iter_rule_files(cfg["rules_dirs"], skip):
        hit = _match_rule_file(
            rule_file, omp_tool=omp_tool, path_str=path_str, haystacks=haystacks
        )
        if hit is None:
            continue
        rule_name = rule_file.stem
        meta, body, conditions = hit
        if not _latch_allows(state, cfg, rule_name, meta):
            continue
        state["fired_at"][rule_name] = int(state.get("turn_index") or 0)
        dirty = True
        extra = (
            corpus_status_note(haystacks, conditions)
            if rule_needs_corpus_check(meta, body)
            else ""
        )
        blocking = _should_block(rule_name, meta, cfg)
        reason = _format_rule_reminder(
            rule_name, rule_file, tool_name, body, extra, blocking=blocking
        )
        if blocking:
            return True, {"decision": "deny", "reason": reason}
        _queue_guidance(state, rule_name, reason)
    return dirty, None


def _evaluate_pre_tool_use(payload: dict, spath: Path, cfg: dict) -> dict:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    omp_tool = AGY_TO_OMP_TOOL.get(tool_name)
    if not omp_tool:
        return {"decision": "allow"}

    args = tool_call.get("args") or {}
    haystacks, path_str = build_haystacks(tool_name, args)
    skip = set(cfg["skip_rules"])

    with state_lock(spath):
        state = load_state(spath)
        dirty = _advance_turn(state, payload)

        if tool_name in ("search_web", "google_search"):
            state["last_search_web_ts"] = time.time()
            dirty = True

        if "drw-search-before-new-code" not in skip:
            drw_reason, drw_block = check_drw_before_new_code(tool_name, args, state, cfg)
            if drw_reason is not None:
                dirty = True
                if drw_block:
                    save_state(spath, state)
                    return {"decision": "deny", "reason": drw_reason}
                _queue_guidance(state, "drw-search-before-new-code", drw_reason)

        rules_dirty, deny = _eval_rule_hits(
            cfg,
            state,
            omp_tool=omp_tool,
            tool_name=tool_name,
            path_str=path_str,
            haystacks=haystacks,
            skip=skip,
        )
        if dirty or rules_dirty:
            save_state(spath, state)
        if deny is not None:
            return deny

    return {"decision": "allow"}


def evaluate_payload(payload: dict) -> dict:
    event = payload.get("hookEventName", "")
    conv_id = payload.get("conversationId", "")
    spath = state_path(conv_id)

    if event == "SessionStart":
        with state_lock(spath):
            clear_state(spath)
        return {}

    cfg = load_config()
    if not cfg["enabled"]:
        return {"decision": "allow"} if event == "PreToolUse" else {}

    if event == "PreInvocation":
        return _handle_pre_invocation(spath)

    return _evaluate_pre_tool_use(payload, spath, cfg)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return
    print(json.dumps(evaluate_payload(payload)))


if __name__ == "__main__":
    main()
