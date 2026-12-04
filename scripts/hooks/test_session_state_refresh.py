"""Tests for session-state-refresh.py (mission-state, live quota, peer inbox, cadence, agy shim)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "session-state-refresh.py"
SHIM = Path(__file__).resolve().parents[1] / "agy_hook_shim.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("session_state_refresh", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _setup_env(monkeypatch, tmp_path: Path):
    state_dir = tmp_path / "state"
    inbox_dir = tmp_path / "inbox"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    monkeypatch.setenv("SESSION_STATE_REFRESH_DIR", str(state_dir))
    monkeypatch.setenv("AGENT_INBOX_HOME", str(inbox_dir))
    monkeypatch.setenv("CLAUDE_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("SESSION_STATE_REFRESH_EVERY", "5")
    return state_dir, inbox_dir, cache_dir


def test_session_start_emits_mission_quota_and_seats(monkeypatch, tmp_path: Path):
    _, _, cache_dir = _setup_env(monkeypatch, tmp_path)
    repo = tmp_path / "demo-repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "mission-state.md").write_text(
        "# Mission State\n- standing_auth: $10 Modal cap, execute cheap fixes directly\n- graveyard: v1-hack failed\n",
        encoding="utf-8",
    )
    now = 1_800_000_000.0
    (cache_dir / "rate-limits.tsv").write_text(
        f"2026-12-03T12:00:00+00:00\t40\t{int(now + 7200)}\t85\t{int(now + 86400)}\n",
        encoding="utf-8",
    )
    (cache_dir / "llmx-routing.json").write_text(
        json.dumps({"cli_providers": {"codex-cli": {"installed": True}, "claude-cli": {"installed": True}, "agy-cli": {"installed": True}}}),
        encoding="utf-8",
    )

    mod = _load_mod()
    out = mod.handle_payload(
        {"hook_event_name": "SessionStart", "cwd": str(repo), "session_id": "aaaa1111-xxxx"},
        now=now,
    )
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "MISSION STATE" in ctx
    assert "standing_auth: $10 Modal cap" in ctx
    assert "gpt-6.2-sol" in ctx
    assert "5h=40% (resets in 2.0h)" in ctx
    assert "7d=85% (resets in 1.0d)" in ctx


def test_periodic_refresh_and_mtime_change(monkeypatch, tmp_path: Path):
    _setup_env(monkeypatch, tmp_path)
    repo = tmp_path / "demo-repo"
    (repo / ".claude").mkdir(parents=True)
    ms = repo / ".claude" / "mission-state.md"
    ms.write_text("standing_auth: $5\n", encoding="utf-8")

    mod = _load_mod()
    base = {"hook_event_name": "UserPromptSubmit", "cwd": str(repo), "session_id": "bbbb2222-xxxx"}
    # Start emits once
    assert mod.handle_payload({**base, "hook_event_name": "SessionStart"})
    # Turns 1..4 stay silent
    for _ in range(4):
        assert mod.handle_payload(base) == {}
    # Turn 5 hits interval=5 -> refreshes
    r5 = mod.handle_payload(base)
    assert "MISSION STATE" in r5["hookSpecificOutput"]["additionalContext"]
    # Turn 6 stays silent
    assert mod.handle_payload(base) == {}
    # Mutate mission-state.md with bumped mtime -> Turn 7 emits immediately!
    ms.write_text("standing_auth: $25\n", encoding="utf-8")
    os.utime(ms, (time.time() + 10, time.time() + 10))
    r7 = mod.handle_payload(base)
    ctx7 = r7["hookSpecificOutput"]["additionalContext"]
    assert "UPDATED .claude/mission-state.md" in ctx7
    assert "standing_auth: $25" in ctx7


def test_peer_inbox_delivers_once_and_skips_self_echo(monkeypatch, tmp_path: Path):
    _setup_env(monkeypatch, tmp_path)
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    mod = _load_mod()

    # Session A starts
    assert mod.handle_payload({"hook_event_name": "SessionStart", "cwd": str(repo), "session_id": "aaaa1111"})
    # Session A posts a broadcast -> must NOT echo back to Session A
    mod.post_inbox_message(str(repo), "self broadcast", to="broadcast", sender="aaaa1111-opus")
    assert mod.handle_payload({"hook_event_name": "UserPromptSubmit", "cwd": str(repo), "session_id": "aaaa1111"}) == {}

    # Peer Session B posts a broadcast AND a direct message to aaaa1111
    mod.post_inbox_message(str(repo), "main is green at abc1234", to="broadcast", sender="cccc3333-sol")
    mod.post_inbox_message(str(repo), "check bench.py line 42", to="aaaa1111", sender="dddd4444-astra")

    r = mod.handle_payload({"hook_event_name": "UserPromptSubmit", "cwd": str(repo), "session_id": "aaaa1111"})
    ctx = r["hookSpecificOutput"]["additionalContext"]
    assert "PEER INBOX" in ctx
    assert "main is green at abc1234" in ctx
    assert "check bench.py line 42" in ctx

    # Next turn must not duplicate already-read messages
    assert mod.handle_payload({"hook_event_name": "UserPromptSubmit", "cwd": str(repo), "session_id": "aaaa1111"}) == {}

    # A second peer Session E still receives the broadcast (per-session offsets!)
    re_start = mod.handle_payload({"hook_event_name": "SessionStart", "cwd": str(repo), "session_id": "eeee5555"})
    assert "main is green at abc1234" in re_start["hookSpecificOutput"]["additionalContext"]
    assert "check bench.py line 42" not in re_start["hookSpecificOutput"]["additionalContext"]


def test_agy_hook_shim_preinvocation_injects_inbox(tmp_path: Path):
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    env = os.environ.copy()
    env["SESSION_STATE_REFRESH_DIR"] = str(tmp_path / "state")
    env["AGENT_INBOX_HOME"] = str(tmp_path / "inbox")
    env["CLAUDE_CACHE_DIR"] = str(tmp_path / "cache")
    env["AGY_HOOK_STATE_DIR"] = str(tmp_path / "shim-seen")
    (tmp_path / "cache").mkdir()

    # Post message via CLI
    subprocess.run(
        [sys.executable, str(HOOK), "--post", "Opus landed fix 9999aaa", "--to", "broadcast", "--from", "opus-1", "--cwd", str(repo)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    payload = {
        "hookEventName": "PreInvocation",
        "conversationId": "ffff6666-test",
        "cwd": str(repo),
        "lastUserInput": "what is status?",
    }
    proc = subprocess.run(
        [sys.executable, str(SHIM), "--event", "PreInvocation", "--run", f"python3 {HOOK}"],
        input=json.dumps(payload),
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    res = json.loads(proc.stdout)
    steps = res.get("injectSteps") or []
    assert len(steps) == 1
    msg = steps[0]["systemMessage"]["systemMessage"]
    assert "Opus landed fix 9999aaa" in msg
