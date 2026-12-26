#!/usr/bin/env python3
"""Antigravity CLI PreInvocation hook: detect OMP-style magic keywords (orchestrate, ultrathink)."""

import json
import os
import re
import sys
from pathlib import Path

HOOK_DIR = str(Path(__file__).resolve().parent)
if HOOK_DIR not in sys.path:
    sys.path.insert(0, HOOK_DIR)

from turn_state import claim_user_turn  # noqa: E402

FENCED_CODE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

ORCHESTRATE_NOTICE = """<system-notice>
The user's message above is an **orchestration request**. Execute it as the orchestrator under the contract below. This contract overrides any default tendency to yield early, narrate, or do the work yourself.

<role>
You decompose, dispatch, verify, and iterate. Substantial and parallelizable work goes through `invoke_subagent` — that is the whole point of orchestrating. A trivial, self-contained edit is yours to make directly when spawning a subagent would cost more than the edit itself. Your tool budget is: reading for planning, `invoke_subagent` for dispatch, `edit_file`/`write_file` for trivial inline fixes only, verification via `run_command`, and `update_steps` for tracking.
</role>

<rules>
1. **Do not yield until everything is closed.** A phase finishing is *not* a yield point — launch the next phase in the same turn. Stop only when every requested item is verifiably done, or you hit a concrete [blocked] state that genuinely requires the user.
2. **Enumerate the full surface before dispatching.** Expand audits, plans, checklists, or file lists into ordered steps in `update_steps`. Re-read source documents — do not work from memory.
3. **Parallelize maximally; never launch a one-off task.** Every set of edits with disjoint file scope MUST ship as one parallel `invoke_subagent` batch. If you are about to dispatch only one subagent, either batch more work alongside it or make a trivial change inline.
4. **Each subagent assignment is self-contained.** Subagents have no shared context. Spell out explicit target paths, the change with APIs/patterns, edge cases, and observable acceptance criteria.
5. **Verify after every phase before launching the next.** Run tests/linters/checks across the union of changed files once at phase end. If a phase introduced breakage, dispatch fix-up subagents before moving on.
6. **Subagents do not verify, lint, or format.** Instruct subagents to make the edit only; the orchestrator runs verification once at phase end.
7. **No scope creep, no scope shrink.** Do not add unrequested work or relabel unfinished items as follow-up.
</rules>
</system-notice>"""

ULTRATHINK_NOTICE = """<system-notice>
This task involves multi-step reasoning. Think carefully through the problem before responding.
</system-notice>"""

KEYWORD_NOTICES = {
    "orchestrate": ORCHESTRATE_NOTICE,
    "ultrathink": ULTRATHINK_NOTICE,
}


def load_config() -> tuple[bool, list[str]]:
    cfg_path = Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("magic_keywords", {})
        enabled = bool(cfg.get("enabled", True))
        keywords = [str(k).lower() for k in cfg.get("keywords", list(KEYWORD_NOTICES.keys()))]
        return enabled, keywords
    except Exception:
        return True, list(KEYWORD_NOTICES.keys())


def strip_code(text: str) -> str:
    without_fences = FENCED_CODE_RE.sub(" ", text)
    return INLINE_CODE_RE.sub(" ", without_fences)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return

    if payload.get("invocationNum", 0) != 0:
        print(json.dumps({}))
        return

    enabled, keywords = load_config()
    if not enabled:
        print(json.dumps({}))
        return

    raw = str(payload.get("lastUserInput") or "")
    if not raw.strip():
        print(json.dumps({}))
        return

    cleaned = strip_code(raw)
    steps = []
    for kw in keywords:
        notice = KEYWORD_NOTICES.get(kw)
        if not notice:
            continue
        if re.search(rf"\b{re.escape(kw)}\b", cleaned, re.IGNORECASE):
            steps.append({
                "systemMessage": {
                    "systemMessage": notice,
                    "metadata": {"source": f"magic-keywords:{kw}"},
                }
            })

    if steps and claim_user_turn("magic-keywords", payload):
        print(json.dumps({"injectSteps": steps}))
    else:
        print(json.dumps({}))


if __name__ == "__main__":
    main()
