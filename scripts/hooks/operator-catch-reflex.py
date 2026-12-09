#!/usr/bin/env python3
"""operator-catch-reflex.py — high-precision UserPromptSubmit / PreInvocation reflex.

Fires ONLY on explicit feedback/governance tags (`#f`, `#g`) or high-precision
operator-catch / epistemic-stance triggers ("why didn't you find", "why did I
have to prompt", "ask yourself why", "fix your harness", "hold your ground").

Deliberately avoids vague semantic "pushback" regexes (a prior depth-nudge
classifier hit 67% false positives; see gov_intake.py). Advisory only, fail-open,
stdlib-only, zero-LLM.

Works directly as a Claude Code / Codex UserPromptSubmit hook, and in Antigravity
(`agy`) via `agy_hook_shim.py` on `PreInvocation` (deduped once per user prompt).
"""
# Gov-ID: hook:operator-catch-reflex
# goal: enforce self-inspection of missed defects and evidence-based stance
#       changes on explicit operator catches without noisy false positives
# verifier: scripts/hooks/test_operator_catch_reflex.py
# blast_radius: shared
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

_TAG_RE = re.compile(r"(?:^|\s)#[fg](?:\s|$|[,.:;!?])", re.IGNORECASE)

# High-precision operator-catch and epistemic-pushback phrases.
# Keep narrow so ordinary questions ("why is the build failing?") never fire.
_CATCH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "missed_finding",
        re.compile(
            r"\b(?:"
            r"why\s+did(?:n['’]?t|\s+not)\s+you\s+(?:find|catch|check|notice|see|flag|surface)|"
            r"why\s+(?:did\s+)?i\s+ha(?:ve|d)\s+to\s+(?:prompt|tell|remind|catch|ask)\s+you|"
            r"ask\s+yourself\s+why|"
            r"how\s+(?:did|could)\s+you\s+miss"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "harness_fix",
        re.compile(
            r"\b(?:"
            r"fix\s+(?:your|the)\s+harness|"
            r"update\s+(?:your|the)\s+harness|"
            r"your\s+harness\s+(?:doesn['’]?t|did(?:n['’]?t|\s+not)|failed)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "stance_check",
        re.compile(
            r"\b(?:"
            r"don['’]?t\s+(?:blindly\s+|just\s+)?agree|"
            r"hold\s+your\s+ground|"
            r"honest\s+change\s+of\s+stance|"
            r"are\s+you\s+(?:just\s+)?agreeing"
            r")\b",
            re.IGNORECASE,
        ),
    ),
]

_HARNESS_PREFIXES = (
    "<task-notification>",
    "<system_message>",
    "[request interrupted",
)

_AUTHORSHIP = Path(__file__).resolve().parents[2] / "src" / "agentlogs" / "authorship.py"


def _is_harness_frame(prompt: str) -> bool:
    low = prompt.lstrip().lower()
    if any(low.startswith(p) for p in _HARNESS_PREFIXES):
        return True
    try:
        spec = importlib.util.spec_from_file_location("agentlogs_authorship", _AUTHORSHIP)
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return bool(module.is_claude_harness_text(prompt))
    except Exception:  # noqa: BLE001 — optional authorship helper, fail-open
        return False
    return False


def match_triggers(prompt: str) -> list[str]:
    text = prompt.strip()
    if not text or _is_harness_frame(text):
        return []
    hits: list[str] = []
    if _TAG_RE.search(text):
        hits.append("explicit_tag")
    for name, pat in _CATCH_PATTERNS:
        if pat.search(text):
            hits.append(name)
    return hits


def build_advisory(triggers: list[str]) -> str:
    joined = ", ".join(triggers)
    return (
        f"OPERATOR-CATCH REFLEX ({joined}):\n"
        "1. Honest stance (no sycophancy): inspect primary evidence before changing your stance "
        "or holding ground. Shift only on concrete evidence (cite the file/command/source), never "
        "on conviction alone; if evidence still supports your prior view, state it plainly and hold ground.\n"
        "2. Self-inspect before patching: if the operator surfaced a surprise or miss you should have "
        "caught yourself, state why you missed it (wrong units/abstraction, unprobed assumption, or "
        "missing check), name the defect class, and land or propose the boundary check that catches "
        "that class automatically."
    )


LOG_ONLY_NAME = "operator-catch-reflex"


def _suppressed(detail: str) -> bool:
    """Operator log-only switch (skills hooks/hook_log_only.py). Any failure -> False."""
    try:
        import importlib.util as _ilu

        path = Path.home() / "Projects" / "skills" / "hooks" / "hook_log_only.py"
        spec = _ilu.spec_from_file_location("hook_log_only", path)
        if not spec or not spec.loader:
            return False
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return bool(mod.suppress(LOG_ONLY_NAME, detail))
    except Exception:  # noqa: BLE001 — fail open: the hook acts normally
        return False


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        env = json.loads(raw)
        if not isinstance(env, dict):
            return 0
        prompt = str(env.get("prompt") or env.get("user_message") or "").strip()
        if not prompt:
            return 0
        triggers = match_triggers(prompt)
        if not triggers:
            return 0
        if _suppressed(",".join(triggers)):
            return 0
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": build_advisory(triggers),
                    }
                }
            )
        )
    except Exception:  # noqa: BLE001 — fail-open boundary
        # Fail open: never block a prompt.
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
