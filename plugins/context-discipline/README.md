# context-discipline

OMP-parity guardrails, visibility, and workflow shortcuts for Antigravity CLI (`agy`):

- **`read-clamp.py`** (`PreToolUse: read_file`): clamps unbounded reads to `30` lines and explicit spans to `80` lines (configurable via `read_clamp` in `agy-guard.json`; skips binary/media files).
- **`rules/lean-reads.md`**: search first (`rg`), browse large Markdown via `mdq`, keep reads targeted.
- **`rules/interactive-choices.md` + `ask-gate.py`**: enforces ending substantive turns with clickable `ask_question` next steps (`Stop` hook) and defaults questions to multi-select (`PreToolUse`, opt out with `[single]`).
- **`skills/reuse/SKILL.md` + `reuse-freeze.py`**: `/reuse` slash command with hard tool freeze until `ask_question` resolves.
- **`ctx-guard.py`** (`PostInvocation`): one-shot wrap-up nudge when raw `total_input_tokens` crosses `alert_tokens` (default `125,000`).
- **`continue-shortcut.py`** (`PreInvocation`): maps bare `.` or `c` to OMP's auto-continue prompt.
- **`magic-keywords.py`** (`PreInvocation`): detects standalone `orchestrate` and `ultrathink` keywords outside code blocks.
- **`ttsr-tool-gate.py`** (`SessionStart` + `PreToolUse`): enforces shared OMP TTSR regex rules from `~/.omp/agent/rules/*.md` (once per rule per session).
- **`io-preview.py` + `transcript_sync.py` + `rich_stream.py` + `agy-watch.py` + `lnav-agy-io.json`** (`PostToolUse: .*`, `PreInvocation`/`PostInvocation`/`Stop`): live GUI & CLI session X-ray streaming user prompts, model thought traces (`THINK`), assistant replies, pre-execution tool calls (`CALL:*`), full commands (`$ ...`), `read_file`/`write_file` slices, `edit_file` diffs, and errors to `/tmp/agy-io/<session>.jsonl` (plus `all.jsonl` and `latest.jsonl`). Run `agy-watch --latest` to dynamically auto-follow whichever GUI or CLI session is active (`--raw` Rich Markdown/syntax/diffs, `--lnav`, `--toolong`, `--plain`, `--list`, `--fold`, `--no-thoughts`).
- **`output-clamp.py`** (`PostToolUse: .*`): universal tool-output hard cap via `overwriteResult` (default `120` lines / `12 KB`, per-tool configurable in `agy-guard.json`) with automatic full-output disk spillover to `/tmp/agy-tool-outputs/`.
- **`rtk-rewrite`** (`PreToolUse: run_command`): delegates transparently to `rtk hook antigravity` when `rtk` is installed (`brew install rtk`), degrading cleanly to allow if absent.
- **`skills/deep/SKILL.md` (`/deep`) & `skills/omfg/SKILL.md` (`/omfg`)**: Felix Rieseberg's Depth rewrite prompt and shared TTSR rule authoring into `~/.omp/agent/rules/<name>.md`.

## Recommended CLI `settings.json`

Antigravity plugins cannot bundle `settings.json` fields. Add to `~/.gemini/antigravity-cli/settings.json` for full visibility and the stacked token banner:

```json
{
  "verbosity": "high",
  "showThinking": true,
  "usageIndicators": ["context", "quota", "reset"],
  "statusLine": {
    "type": "command",
    "command": "~/.gemini/config/plugins/context-discipline/scripts/statusline.py",
    "stack_with_default": true
  }
}
```

## Config-driven auto-`/compact` (`AGY_CLI_AUTO_COMPACT_OVERRIDE`)

`agy` v1.5.15+ honors `AGY_CLI_AUTO_COMPACT_OVERRIDE` (`125K`, `150000`, `25%`, etc.) for native automatic compaction and aligns `/context` + `ctx XX%` to it. To drive it from `agy-guard.json`, add a tiny wrapper to `~/.zshrc`:

```zsh
agy() {
  if [[ -z "${AGY_CLI_AUTO_COMPACT_OVERRIDE:-}" ]]; then
    local _cfg="${AGY_GUARD_CONFIG:-$HOME/.gemini/config/agy-guard.json}"
    local _val="$(jq -r '.context.auto_compact_override // empty' "$_cfg" 2>/dev/null)"
    [[ -n "$_val" ]] && { AGY_CLI_AUTO_COMPACT_OVERRIDE="$_val" command agy "$@"; return $?; }
  fi
  command agy "$@"
}
```

## Config (`~/.gemini/config/agy-guard.json`)

```json
{
  "context": {
    "warn_tokens": 100000,
    "alert_tokens": 125000,
    "reset_tokens": 115000,
    "auto_compact_override": "125K"
  },
  "ask_gate": { "enabled": true, "force_multiselect": true },
  "continue_shortcut": { "enabled": true, "shortcuts": [".", "c"] },
  "magic_keywords": { "enabled": true, "keywords": ["orchestrate", "ultrathink"] },
  "ttsr_gate": { "enabled": true, "rules_dir": "~/.omp/agent/rules", "once_per_session": true, "skip_rules": [] },
  "read_clamp": { "enabled": true, "default_lines": 30, "max_targeted_lines": 80 },
  "io_preview": { "enabled": true, "writes": true, "reads": true, "edits": true, "tools": true, "max_write_lines": 200, "max_read_lines": 80, "max_tool_lines": 120, "skip_tools": [] },
  "agy_watch": { "default_mode": "raw", "wrap_width": 96, "wrap_kinds": ["think", "assistant", "user", "cmd", "call", "tool", "error", "read", "write", "edit"], "fold_lines": {}, "include_thoughts": true, "poll_seconds": 0.3 }
}
```
