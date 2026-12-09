"""Tests for transcript-telemetry-alarm.py (slow tools, flaky outputs, incremental cursor)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "transcript-telemetry-alarm.py"


def _load_mod():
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
    # Write >16KB of prior history before the hook first attaches, ending in a slow
    # pytest run that would fire HARNESS SPEED ALARM if it were fresh.
    for i in range(30):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-03T09:00:00Z",
            "content": "x" * 700,
            "tool_calls": [{"name": "read_file", "args": {"Path": f"/tmp/f{i}.py"}}],
        })
    _append(tr, {
        "type": "PLANNER_RESPONSE",
        "created_at": "2026-12-03T09:10:00Z",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "uv run pytest -q tools/"}}],
    })
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T09:10:00Z",
        "content": "Tool is running as a background task with task id: mid1/task-1 Task Description: uv run pytest -q tools/",
    })
    _append(tr, {
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-12-03T09:14:00Z",
        "content": '[Message] timestamp=2026-12-03T09:14:00Z sender=mid1/task-1 content=Task id "mid1/task-1" finished with result:\nCommand exited with code 0.',
    })
    assert tr.stat().st_size > 16_384
    # First attach must seed offset silently and NOT alarm on stale pre-attach history...
    assert mod.handle_payload({"conversationId": "mid1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}
    # ...even though it did see the stale slow run (so the silence is suppression, not a miss).
    assert mod._load_state("mid1")["slow_counts"].get("pytest") == 1

    # A fresh slow run after attach (a different family, so the stale run's cooldown
    # does not apply) MUST alarm.
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:00:00Z",
        "content": "Tool is running as a background task with task id: mid1/task-2 Task Description: cargo test --workspace",
    })
    _append(tr, {
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-12-03T10:04:00Z",
        "content": '[Message] timestamp=2026-12-03T10:04:00Z sender=mid1/task-2 content=Task id "mid1/task-2" finished with result:\nCommand exited with code 0.',
    })
    out = mod.handle_payload({"conversationId": "mid1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now + 10)
    assert "HARNESS SPEED ALARM (cargo, 4.0 min" in out["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_read_file_generic_outputs_do_not_fake_bg_start(monkeypatch, tmp_path: Path):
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
    # A log file read back verbatim: a well-formed bg-start line and a FLAKY line under an
    # exit-code header. As a shell result these would register a task and alarm.
    _append(tr, {
        "type": "PLANNER_RESPONSE",
        "created_at": "2026-12-03T10:00:05Z",
        "tool_calls": [
            {"name": "read_file", "args": {"Path": "/tmp/agy_log_a.txt"}},
            {"name": "read_file", "args": {"Path": "/tmp/agy_log_b.txt"}},
        ],
    })
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:00:05Z",
        "content": "Created At: x\nTool is running as a background task with task id: r1/task-9 Task Description: uv run pytest -q",
    })
    _append(tr, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:00:06Z",
        "content": "Command exited with code 1.\nFLAKY tests/test_x.py::test_y",
    })

    assert mod.handle_payload({"conversationId": "r1", "transcriptPath": str(tr), "cwd": str(tmp_path)}, now=now) == {}
    state = mod._load_state("r1")
    assert state["bg_starts"] == {}
    assert state["flaky_seen"] == []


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
    mod = _load_mod()
    tr = tmp_path / "cl_side.jsonl"
    now = 1_800_000_000.0
    claude = {"hook_event_name": "PostToolUse", "session_id": "side1", "transcript_path": str(tr), "cwd": str(tmp_path)}

    # A slow (4 min) sidechain pytest must NOT alarm or count toward the main session.
    _append(tr, {
        "type": "assistant",
        "isSidechain": True,
        "timestamp": "2026-12-03T10:00:00Z",
        "message": {"content": [{"type": "tool_use", "id": "sc-1", "name": "Bash", "input": {"command": "uv run pytest -q tests/"}}]},
    })
    _append(tr, {
        "type": "user",
        "isSidechain": True,
        "timestamp": "2026-12-03T10:04:00Z",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "sc-1", "content": "10 passed"}]},
    })
    assert mod.handle_payload(claude, dialect="claude", now=now) == {}
    state = mod._load_state("side1")
    assert state["claude_tool_starts"] == {}
    assert state["slow_counts"] == {}

    # Positive control: the same slow run on the main chain alarms, as the first pytest count.
    _append(tr, {
        "type": "assistant",
        "timestamp": "2026-12-03T10:10:00Z",
        "message": {"content": [{"type": "tool_use", "id": "main-1", "name": "Bash", "input": {"command": "uv run pytest -q tests/"}}]},
    })
    _append(tr, {
        "type": "user",
        "timestamp": "2026-12-03T10:14:00Z",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "main-1", "content": "10 passed"}]},
    })
    out = mod.handle_payload(claude, dialect="claude", now=now + 60)
    assert "HARNESS SPEED ALARM (pytest, 4.0 min, count=1)" in out["hookSpecificOutput"]["additionalContext"]

    # D5: when another parallel process holds the session flock, handle_payload returns {} cleanly (no dup alarm)
    lock_path = tmp_path / "state" / "lock1.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tr_lock = tmp_path / "lock.jsonl"
    _append(tr_lock, {
        "type": "GENERIC",
        "created_at": "2026-12-03T10:10:00Z",
        "content": "Tool is running as a background task with task id: lock1/task-1 Task Description: uv run pytest -q tools/",
    })
    _append(tr_lock, {
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-12-03T10:14:00Z",
        "content": '[Message] timestamp=2026-12-03T10:14:00Z sender=lock1/task-1 content=Task id "lock1/task-1" finished with result:\nCommand exited with code 0.',
    })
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
    # Once unlocked, the next call processes the delta normally and fires the speed alarm
    out_l = mod.handle_payload(
        {"conversationId": "lock1", "transcriptPath": str(tr_lock), "cwd": str(tmp_path)},
        dialect="agy",
        now=now,
    )
    assert "HARNESS SPEED ALARM (pytest, 4.0 min" in out_l["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_log_only_switch_silences_alarm(monkeypatch, tmp_path: Path):
    import subprocess
    import sys
    from datetime import datetime, timedelta, timezone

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
