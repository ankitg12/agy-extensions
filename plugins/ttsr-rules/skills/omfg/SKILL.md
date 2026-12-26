---
name: omfg
description: Turn recurring agent frustration into a shared Time Traveling Stream Rule (TTSR) written to ~/.omp/agent/rules/<name>.md (enforced in both OMP and agy via ttsr-tool-gate.py). Use when the user invokes /omfg or wants to convert an offending agent pattern into an immediate regex rule.
---

# OMFG — Author a Shared TTSR Rule

The user is frustrated about recurring agent behavior. Author **one** precise Time Traveling Stream Rule (TTSR) that would have caught the offending behavior earlier in this conversation, and save it to `~/.omp/agent/rules/<name>.md` so **both** OMP and `agy` (via `ttsr-tool-gate.py`) enforce it immediately.

## TTSR Format (`~/.omp/agent/rules/<name>.md`)

```markdown
---
description: "One-line summary of the rule"
condition:
  - 'precise-regex-matching-the-offending-call'
scope: "tool:bash"
---

Concise markdown guidance explaining the right behavior instead.
```

## Rules for authoring

1. **Name:** kebab-case (`<name>.md`). Check `~/.omp/agent/rules/` first so you don't duplicate an existing rule.
2. **Scope:** Keep as narrow as the complaint allows:
   - `tool:bash`, `tool:read`, `tool:write`, `tool:edit`, `tool:grep`, or `tool` (all tools).
   - File-scoped tool rules: `tool:write(*.ts)`, `tool:edit(*.py)`, or a top-level `globs:` list.
   - `text` / `thinking` (OMP stream rules; skipped by `agy`'s `PreToolUse` gate).
3. **Condition:** One or more precise regex patterns that match the **exact offending output/tool args** observed in this conversation — never broad catch-alls. Prefer Python-`re` + JS compatible regexes (avoid variable-width lookbehinds when a fixed-width pattern works).
4. **Body:** Short, concrete imperative instruction naming the exact replacement command/tool.
5. **Verify before finishing:** Test the new rule against the offending input and a clean negative case via `~/tools/agy-hooks/ttsr-tool-gate.py` so you confirm it blocks the bad call and allows normal calls.
