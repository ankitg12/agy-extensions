# ux-ergonomics

Interactive prompts and keyboard ergonomics for Google Antigravity CLI (`agy`).

## Included

- **`ask-gate.py`** (`PreToolUse`, `PostToolUse`, `Stop`) + **`rules/interactive-choices.md`**: enforces multi-select `ask_question` pickers on substantive turns.
- **`continue-shortcut.py`** (`PreInvocation`): expands `.` / `c` into continue nudges.
- **`magic-keywords.py`** (`PreInvocation`): expands configured power keywords (`orchestrate`, `ultrathink`).
- **`skills/deep`**: rewrites tasks into deeper versions before execution.
