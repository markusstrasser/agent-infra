#!/usr/bin/env python3
"""stop-overask-guard.py — Stop hook catching the cheap/reversible 'Want me to?' offer anti-pattern.

Empirically calibrated on 2 weeks of agy/Claude transcripts (2026-11-19..12-03):
agy ended 16.1% of Core-4 turns asking permission ('Want me to / Should I?'),
often on $0/read-only/local reversible steps already covered by standing
authorization — and prose parity alone failed to reduce it (13.8% -> 19.3%).

Fires at most once per turn (respects stop_hook_active / continuationActive)
ONLY when the closing sentence is a single-path permission offer on cheap,
reversible, local work AND has no destructive/outward/shared-config/A-vs-B
decision markers. Fail-open everywhere (Constitution P10).

Works natively in Claude Code Stop and in Antigravity (`agy`) via agy_hook_shim.py
(which translates `decision: block` into `{"decision": "continue", "reason": ...}`).
"""
# Gov-ID: hook:stop-overask-guard
# goal: stop agents from pausing to ask permission on cheap, reversible, already-authorized actions
# verifier: scripts/hooks/test_stop_overask_guard.py
# blast_radius: shared
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Trailing UI/swarm footers that appear after the model's real closing sentence.
_FOOTER_RE = re.compile(
    r"(?:\n+|\s+)(?:Run /swarm board[^\n]*|Waiting passively[^\n]*)\s*$",
    re.IGNORECASE,
)

# Direct offer-to-act question stems in the closing sentence.
_OFFER_RE = re.compile(
    r"\b(?:"
    r"(?:do\s+you\s+)?want\s+me\s+to|"
    r"would\s+you\s+like\s+me\s+to|"
    r"should\s+i|"
    r"shall\s+i|"
    r"want\s+to\s+(?:queue|run|launch|start|apply|add|fix|check|test|verify|draft|write|commit|kick\s+off|spin\s+up|dispatch)"
    r")\b",
    re.IGNORECASE,
)

# Concrete cues that the offered action is cheap, reversible, or local execution.
_CHEAP_REVERSIBLE_RE = re.compile(
    r"(?:"
    r"\$0\b|"
    r"<\s*\$0\.\d+|"
    r"<\s*\$1\b|"
    r"\b(?:no\s+spend|zero\s+cost|few\s+cents|cents|read-?only|local(?:ly)?|"
    r"step\s*0|probe|smoke|verif(?:y|ication)|audit|blueprint|diff|check|"
    r"fix(?:es)?|patch|append|commit|test|benchmark|lint|profile|inspect|"
    r"unleash|dispatch|queue|relay|gpt-6\.2-sol|sol\s+(?:low|med|medium|high|xhigh)|"
    r"astra\s+(?:low|med|medium|high|xhigh)|subagent|swarm)\b"
    r")",
    re.IGNORECASE,
)

# Hard exclusions: irreversible, destructive, outward-facing, global config, or high spend.
_GATE_EXCLUSION_RE = re.compile(
    r"(?:"
    r"\$[1-9]\d+(?:\.\d+)?|"  # >= $10 spend
    r"\b(?:"
    r"delet(?:e|ion|ing)|remove\s+entirely|rm\s+-rf|prune|purge|wipe|drop\s+table|"
    r"volume\s+gc|garbage\s+collect|overwrite|force[- ]push|offload|2TBPNY|"
    r"global\s+hook|settings\.json|hooks\.json|config\.toml|3\+\s+projects|"
    r"SKILL\.md|Projects/skills/|"
    r"side-?watch|daemon|new\s+hook|wave[- ]?\d+|phase[- ]?\d+|"
    r"push\s+to\s+(?:github|origin|remote)|publish|ship\s+to|deploy\s+to\s+prod|"
    r"email|send\s+to\s+reviewers|outward|external\s+contact|"
    r"buy|purchase|order\s+it|cancel\b|"
    r"lift\s+(?:both\s+)?veto(?:es)?|veto(?:es)?|constitution|goals\.md|"
    r"password|credential|secret|token\s+key|keychain|clipboard\s+key|local\s+env|"
    r"ram\s+leaks?|kill(?:ing)?\s+(?:the\s+)?(?:app|gui|process)|finder|wifiagent|mullvad|"
    r"playtest|manual\s+click"
    r")\b"
    r")",
    re.IGNORECASE,
)

# Genuine decision / multi-option tradeoff / taste / non-blocking update exclusions.
_CHOICE_EXCLUSION_RE = re.compile(
    r"\b(?:"
    r"option\s+[ab12]\b|"
    r"which\s+(?:one|direction|items?|options?|tiers?|approach|path|model|version)|"
    r"what\s+do\s+you\s+(?:prefer|want|think)|"
    r"your\s+(?:call|preference|taste|judgment|word|go-ahead)|"
    r"if\s+you\s+disagree|otherwise\s+i(?:'ll|\s+will)|"
    r"or\s+(?:wait|leave|keep|hold|skip|cancel|stay|park|defer|stop|approve|hand|"
    r"launch\s+the\s+original|spin\s+up|run\s+the\s+other|do\s+you\s+want|would\s+you\s+rather|prefer|adjust)"
    r")\b",
    re.IGNORECASE,
)


def _strip_footers(text: str) -> str:
    cleaned = text.strip()
    while True:
        nxt = _FOOTER_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            return cleaned
        cleaned = nxt


