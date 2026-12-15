#!/usr/bin/env python3
"""Antigravity CLI PreToolUse/SessionStart hook: enforce OMP TTSR rules from ~/.omp/agent/rules/*.md."""

import fnmatch
import json
import os
import re
import sys
from pathlib import Path

DEFAULT_RULES_DIR = "~/.omp/agent/rules"

AGY_TO_OMP_TOOL = {
    "run_command": "bash",
    "read_file": "read",
    "write_file": "write",
    "edit_file": "edit",
    "grep_search": "grep",
    "find_by_name": "glob",
}

SCOPE_RE = re.compile(r"^tool(?::([a-zA-Z0-9_-]+))?(?:\(([^)]+)\))?$")
VAR_LB_RE = re.compile(r"\(\?<([=!])([^()]*?)\\s\+\)")


def safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", conv_id or "default")


def state_path(conv_id: str) -> Path:
    return Path(f"/tmp/agy-ttsr-{safe_id(conv_id)}.json")


def load_config() -> dict:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    defaults = {
        "enabled": True,
        "rules_dir": DEFAULT_RULES_DIR,
        "once_per_session": True,
        "skip_rules": [],
    }
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("ttsr_gate", {})
        return {
            "enabled": bool(cfg.get("enabled", defaults["enabled"])),
            "rules_dir": str(cfg.get("rules_dir", defaults["rules_dir"])),
            "once_per_session": bool(cfg.get("once_per_session", defaults["once_per_session"])),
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
        return re.compile(pat)
    except re.error as err:
        if "fixed-width" in str(err):
            fixed = VAR_LB_RE.sub(r"(?<\1\2 )", pat)
            try:
                return re.compile(fixed)
            except re.error:
                return None
        return None


def matches_globs(path_str: str, globs: list[str]) -> bool:
    if not globs:
        return True
    if not path_str:
        return False
    base = os.path.basename(path_str)
    for g in globs:
        if fnmatch.fnmatch(path_str, g) or fnmatch.fnmatch(base, g):
            return True
    return False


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
    elif tool_name == "read_file":
        path_str = str(args.get("Path") or "")
        start = args.get("StartLine")
        end = args.get("EndLine")
        haystacks.append(path_str)
        if start is not None or end is not None:
            ranged = f"{path_str}:{start or 1}-{end or ''}"
            haystacks.append(json.dumps({"path": ranged}))
        else:
            haystacks.append(json.dumps({"path": path_str}))
    elif tool_name == "write_file":
        path_str = str(args.get("Path") or "")
        content = str(args.get("Content") or "")
        haystacks.append(content)
        haystacks.append(path_str)
        haystacks.append(json.dumps({"path": path_str, "content": content}))
    elif tool_name == "edit_file":
        path_str = str(args.get("Path") or "")
        repl = str(args.get("Replacement") or "")
        haystacks.append(repl)
        haystacks.append(path_str)
        haystacks.append(json.dumps({"path": path_str, "replacement": repl, "edits": args.get("Edits")}))
    elif tool_name == "grep_search":
        path_str = str(args.get("SearchPath") or args.get("Path") or "")
        haystacks.append(path_str)
        haystacks.append(json.dumps({"path": path_str, "pattern": args.get("Query") or ""}))

    haystacks.append(json.dumps(args))
    return haystacks, path_str


def load_fired(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return set(data) if isinstance(data, list) else set()
    except Exception:
        return set()


def save_fired(path: Path, fired: set[str]) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(sorted(fired)), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return

    event = payload.get("hookEventName", "")
    conv_id = payload.get("conversationId", "")
    spath = state_path(conv_id)

    if event == "SessionStart":
        try:
            spath.unlink()
        except FileNotFoundError:
            pass
        print(json.dumps({}))
        return

    cfg = load_config()
    if not cfg["enabled"]:
        print(json.dumps({"decision": "allow"}))
        return

    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    omp_tool = AGY_TO_OMP_TOOL.get(tool_name)
    if not omp_tool:
        print(json.dumps({"decision": "allow"}))
        return

    rules_dir = Path(os.path.expanduser(cfg["rules_dir"]))
    if not rules_dir.is_dir():
        print(json.dumps({"decision": "allow"}))
        return

    args = tool_call.get("args") or {}
    haystacks, path_str = build_haystacks(tool_name, args)
    fired = load_fired(spath) if cfg["once_per_session"] else set()
    skip = set(cfg["skip_rules"])

    for rule_file in sorted(rules_dir.glob("*.md")):
        rule_name = rule_file.stem
        if rule_name in skip or rule_name in fired:
            continue
        try:
            text = rule_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, body = parse_frontmatter(text)
        conditions = normalize_list(meta.get("condition"))
        if not conditions:
            continue
        scopes = normalize_scopes(meta.get("scope"))
        if not scopes:
            continue
        globs = normalize_list(meta.get("globs"))
        if not scope_matches(scopes, omp_tool, path_str, globs):
            continue

        matched = False
        for cond in conditions:
            rx = compile_pattern(cond)
            if rx is None:
                continue
            if any(rx.search(h) for h in haystacks):
                matched = True
                break

        if matched:
            if cfg["once_per_session"]:
                fired.add(rule_name)
                save_fired(spath, fired)
            reason = (
                f'<system-reminder reason="rule_violation" rule="{rule_name}" path="{rule_file}">\n'
                f"A user-defined TTSR rule matched this `{tool_name}` call. "
                f"Follow the rule below on your corrected call and subsequent steps.\n\n"
                f"{body}\n"
                f"</system-reminder>"
            )
            print(json.dumps({"decision": "deny", "reason": reason}))
            return

    print(json.dumps({"decision": "allow"}))


if __name__ == "__main__":
    main()
