# agy-extensions

Personal plugins and lifecycle hooks for Google Antigravity CLI (`agy`).

## Plugins

| Plugin | What it provides |
| --- | --- |
| [`plugins/context-discipline`](plugins/context-discipline/) | Read-size clamp (`read_file` 30/80 lines), `lean-reads` (`rg` + `mdq`) & `interactive-choices` rules, `/reuse` hard-freeze skill, 125k raw-token `ctx-guard`, and optional `statusline.py`. |
| [`plugins/session-reminder`](plugins/session-reminder/) | Config-driven periodic `PostInvocation` reminders via `~/.gemini/config/agy-guard.json` (default: 10m Logseq journal checkpoint). |

## Install

```bash
# From GitHub (once pushed)
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/context-discipline
agy plugin install https://github.com/ankitg12/agy-extensions/tree/main/plugins/session-reminder

# Or from a local checkout
agy plugin install ./plugins/context-discipline
agy plugin install ./plugins/session-reminder
```

## Validate

```bash
agy plugin validate ./plugins/context-discipline --strict
agy plugin validate ./plugins/session-reminder --strict
```