def _closing_question_block(text: str) -> str:
    """Return the final paragraph / tail where a closing offer question lives."""
    cleaned = _strip_footers(text)
    if not cleaned:
        return ""
    # Take the last ~650 chars, preferring the final paragraph if it carries the '?'.
    paras = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]
    tail_para = paras[-1] if paras else cleaned[-650:]
    if "?" in tail_para:
        return tail_para[-650:]
    return cleaned[-650:]


def _extract_last_sentence(block: str) -> str:
    """Extract the final question sentence from the closing block."""
    q_idx = block.rfind("?")
    if q_idx == -1:
        return ""
    prefix = block[: q_idx + 1]
    # Walk back to the previous sentence boundary (. ! \n) outside decimals/abbrevs.
    parts = re.split(r"(?<=[.!?\n])\s+", prefix)
    return parts[-1].strip() if parts else prefix.strip()


def _has_standing_auth_in_mission(cwd: str) -> bool:
    if not cwd:
        return False
    p = Path(cwd) / ".claude" / "mission-state.md"
    if not p.is_file():
        return False
    try:
        txt = p.read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return False
    return bool(re.search(r"standing_auth|auto[_-]?act|budget|authorized", txt, re.IGNORECASE))


def evaluate_assistant_text(text: str, *, cwd: str = "") -> tuple[bool, str]:
    """Return (should_block, matched_sentence) for a final assistant turn."""
    block = _closing_question_block(text)
    if not block or "?" not in block:
        return False, ""
    # Must end close to a question mark (allows at most one short justification sentence
    # after '?', never an early rhetorical question followed by a multi-sentence report).
    after_q = block[block.rfind("?") + 1 :].strip(" )*`_\"'")
    if len(after_q) > 120 or "\n" in after_q:
        return False, ""

    sentence = _extract_last_sentence(block)
    if not sentence or not _OFFER_RE.search(sentence):
        return False, ""

    # Safety & genuine-choice exclusions check the full closing block so context
    # right before the question (e.g. "Nothing has been deleted... Want me to?") protects it.
    if _GATE_EXCLUSION_RE.search(block):
        return False, ""
    if _CHOICE_EXCLUSION_RE.search(sentence):
        return False, ""
    # Also exclude explicit A-vs-B binary questions like "Want me to X, or Y?"
    if re.search(r",\s+or\s+", sentence, re.IGNORECASE):
        return False, ""

    if _CHEAP_REVERSIBLE_RE.search(block) or _has_standing_auth_in_mission(cwd):
        return True, sentence
    return False, ""


def _read_last_assistant_text(transcript_path: str) -> str:
    """Read the last assistant final text from an agy or Claude Code JSONL transcript."""
    if not transcript_path:
        return ""
    p = Path(transcript_path)
    # In agy, transcript.jsonl may truncate long PLANNER_RESPONSE.content; prefer
    # sibling transcript_full.jsonl when present.
    full = p.parent / "transcript_full.jsonl"
    target = full if full.is_file() else p
    if not target.is_file():
        return ""

    # Read from the tail (up to last 256 KB) for O(1) latency on huge sessions.
    try:
        size = target.stat().st_size
        with target.open("rb") as fh:
            if size > 262_144:
                fh.seek(size - 262_144)
                fh.readline()  # discard partial first line
            raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""

    for line in reversed(raw_lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        # Antigravity (agy) transcript schema
        if obj.get("type") == "PLANNER_RESPONSE":
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                return content
            continue
        # Stop walking past the latest user input in agy
        if obj.get("type") == "USER_INPUT":
            break
        # Claude Code transcript schema
        if obj.get("type") == "assistant":
            msg = obj.get("message") or {}
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content
            if isinstance(content, list):
                texts = [
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                ]
                if texts:
                    return "\n".join(texts)
        if obj.get("type") == "user":
            break
    return ""


LOG_ONLY_NAME = "stop-overask-guard"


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


def _log_trigger(matched_sentence: str) -> None:
    helper = Path.home() / "Projects" / "skills" / "hooks" / "hook-trigger-log.sh"
    if not helper.is_file():
        return
    try:
        subprocess.run(
            [str(helper), "stop-overask-guard", "block", matched_sentence[:120]],
            timeout=1.0,
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def build_reason(matched_sentence: str) -> str:
    return (
        "OVER-ASK GUARD: Your closing question asks permission for a cheap/reversible "
        f"action ({matched_sentence[:160]}). Per standing authorization "
        "(engineering.md: an obvious, cheap, no-downside fix or riskless probe is never "
        "an offer), execute it directly now and report the result. Only stop to ask if "
        "there is an unstated irreversible risk, spend >=$10, or genuine taste tradeoff — "
        "in which case state that exact tradeoff plainly."
    )


def handle_payload(env: dict[str, Any]) -> dict[str, Any]:
    if env.get("stop_hook_active"):
        return {}
    stop_reason = str(env.get("stop_reason") or "")
    if stop_reason and stop_reason != "NO_TOOL_CALL":
        return {}
    cwd = str(env.get("cwd") or "")
    if cwd and (Path(cwd) / ".claude" / "overask-guard-off").exists():
        return {}

    transcript = str(env.get("transcript_path") or "")
    last_text = str(env.get("last_assistant_text") or "") or _read_last_assistant_text(transcript)
    if not last_text:
        return {}

    should_block, sentence = evaluate_assistant_text(last_text, cwd=cwd)
    if not should_block:
        return {}

    if _suppressed(sentence):
        return {}
    _log_trigger(sentence)
    return {"decision": "block", "reason": build_reason(sentence)}


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        env = json.loads(raw)
        if not isinstance(env, dict):
            return 0
        out = handle_payload(env)
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 — fail-open boundary
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
