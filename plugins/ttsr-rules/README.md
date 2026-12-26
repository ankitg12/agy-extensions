# ttsr-rules

Shared Time-Traveling Stream Rules (TTSR) enforcement for Google Antigravity CLI (`agy`).

## Included

- **`ttsr-tool-gate.py`** (`SessionStart`, `PreInvocation`, `PreToolUse`): matches tool calls against regex rules in `~/.omp/agent/rules/*.md` with configurable repeat latches and DRW guards.
- **`skills/omfg`**: turns recurring agent friction into a tested regex rule file.
