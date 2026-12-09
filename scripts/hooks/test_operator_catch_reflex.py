#!/usr/bin/env python3
"""Selftest / pytest suite for operator-catch-reflex.py."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).parent / "operator-catch-reflex.py"


def _run(payload: dict | str) -> str:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=raw,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"expected exit 0, got {proc.returncode}: {proc.stderr}"
    return proc.stdout.strip()


def _ctx(out: str) -> str:
    if not out:
        return ""
    obj = json.loads(out)
    assert obj["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    return obj["hookSpecificOutput"]["additionalContext"]


def test_fires_on_explicit_tags_and_operator_catches() -> None:
    positive = [
        ("#f you forgot to check the physical horizon", "explicit_tag"),
        ("please fix this #g across all harnesses", "explicit_tag"),
        ("Why didn't you find this reward inversion yourself?", "missed_finding"),
        ("Ask yourself why I had to prompt you to check 20s vs 5 min cooldowns", "missed_finding"),
        ("your harness doesn't bubble these up — fix your harness!", "harness_fix"),
        ("don't blindly agree with me, hold your ground if the math says otherwise", "stance_check"),
    ]
    for prompt, expected_tag in positive:
        c = _ctx(_run({"prompt": prompt, "cwd": ".", "session_id": "s1"}))
        assert "OPERATOR-CATCH REFLEX" in c, f"failed to fire on {prompt!r}"
        assert expected_tag in c, f"expected {expected_tag!r} in {c!r}"
        assert "primary evidence" in c and "defect class" in c


def test_silent_on_ordinary_prompts_and_false_positives() -> None:
    negative = [
        "Why is the build failing on macOS?",
        "Check the reward config and run pytest.",
        "Use color #f00 and #green for the plot legend.",
        "Can you implement #feature-123 and commit it?",
        "How far along the big new design are we?",
        "What did DoE-1 return?",
        "Let's agree on the API signature before coding.",
        "",
    ]
    for prompt in negative:
        assert _run({"prompt": prompt, "cwd": ".", "session_id": "s2"}) == "", (
            f"unexpected fire on {prompt!r}"
        )


def test_silent_on_harness_frames_and_malformed_input() -> None:
    frames = [
        "<task-notification>#f why didn't you find this</task-notification>",
        "<SYSTEM_MESSAGE>ask yourself why</SYSTEM_MESSAGE>",
        "[Request interrupted by user] #f",
    ]
    for prompt in frames:
        assert _run({"prompt": prompt, "cwd": ".", "session_id": "s3"}) == ""
    assert _run("{not json") == ""
    assert _run({}) == ""


if __name__ == "__main__":
    test_fires_on_explicit_tags_and_operator_catches()
    test_silent_on_ordinary_prompts_and_false_positives()
    test_silent_on_harness_frames_and_malformed_input()
    print("operator-catch-reflex tests: PASS")


def test_log_only_switch_silences_advisory(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("HOOK_TRIGGER_LOG", str(tmp_path / "triggers.jsonl"))
    payload = {"prompt": "#f you forgot to check the physical horizon", "cwd": ".", "session_id": "s1"}
    monkeypatch.setenv("HOOK_LOG_ONLY_FILE", str(tmp_path / "none.json"))
    assert "OPERATOR-CATCH REFLEX" in _ctx(_run(payload))
    state = tmp_path / "log-only.json"
    exp = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
    state.write_text(json.dumps({"operator-catch-reflex": exp}))
    monkeypatch.setenv("HOOK_LOG_ONLY_FILE", str(state))
    assert _run(payload) == ""
