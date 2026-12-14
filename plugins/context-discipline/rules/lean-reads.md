---
trigger: always_on
description: Keep file reads small and targeted to preserve context window.
---

# Lean Reads

- Never dump entire files into context. Search first (`rg`) to locate exact line ranges before reading.
- For large Markdown files, list headings (`grep '^#' file.md`) and pull sections with `mdq --wrap-width 100 '# /Heading A|Heading B/' file.md` instead of reading full docs.
- Keep `read_file` calls to <=30 lines by default; unbounded reads are automatically clamped to 30 lines by a `PreToolUse` hook (and explicit spans are capped at 80 lines).
- Follow up with targeted `StartLine`/`EndLine` ranges only for the lines you actually need.
- Always use `edit_file` (not `write_file` with `Overwrite: true`) when modifying existing files so `agy` renders inline diffs.
