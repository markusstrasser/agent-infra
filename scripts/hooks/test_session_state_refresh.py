"""Tests for session-state-refresh.py (mission-state, seats, peer inbox, cadence, agy shim)."""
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


def test_session_start_emits_mission_and_seats_without_quota_meter(monkeypatch, tmp_path: Path):
    _, _, cache_dir = _setup_env(monkeypatch, tmp_path)
    repo = tmp_path / "demo-repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "mission-state.md").write_text(
        "# Mission State\n- standing_auth: $10 Modal cap, execute cheap fixes directly\n- graveyard: v1-hack failed\n",
        encoding="utf-8",
    )
    now = 1_800_000_000.0
    # Positive control: even when rate-limits.tsv shows heavy burn, quota meters must stay out of agent context.
    (cache_dir / "rate-limits.tsv").write_text(
        f"2026-12-03T12:00:00+00:00\t90\t{int(now + 7200)}\t95\t{int(now + 86400)}\n",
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
    assert "RUNTIME SEATS:" in ctx
    assert "gpt-6.2-sol" in ctx
    assert "QUOTA" not in ctx
    assert "Claude sub meter" not in ctx
    assert "5h=90%" not in ctx
    assert "7d=95%" not in ctx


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


def test_peer_inbox_drops_stale_broadcasts_and_shows_date(monkeypatch, tmp_path: Path):
    _, inbox_dir, _ = _setup_env(monkeypatch, tmp_path)
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    mod = _load_mod()
    bcast = inbox_dir / "demo-repo" / "broadcast.jsonl"
    bcast.parent.mkdir(parents=True)
    # One 48h-old broadcast (stale) and one 1h-old broadcast (fresh)
    rows = [
        {"ts": "2026-12-04T08:15:00Z", "from": "old-peer", "to": "broadcast", "message": "stale P0 landed"},
        {"ts": "2026-12-06T09:30:00Z", "from": "new-peer", "to": "broadcast", "message": "fresh fix landed"},
    ]
    bcast.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    now = 1_796_553_000.0  # 2026-12-06T10:30:00Z
    out = mod.handle_payload(
        {"hook_event_name": "SessionStart", "cwd": str(repo), "session_id": "fresh999"},
        now=now,
    )
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "stale P0 landed" not in ctx
    assert "fresh fix landed" in ctx
    assert "[12-06 09:30 from new-peer]" in ctx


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


def test_mission_state_char_truncation_preserves_graveyard_and_next_priorities(monkeypatch, tmp_path: Path):
    """Positive control for the 19-line / >2200-char arena bug that silently clipped Graveyard."""
    _setup_env(monkeypatch, tmp_path)
    repo = tmp_path / "arena"
    (repo / ".claude").mkdir(parents=True)
    # 15 lines total (well under 40 lines), >3200 bytes (over 2200 chars).
    verbose_bullets = "\n".join(
        f"- **Verbose Candidate {i}:** " + ("metric=0.95 detail " * 14) for i in range(1, 10)
    )
    content = (
        "# Arena Mission State\n\n"
        "- **HEAD:** `33eb9632`\n"
        "- **Modal Budget:** `$46.71 / $50.00` (`$3.29` unspent)\n"
        f"{verbose_bullets}\n"
        "- **Next Priorities (within `$3.29` remaining cap):**\n"
        "  1. **Phase 0:** Virgin eval >=1M roots.\n"
        "  2. **Phase 1:** Blinded Mac playtest.\n"
        "- **Graveyard:** `Twice` CRN; `--cuda-graph`; `SP3O`; naive BC Rogue.\n"
    )
    raw_bytes = len(content.encode("utf-8"))
    assert len(content.splitlines()) < 40
    assert raw_bytes > 2200
    (repo / ".claude" / "mission-state.md").write_text(content, encoding="utf-8")

    mod = _load_mod()
    out = mod.handle_payload(
        {"hook_event_name": "SessionStart", "cwd": str(repo), "session_id": "trunc1111"}
    )
    ctx = out["hookSpecificOutput"]["additionalContext"]
    # Must preserve head + Next Priorities + Graveyard, and report exact byte count + char/line cap.
    assert "# Arena Mission State" in ctx
    assert "Modal Budget" in ctx
    assert "Next Priorities" in ctx
    assert "Virgin eval >=1M roots." in ctx
    assert "Graveyard:" in ctx
    assert "--cuda-graph" in ctx
    assert "<=2200 chars / <=40 lines" in ctx
    assert f"{raw_bytes} bytes" in ctx
    # Extract mission section alone and verify it respects MISSION_MAX_CHARS.
    mission_part = ctx.split("\n\nRUNTIME SEATS")[0].split("MISSION STATE (.claude/mission-state.md):\n", 1)[1]
    assert len(mission_part) <= mod.MISSION_MAX_CHARS


def test_mission_state_line_truncation_preserves_heading_graveyard(monkeypatch, tmp_path: Path):
    """Positive control: >45 short lines still preserves a trailing ## Graveyard section."""
    _setup_env(monkeypatch, tmp_path)
    repo = tmp_path / "proj"
    (repo / ".claude").mkdir(parents=True)
    body = "\n".join(f"- status line {i}" for i in range(1, 55))
    content = (
        "# Proj Mission State\n"
        f"{body}\n"
        "## Graveyard\n"
        "- NEVER retry broken-v1\n"
    )
    (repo / ".claude" / "mission-state.md").write_text(content, encoding="utf-8")

    mod = _load_mod()
    out = mod.handle_payload(
        {"hook_event_name": "PostCompact", "cwd": str(repo), "session_id": "trunc2222"}
    )
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "## Graveyard" in ctx
    assert "NEVER retry broken-v1" in ctx
    assert "<=2200 chars / <=40 lines" in ctx
    assert f"{len(content.encode('utf-8'))} bytes" in ctx


def test_stop_and_clear_stop_cli_helpers(tmp_path: Path):
    repo = tmp_path / "arena"
    repo.mkdir()
    stop_dir = tmp_path / "STOP"
    env = os.environ.copy()
    env["AGENT_STOP_DIR"] = str(stop_dir)

    # Session-targeted STOP file
    p1 = subprocess.run(
        [sys.executable, str(HOOK), "--stop", "f4d10691", "Halt: dirtying main", "--from", "coord"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    f_sid = stop_dir / "f4d10691"
    assert f_sid.is_file(), p1.stdout
    txt = f_sid.read_text(encoding="utf-8")
    assert "Halt: dirtying main" in txt
    assert "from coord" in txt

    # Project-targeted STOP file (--stop project ...)
    subprocess.run(
        [sys.executable, str(HOOK), "--stop", "project", "Freeze repo", "--cwd", str(repo)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    f_proj = stop_dir / "arena"
    assert f_proj.is_file()
    assert "Freeze repo" in f_proj.read_text(encoding="utf-8")

    # --clear-stop removes target cleanly
    p_clr = subprocess.run(
        [sys.executable, str(HOOK), "--clear-stop", "f4d10691"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert not f_sid.exists()
    assert "cleared" in p_clr.stdout
