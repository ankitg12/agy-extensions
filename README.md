# agy-extensions

Personal plugins and lifecycle hooks for Google Antigravity CLI (`agy`).

## Plugins

| Plugin | What it provides |
| --- | --- |
| [`plugins/context-discipline`](plugins/context-discipline/) | Read-size clamp (`read_file` 30/80 lines), tool output clamp (`output-clamp`), `lean-reads` (`rg` + `mdq`) rule, and `/reuse` hard-freeze skill. |
| [`plugins/compaction-hooks`](plugins/compaction-hooks/) | Standalone post-compaction recovery (`post-compact`: detects new `CHECKPOINT` `step_index` directly from `transcript.jsonl`, re-arms session hook latches, spills untruncated summary + WezTerm popup) and optional `statusline.py` telemetry. |
| [`plugins/ttsr-rules`](plugins/ttsr-rules/) | Shared Time-Traveling Stream Rules enforcement (`ttsr-tool-gate`) across OMP and `agy`, plus `/omfg` rule creation skill. |
| [`plugins/io-viewer`](plugins/io-viewer/) | Live tool/file I/O preview stream (`io-preview`) and companion WezTerm / CLI watchers (`agy_viewer`, `agy-watch`). |
| [`plugins/ux-ergonomics`](plugins/ux-ergonomics/) | Interactive multi-select choice gate (`ask-gate` + `interactive-choices` rule), quick continue shortcuts, magic keywords, and `/deep` skill. |
| [`plugins/session-reminder`](plugins/session-reminder/) | Config-driven periodic `PostInvocation` reminders via `~/.gemini/config/agy-guard.json` (default: 10m Logseq journal checkpoint). |

## Install

```bash
# From GitHub (once pushed)
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/context-discipline
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/compaction-hooks
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/ttsr-rules
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/io-viewer
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/ux-ergonomics
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/session-reminder

# Or from a local checkout
for p in context-discipline compaction-hooks ttsr-rules io-viewer ux-ergonomics session-reminder; do
  agy plugin install "./plugins/$p"
done
```

## Validate

Every plugin ships a bundled 1:1 `assets/logo.svg` and passes strict validation with zero warnings or notes:

```bash
# Validate all 6 local plugin directories
for p in context-discipline compaction-hooks ttsr-rules io-viewer ux-ergonomics session-reminder; do
  agy plugin validate "./plugins/$p" --strict
done

# Validate the entire published release catalog (downloads + verifies sha256)
agy plugin validate ./marketplace.json --strict
```

## Release packaging

```bash
python3 scripts/package_release.py --tag v0.1.0
gh release create v0.1.0 dist/*.zip --title "v0.1.0" --generate-notes
```
