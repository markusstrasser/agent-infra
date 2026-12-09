"""Tests for transcript-telemetry-alarm.py (slow tools, flaky outputs, grind bursts, incremental cursor)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "transcript-telemetry-alarm.py"


def _load_mod():
    import os
    os.environ["TRANSCRIPT_TELEMETRY_NO_WATCH"] = "1"
    spec = importlib.util.spec_from_file_location("transcript_telemetry_alarm", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")


def test_slow_local_harness_bg_task_triggers_once_and_excludes_llmx(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "transcript.jsonl"
    now = 1_800_000_000.0

    # Intentional long llmx run (400s) -> must NOT alarm
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:00:00Z",
        "content": "Tool is running as a background task with task id: s1/task-1 Task Description: llmx chat -m gpt-6.2-astra 'audit repo'",
    })
    _append(tr, {
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-12-03T10:06:40Z",
        "content": '[Message] timestamp=2026-12-03T10:06:40Z sender=s1/task-1 content=Task id "s1/task-1" finished with result:\nCommand exited with code 0.',
    })
    assert mod.handle_payload({"conversationId": "s1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}

    # Slow local pytest (240s >= 180s) -> MUST alarm
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:10:00Z",
        "content": "Tool is running as a background task with task id: s1/task-2 Task Description: uv run pytest -q tools/",
    })
    _append(tr, {
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-12-03T10:14:00Z",
        "content": '[Message] timestamp=2026-12-03T10:14:00Z sender=s1/task-2 content=Task id "s1/task-2" finished with result:\nCommand exited with code 0.',
    })
    out = mod.handle_payload({"conversationId": "s1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now)
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "HARNESS SPEED ALARM (pytest, 4.0 min" in msg

    # Re-reading same file with no new lines -> silent (incremental cursor)
    assert mod.handle_payload({"conversationId": "s1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 5) == {}


def test_slow_repeat_120s_triggers_on_second_run(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "transcript.jsonl"
    now = 1_800_000_000.0

    # First 130s cargo run -> below 180s once-threshold, stays quiet
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:00:00Z",
        "content": "Tool is running as a background task with task id: s2/task-1 Task Description: cargo test --workspace",
    })
    _append(tr, {
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-12-03T10:02:10Z",
        "content": '[Message] timestamp=2026-12-03T10:02:10Z sender=s2/task-1 content=Task id "s2/task-1" finished with result:\nCommand exited with code 0.',
    })
    assert mod.handle_payload({"conversationId": "s2", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}

    # Second 130s cargo run -> triggers repeat alarm
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:05:00Z",
        "content": "Tool is running as a background task with task id: s2/task-2 Task Description: cargo test --workspace",
    })
    _append(tr, {
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-12-03T10:07:10Z",
        "content": '[Message] timestamp=2026-12-03T10:07:10Z sender=s2/task-2 content=Task id "s2/task-2" finished with result:\nCommand exited with code 0.',
    })
    out = mod.handle_payload({"conversationId": "s2", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 300)
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "HARNESS SPEED ALARM (cargo, 2.2 min, count=2)" in msg


def test_flaky_alarm_fires_on_real_run_and_skips_rg_source_views(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "transcript.jsonl"
    now = 1_800_000_000.0

    # Reading source file mentioning 'did not reproduce' via rg -> must NOT alarm
    _append(tr, {
        "type": "PLANNER_RESPONSE",
        "created_at": "2026-12-03T10:00:00Z",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "rg 'did not reproduce' scripts/foo.py"}}],
    })
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:00:01Z",
        "content": "Command exited with code 0.\nscripts/foo.py:12: did not reproduce",
    })
    assert mod.handle_payload({"conversationId": "s3", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}

    # Real ratchet run printing 'batch requeued' -> MUST alarm once
    _append(tr, {
        "type": "PLANNER_RESPONSE",
        "created_at": "2026-12-03T10:01:00Z",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "uv run python3 tools/ratchet/ratchet.py land"}}],
    })
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:01:05Z",
        "content": "Command exited with code 1.\n[DEGRADED] workspace failure did not reproduce; batch requeued",
    })
    out = mod.handle_payload({"conversationId": "s3", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 60)
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "HARNESS DEFECT ALARM" in msg
    assert "batch requeued" in msg

    # Self-echo line from an earlier alarm must never re-fire
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:02:00Z",
        "content": 'Command exited with code 0.\nHARNESS DEFECT ALARM: "batch requeued"',
    })
    assert mod.handle_payload({"conversationId": "s3", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 120) == {}


def test_error_streak_and_grind_burst_alarms_and_resets(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "transcript.jsonl"
    now = 1_800_000_000.0

    # 3 consecutive failures -> triggers ZOOM-OUT ALARM
    for i in range(3):
        _append(tr, {
            "type": "GENERIC",
            "created_at": f"2026-12-03T10:00:0{i}Z",
            "content": "Command exited with code 1.\nerror",
        })
    out = mod.handle_payload({"conversationId": "s4", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now)
    assert "3 consecutive command failures" in out["injectSteps"][0]["systemMessage"]["systemMessage"]

    # 25 tool calls without commit -> triggers grind alarm
    for i in range(25):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-03T10:05:00Z",
            "tool_calls": [{"name": "read_file", "args": {"Path": f"/tmp/f{i}.py"}}],
        })
    out2 = mod.handle_payload({"conversationId": "s4", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 300)
    assert "25 tool calls without a commit" in out2["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_claude_dialect_slow_bash_alarm(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "claude.jsonl"
    now = 1_800_000_000.0

    _append(tr, {
        "type": "assistant",
        "timestamp": "2026-12-03T10:00:00Z",
        "message": {"content": [{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "uv run pytest -q tests/"}}]},
    })
    _append(tr, {
        "type": "user",
        "timestamp": "2026-12-03T10:04:00Z",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "10 passed"}]},
    })
    out = mod.handle_payload(
        {"hook_event_name": "PostToolUse", "session_id": "c1", "transcript_path": str(tr), "cwd": str(tmp_path)},
        dialect="claude",
        now=now,
    )
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "HARNESS SPEED ALARM (pytest, 4.0 min" in ctx


def test_mid_session_attach_suppresses_stale_history_alarms(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "large.jsonl"
    now = 1_800_000_000.0
    # Write >16KB of prior history containing 30 tool calls before hook first attaches
    for i in range(30):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-03T09:00:00Z",
            "content": "x" * 700,
            "tool_calls": [{"name": "read_file", "args": {"Path": f"/tmp/f{i}.py"}}],
        })
    assert tr.stat().st_size > 16_384
    # First attach must seed offset silently and NOT alarm on stale pre-attach history
    assert mod.handle_payload({"conversationId": "mid1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}
    # Subsequent fresh 3-error streak after attach MUST alarm
    for i in range(3):
        _append(tr, {
            "type": "GENERIC",
            "created_at": f"2026-12-03T10:00:0{i}Z",
            "content": "Command exited with code 1.\nfail",
        })
    out = mod.handle_payload({"conversationId": "mid1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 10)
    assert "3 consecutive command failures" in out["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_cli_err_streak_mentions_help_hint_with_quoted_agy_cmdline(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "cli_quoted.jsonl"
    now = 1_800_000_000.0

    # Benign git diff --quiet exit 1 x3 must NOT trigger ZOOM-OUT ALARM
    for i in range(3):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "created_at": f"2026-12-03T10:00:0{i}Z",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("git diff --quiet HEAD")}}],
        })
        _append(tr, {
            "type": "GENERIC",
            "created_at": f"2026-12-03T10:00:0{i}Z",
            "content": "Command exited with code 1.\n",
        })
    assert mod.handle_payload({"conversationId": "q1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}

    # 3 real land.py failures with JSON-quoted CommandLine + long truncated header -> triggers with --help hint
    long_prefix = "Created At: x\n" + ("path " * 80) + "\nCommand exited with code 2.\nunrecognized arg"
    for i in range(3):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "created_at": f"2026-12-03T10:01:0{i}Z",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(f"uv run python3 tools/land.py --bad-{i}")}}],
        })
        _append(tr, {
            "type": "GENERIC",
            "created_at": f"2026-12-03T10:01:0{i}Z",
            "content": long_prefix,
        })
    out = mod.handle_payload({"conversationId": "q1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 60)
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "3 consecutive command failures" in msg
    assert "land.py --help" in msg


def test_read_file_generic_outputs_do_not_trigger_error_streak_or_fake_bg_start(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    tr = tmp_path / "read_only.jsonl"
    now = 1_800_000_000.0

    for i in range(3):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "created_at": f"2026-12-03T10:00:0{i}Z",
            "tool_calls": [{"name": "read_file", "args": {"Path": f"/tmp/log_{i}.txt"}}],
        })
        _append(tr, {
            "type": "GENERIC",
            "created_at": f"2026-12-03T10:00:0{i}Z",
            "content": "Created At: x\nCommand exited with code 1.\nTool is running as a background task with task id: \\s*(\\S+)",
        })

    assert mod.handle_payload({"conversationId": "r1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}
    state = mod._load_state("r1")
    assert state["err_streak"] == 0
    assert state["bg_starts"] == {}


def test_high_context_never_emits_stop_or_handoff_alarm(monkeypatch, tmp_path: Path):
    """Regression control (2026-12-06 operator catch on agy 5b6c6e56): crossing 300K+
    (pre- or post-compact) must NOT emit a context-budget handoff alarm — runtimes
    auto-compact natively and agents should keep working autonomously."""
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    mod = _load_mod()
    now = 1_800_000_000.0

    # Antigravity pre-compact (312K) and post-compact #1 (420K) stay completely silent
    tr_agy = tmp_path / "ctx_agy.jsonl"
    _append(tr_agy, {"type": "PLANNER_RESPONSE", "input_tokens": 12_000, "cache_read_tokens": 300_000})
    assert mod.handle_payload({"conversationId": "ctx1", "transcriptPath": str(tr_agy), "cwd": str(tmp_path)}, now=now) == {}
    _append(tr_agy, {"type": "CHECKPOINT", "input_tokens": 5_000, "cache_read_tokens": 40_000})
    _append(tr_agy, {"type": "PLANNER_RESPONSE", "input_tokens": 20_000, "cache_read_tokens": 400_000})
    assert mod.handle_payload({"conversationId": "ctx1", "transcriptPath": str(tr_agy), "cwd": str(tmp_path)}, now=now + 60) == {}

    # Claude pre-compact and post-compact #1 stay completely silent too
    tr_cl = tmp_path / "ctx_claude.jsonl"
    _append(tr_cl, {
        "type": "assistant",
        "isSidechain": False,
        "message": {"content": [], "usage": {"input_tokens": 5_000, "cache_read_input_tokens": 320_000}},
    })
    assert mod.handle_payload(
        {"hook_event_name": "PostToolUse", "session_id": "ctx-cl", "transcript_path": str(tr_cl), "cwd": str(tmp_path)},
        dialect="claude",
        now=now,
    ) == {}
    _append(tr_cl, {"type": "system", "subtype": "compact_boundary", "isSidechain": False})
    _append(tr_cl, {"type": "user", "isCompactSummary": True, "isSidechain": False, "message": {"content": "summary"}})
    _append(tr_cl, {
        "type": "assistant",
        "isSidechain": False,
        "message": {"content": [], "usage": {"input_tokens": 5_000, "cache_read_input_tokens": 350_000}},
    })
    assert mod.handle_payload(
        {"hook_event_name": "PostToolUse", "session_id": "ctx-cl", "transcript_path": str(tr_cl), "cwd": str(tmp_path)},
        dialect="claude",
        now=now + 120,
    ) == {}


def test_sidechain_isolation_and_flock_contention(monkeypatch, tmp_path: Path):
    import fcntl

    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_NO_WATCH", "1")
    mod = _load_mod()
    tr = tmp_path / "cl_side.jsonl"
    now = 1_800_000_000.0

    # Sidechain tool failures must NOT count toward main session's err_streak
    for i in range(3):
        tid = f"sc-{i}"
        _append(tr, {
            "type": "assistant",
            "isSidechain": True,
            "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": f"git bad-{i}"}}]},
        })
        _append(tr, {
            "type": "user",
            "isSidechain": True,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "error"}]},
        })
    assert mod.handle_payload(
        {"hook_event_name": "PostToolUse", "session_id": "side1", "transcript_path": str(tr), "cwd": str(tmp_path)},
        dialect="claude",
        now=now,
    ) == {}
    assert mod._load_state("side1")["err_streak"] == 0

    # D5: when another parallel process holds the session flock, handle_payload returns {} cleanly (no dup alarm)
    lock_path = tmp_path / "state" / "lock1.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tr_lock = tmp_path / "lock.jsonl"
    for i in range(3):
        _append(tr_lock, {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"modal bad-{i}"}}]})
        _append(tr_lock, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 2.\nerror"})
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            assert mod.handle_payload(
                {"conversationId": "lock1", "transcriptPath": str(tr_lock), "cwd": str(tmp_path)},
                dialect="agy",
                now=now,
            ) == {}
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    # Once unlocked, the next call processes the delta normally and fires ZOOM-OUT ALARM
    out_l = mod.handle_payload(
        {"conversationId": "lock1", "transcriptPath": str(tr_lock), "cwd": str(tmp_path)},
        dialect="agy",
        now=now,
    )
    assert "ZOOM-OUT ALARM" in out_l["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_log_only_switch_silences_alarm(monkeypatch, tmp_path: Path):
    import subprocess
    import sys
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("TRANSCRIPT_TELEMETRY_NO_WATCH", "1")
    monkeypatch.setenv("HOOK_TRIGGER_LOG", str(tmp_path / "triggers.jsonl"))

    def fire(label: str) -> str:
        # Fresh session state per call so the alarm cooldown cannot mask the switch.
        monkeypatch.setenv("TRANSCRIPT_TELEMETRY_DIR", str(tmp_path / f"state-{label}"))
        tr = tmp_path / f"transcript-{label}.jsonl"
        payload = json.dumps({"conversationId": "s1", "transcriptPath": str(tr), "cwd": str(tmp_path)})
        run = lambda: subprocess.run([sys.executable, str(HOOK), "--dialect", "agy"], input=payload,
                                     capture_output=True, text=True, timeout=10).stdout.strip()
        _append(tr, {"type": "GENERIC", "created_at": "2026-12-03T09:00:00Z", "content": "hello"})
        run()  # first attach consumes history silently
        _append(tr, {"type": "GENERIC", "created_at": "2026-12-03T10:10:00Z",
                     "content": "Tool is running as a background task with task id: s1/task-1 Task Description: uv run pytest -q tools/"})
        _append(tr, {"type": "SYSTEM_MESSAGE", "created_at": "2026-12-03T10:14:00Z",
                     "content": '[Message] timestamp=2026-12-03T10:14:00Z sender=s1/task-1 content=Task id "s1/task-1" finished with result:\nCommand exited with code 0.'})
        return run()

    monkeypatch.setenv("HOOK_LOG_ONLY_FILE", str(tmp_path / "none.json"))
    assert "HARNESS SPEED ALARM" in fire("on")
    exp = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
    state = tmp_path / "log-only.json"
    state.write_text(json.dumps({"transcript-telemetry-alarm": exp}))
    monkeypatch.setenv("HOOK_LOG_ONLY_FILE", str(state))
    assert fire("off") == "{}"
    assert '"log-only"' in (tmp_path / "triggers.jsonl").read_text()
