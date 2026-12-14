# session-reminder

Config-driven periodic `PostInvocation` reminders for Antigravity CLI (`agy`).

By default, injects a 10-minute checkpoint reminding the agent to append a 1-line Logseq journal entry for meaningful work done since the last log.

## Config (`~/.gemini/config/agy-guard.json`)

```json
{
  "reminders": [
    {
      "name": "lsq-log",
      "interval_minutes": 10,
      "message": "10m checkpoint: append a concise 1-line Logseq journal entry for meaningful work since the last log."
    }
  ]
}
```

Set `"reminders": []` to disable.
