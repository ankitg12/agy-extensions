---
name: reuse
description: >-
  Enter context-reuse mode: answer or propose concrete next-step options strictly
  from already-loaded warm context without doing fresh file reads, searches, or
  commands until the user chooses an option.
---

# Context-Reuse Mode

Enter **context-reuse mode**.

A `reuse-freeze` hook is active for this turn and blocks all exploration/execution tools until you present options via `ask_question` (or finish the turn).

1. **Do not call file-reading, search, web, or shell tools.** Work strictly from what is already in this conversation's context.
2. Synthesize what is already known and what is genuinely missing (if anything).
3. If the user wants a decision or next step, call `ask_question` with concise, concrete options (putting the recommended option first with `(Recommended)`). Once the user answers `ask_question`, the freeze lifts automatically and you may execute their chosen path.
4. If the user only asked a question answerable directly from warm context, answer tersely without calling tools.
