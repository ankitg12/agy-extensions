# context-discipline

Token-conscious guardrails for Antigravity CLI (`agy`):

- **`read-clamp.py`** (`PreToolUse: read_file`): clamps unbounded reads to 30 lines and explicit spans to 80 lines (skips binary/media files).
- **`rules/lean-reads.md`**: search first (`rg`), browse large Markdown via `mdq`, keep reads targeted.
- **`rules/interactive-choices.md` + `ask-gate.py`**: enforces ending substantive turns with clickable `ask_question` next steps (`Stop` hook, subagent/idle/cancel-safe) and rewrites questions to multi-select by default (`PreToolUse`, opt out per question with `[single]`).
- **`skills/reuse/SKILL.md` + `reuse-freeze.py`**: `/reuse` slash command with hard tool freeze until `ask_question` resolves.
- **`ctx-guard.py`** (`PostInvocation`): one-shot wrap-up nudge when raw `total_input_tokens` crosses `alert_tokens` (default `125,000`, ignoring `agy`'s 512k-based `used_percentage`).

## Optional CLI `statusLine`

Antigravity plugins cannot bundle `settings.json` fields. To enable the companion stacked token banner (`100k` yellow warn, `125k` red alert, `🔒 REUSE-FREEZE` badge), add to `~/.gemini/antigravity-cli/settings.json`:

```json
"statusLine": {
  "type": "command",
  "command": "~/.gemini/config/plugins/context-discipline/scripts/statusline.py",
  "stack_with_default": true
}
```

## Config (`~/.gemini/config/agy-guard.json`)

```json
{
  "context": {
    "warn_tokens": 100000,
    "alert_tokens": 125000,
    "reset_tokens": 115000
  }
}
```
