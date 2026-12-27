# compaction-hooks

Post-compaction recovery and statusline telemetry for Google Antigravity CLI (`agy`).

## Included

- **`post-compact.py`** (`PostInvocation`): works standalone by detecting new `type == "CHECKPOINT"` `step_index` entries directly from `transcript.jsonl` (enriched by optional `/tmp/agy-ctx-<conv>.json` token telemetry when present), resets once-per-session hook latches (`ttsr-tool-gate`, `ask-gate`, `reuse-freeze`), writes the latest untruncated `CHECKPOINT` summary from `transcript_full.jsonl` to `/tmp/agy-tool-outputs/`, optionally displays it in a WezTerm viewer pane, and injects a concise `Compacted:` banner.
- **`statusline.py`** (optional `statusLine` command): writes `/tmp/agy-ctx-<conv>.json` telemetry on every refresh and renders `🔒 REUSE-FREEZE` when armed. The `⚡ CTX` badge is hidden by default whenever `context.auto_compact_override` is set or `context.statusline_badge` is `false`.

## Recommended CLI `settings.json`

```json
{
  "usageIndicators": ["context", "quota", "reset"],
  "statusLine": {
    "type": "command",
    "command": "~/.gemini/config/plugins/compaction-hooks/scripts/statusline.py",
    "stack_with_default": true
  }
}
```

## Config-driven auto-`/compact` (`AGY_CLI_AUTO_COMPACT_OVERRIDE`)

`agy` v1.5.15+ honors `AGY_CLI_AUTO_COMPACT_OVERRIDE` (`125K`, `150000`, `25%`, etc.) for native automatic compaction and aligns `/context` + `ctx XX%` to it. Drive it from `~/.gemini/config/agy-guard.json`:

```json
{
  "context": {
    "auto_compact_override": "125K",
    "statusline_badge": false
  }
}
```
