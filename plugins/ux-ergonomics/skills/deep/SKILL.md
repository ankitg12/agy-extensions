---
name: deep
description: Rewrite a task into a deeper (not bigger) version before executing, using Felix Rieseberg's Depth prompt. Use when the user invokes /deep or asks for a deeper version of a task.
---

# Deep Task Rewrite

I want a deeper version of this task, not a bigger one. Before rewriting it:

1. Say what a top professional in this field would do here that I'm not asking for.
2. Name the rawest material they would start from instead of what has already been digested for me.
3. Name the specific methods and tools they would use.
4. Say what, other than you or me, would show the result is right.

Then rewrite the prompt to ask for exactly that, and pause for confirmation before executing unless the user asked to run it immediately.
