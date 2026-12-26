# context-discipline

Token-conscious read, output, and exploration guardrails for Antigravity CLI (`agy`):

- **`read-clamp.py`** (`PreToolUse: read_file`): clamps unbounded reads to `30` lines and explicit spans to `80` lines (configurable via `read_clamp` in `agy-guard.json`; skips binary/media files).
- **`output-clamp.py`** (`PostToolUse: .*`): universal tool-output hard cap via `overwriteResult` (default `120` lines / `12 KB`, per-tool configurable in `agy-guard.json`) with automatic full-output disk spillover to `/tmp/agy-tool-outputs/` and optional WezTerm popup for `search_web`.
- **`rtk-rewrite`** (`PreToolUse: run_command`): delegates transparently to `rtk hook antigravity` when `rtk` is installed (`brew install rtk`), degrading cleanly to allow if absent.
- **`rules/lean-reads.md`**: search first (`rg`), browse large Markdown via `mdq`, keep reads targeted.
- **`skills/reuse/SKILL.md` + `reuse-freeze.py`**: `/reuse` slash command with hard tool freeze until `ask_question` resolves.

## Companion Plugins

Other hooks that previously lived here are now split into focused sibling plugins:
- [`compaction-hooks`](../compaction-hooks/) — `post-compact.py` + `statusline.py`
- [`ttsr-rules`](../ttsr-rules/) — `ttsr-tool-gate.py` + `/omfg`
- [`io-viewer`](../io-viewer/) — `io-preview.py` + `agy-watch.py` + `agy_viewer.py`
- [`ux-ergonomics`](../ux-ergonomics/) — `ask-gate.py`, `continue-shortcut.py`, `magic-keywords.py`, `interactive-choices.md`, `/deep`
