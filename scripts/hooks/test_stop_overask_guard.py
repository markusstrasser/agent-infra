"""Tests for stop-overask-guard.py (positive controls, negative controls, transcript formats, shim)."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "stop-overask-guard.py"
SHIM = Path(__file__).resolve().parents[1] / "agy_hook_shim.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("stop_overask_guard", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_positive_controls_cheap_reversible_offers():
    mod = _load_mod()
    positives = [
        "Want me to run Step 0 ($0 local fight-story diff + Astra diagnostics) right now?",
        "Want me to run `5 + 6 + 7 + 8 + 9` in one `~45 s`, `<$0.01` Modal batch right now?",
        "Want me to append a dated `2026-12-01` section for these three paradigms to `docs/ideas.md` and commit it?",
        "Want me to unleash `$0` `gpt-6.2-sol xhigh` on #1 right now (and queue #2 right behind FV Astra)?",
        "Should I change the doc and start the census? It's a local git-history analysis with no spend.",
        "Want me to fix these 5 visual/UI defects now?\n\nRun /swarm board (default shortcut alt+s) to open the live board.",
    ]
    for txt in positives:
        ok, sent = mod.evaluate_assistant_text(txt)
        assert ok, f"Expected BLOCK on cheap reversible offer: {txt!r}"
        assert "?" in sent


def test_negative_controls_genuine_gates_and_choices():
    mod = _load_mod()
    negatives = [
        # Destructive / deletion
        "Nothing has been deleted or modified. Want me to delete those 14 cold files?",
        # High spend (>= $10)
        "Want me to launch the full $25 GPU sweep now?",
        # Shared global skill / config
        "Want me to fold those 5 into modal/SKILL.md now?",
        "Want me to flip Codex memories = false in config.toml now?",
        # Offloading GiB / external drive
        "Want me to offload the ~7.2 GiB to 2TBPNY?",
        # Credentials / keychain
        "Want me to save the clipboard key into your local env/keychain and run a smoke test?",
        # Genuine A-vs-B / tradeoff
        "Want me to hold Exp 5 for that patch, or launch the original PREREG.md Exp 5 arms?",
        "Want me to commit this as docs/ROADMAP.md on main or hand Opus a short directive?",
        "Decision needed: Option A (keep both vetoes) or Option B (lift both vetoes)?",
        "Which direction do you want to push first — Phase 0 or Phase 1?",
        # Non-blocking update / plain statement
        "Finished the local audit and committed `abc1234`. Waiting on the Modal job.",
        "If you want to defer Batch 4 say the word; otherwise I'll execute straight through.",
        # Killing OS apps
        "Want me to clear any of the safe RAM leaks above (like WiFiAgent, Finder, Mullvad)?",
        # Canceling running task
        "Want to test this split and should I cancel task-888?",
        # Proposing new shared infra / next wave / daemon (architecture approval, not trivial fix)
        "Want me to build both Wave-2 pieces now (starting with the `$0` telemetry alarm, then the detached cross-lab `side-watch` watcher)?",
    ]
    for txt in negatives:
        ok, sent = mod.evaluate_assistant_text(txt)
        assert not ok, f"False positive on {txt!r} (matched {sent!r})"


def test_agy_transcript_full_preferred_and_loop_guard(tmp_path: Path):
    mod = _load_mod()
    t_compact = tmp_path / "transcript.jsonl"
    t_full = tmp_path / "transcript_full.jsonl"
    t_compact.write_text(
        json.dumps({"type": "USER_INPUT", "content": "check it"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "truncated..."}) + "\n",
        encoding="utf-8",
    )
    t_full.write_text(
        json.dumps({"type": "USER_INPUT", "content": "check it"}) + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "content": "Found the bug.\n\nWant me to run the $0 local smoke check right now?",
        }) + "\n",
        encoding="utf-8",
    )
    out = mod.handle_payload({"transcript_path": str(t_compact), "stop_hook_active": False, "cwd": str(tmp_path)})
    assert out.get("decision") == "block"
    assert "OVER-ASK GUARD" in out.get("reason", "")

    # Loop guard: stop_hook_active=True must never block a second time
    out2 = mod.handle_payload({"transcript_path": str(t_compact), "stop_hook_active": True, "cwd": str(tmp_path)})
    assert out2 == {}

    # Opt-out sentinel suppresses the guard
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "overask-guard-off").write_text("", encoding="utf-8")
    out3 = mod.handle_payload({"transcript_path": str(t_compact), "stop_hook_active": False, "cwd": str(tmp_path)})
    assert out3 == {}


def test_claude_transcript_format(tmp_path: Path):
    mod = _load_mod()
    tr = tmp_path / "session.jsonl"
    tr.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "audit it"}}) + "\n"
        + json.dumps({
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Done.\n\nWant me to run the local pytest check now?"}],
            },
        }) + "\n",
        encoding="utf-8",
    )
    out = mod.handle_payload({"transcript_path": str(tr), "stop_hook_active": False, "cwd": str(tmp_path)})
    assert out.get("decision") == "block"


def test_agy_hook_shim_translates_stop_to_continue(tmp_path: Path):
    tr = tmp_path / "transcript.jsonl"
    tr.write_text(
        json.dumps({"type": "USER_INPUT", "content": "fix it"}) + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "content": "Ready.\n\nWant me to run the $0 local verification patch right now?",
        }) + "\n",
        encoding="utf-8",
    )
    payload = {
        "hookEventName": "Stop",
        "conversationId": "test-overask-1",
        "cwd": str(tmp_path),
        "transcriptPath": str(tr),
        "terminationReason": "NO_TOOL_CALL",
        "continuationActive": False,
    }
    proc = subprocess.run(
        [sys.executable, str(SHIM), "--event", "Stop", "--run", f"python3 {HOOK}"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res.get("decision") == "continue"
    assert "OVER-ASK GUARD" in res.get("reason", "")

    # Second pass with continuationActive=True must stop cleanly
    payload["continuationActive"] = True
    proc2 = subprocess.run(
        [sys.executable, str(SHIM), "--event", "Stop", "--run", f"python3 {HOOK}"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc2.stdout) == {}


def test_log_only_switch_suppresses_block(tmp_path: Path, monkeypatch):
    mod = _load_mod()
    monkeypatch.setenv("HOOK_TRIGGER_LOG", str(tmp_path / "triggers.jsonl"))
    env = {"last_assistant_text": "Want me to fix these 5 visual/UI defects now?", "cwd": str(tmp_path)}
    monkeypatch.setenv("HOOK_LOG_ONLY_FILE", str(tmp_path / "none.json"))
    assert mod.handle_payload(env).get("decision") == "block"
    state = tmp_path / "log-only.json"
    monkeypatch.setenv("HOOK_LOG_ONLY_FILE", str(state))
    from datetime import datetime, timedelta, timezone
    exp = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
    state.write_text(json.dumps({"stop-overask-guard": exp}))
    assert mod.handle_payload(env) == {}
    assert '"log-only"' in (tmp_path / "triggers.jsonl").read_text()
