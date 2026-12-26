---
trigger: always_on
---

# Interactive Choices

- End every substantive turn with `ask_question` (clickable picker) offering 2-4 composable next-step options plus a `Done / nothing else` option, so the user can select one, several, or all.
- Default every `ask_question` to `is_multi_select: true` (mechanically enforced by `ask-gate.py`). Only opt into single-choice by tagging the question text with `[single]` when options are strictly mutually exclusive.
- Whenever asking the user to choose among 2+ options or confirm multiple decisions, always use `ask_question` instead of listing choices as plain text.
- Put your recommended option first prefixed with `(Recommended)`.
- If the user picks `Done / nothing else`, reply with a brief acknowledgment and stop without asking again.
