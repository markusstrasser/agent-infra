"""Positive- and negative-control tests for pretool-circuit-breaker.py and cli_breaker_lib.py."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "pretool-circuit-breaker.py"
LIB = Path(__file__).resolve().parent / "cli_breaker_lib.py"
REFRESH = Path(__file__).resolve().parent / "session-state-refresh.py"


def _load_mod(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")


def _setup_dirs(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    stop_dir = tmp_path / "STOP"
    state_dir = tmp_path / "breaker-state"
    monkeypatch.setenv("AGENT_STOP_DIR", str(stop_dir))
    monkeypatch.setenv("PRETOOL_BREAKER_STATE_DIR", str(state_dir))
    return stop_dir, state_dir


# ── CLI classifier unit tests ─────────────────────────────────────────────────


def test_cli_classifier_and_help_detection():
    lib = _load_mod(LIB, "cli_breaker_lib_test")

    # Positive matches across all 5 tracked CLIs and common wrappers
    assert lib.extract_tracked_cli("tools/cloud/hcloud-env uv run python3 tools/cloud/cloud.py up") == "cloud.py"
    assert lib.extract_tracked_cli("uv run python3 tools/land.py --name x") == "land.py"
    assert lib.extract_tracked_cli("modal run bots/modal_ppo.py") == "modal"
    assert lib.extract_tracked_cli("uv run python3 -m modal app list") == "modal"
    assert lib.extract_tracked_cli("tools/lane-cargo nextest run -p arena-core") == "cargo"
    assert lib.extract_tracked_cli("RUSTFLAGS=-Dwarnings cargo check") == "cargo"
    assert lib.extract_tracked_cli("cd /tmp/repo && git -C /tmp/repo commit -m hi") == "git"

    # Negative controls: inspecting/searching files must NOT be classified as executing the CLI
    assert lib.extract_tracked_cli("cat tools/land.py") is None
    assert lib.extract_tracked_cli("rg 'cargo' crates/") is None
    assert lib.extract_tracked_cli("uv run pytest tools/test_land.py") is None
    assert lib.extract_tracked_cli("python3 -c 'print(\"cloud.py land.py modal cargo git\")'") is None
    assert lib.extract_tracked_cli("git diff -- tools/land.py") == "git"

    # Help detection (positive + negative)
    assert lib.is_cli_help_cmd("uv run python3 tools/land.py --help", "land.py")
    assert lib.is_cli_help_cmd("tools/cloud/hcloud-env uv run python3 tools/cloud/cloud.py up -h", "cloud.py")
    assert lib.is_cli_help_cmd("git help worktree", "git")
    assert lib.is_cli_help_cmd("cargo nextest --help", "cargo")
    assert lib.is_cli_help_cmd("modal run --help", "modal")
    assert not lib.is_cli_help_cmd('git commit -m "--help"', "git")
    assert not lib.is_cli_help_cmd("git grep -- --help", "git")

    # Benign exit-1 git predicates
    assert lib.is_benign_git_predicate("git diff --quiet HEAD", 1)
    assert lib.is_benign_git_predicate("git grep foo", 1)
    assert lib.is_benign_git_predicate("git check-ignore foo", 1)
    assert lib.is_benign_git_predicate("git merge-base --is-ancestor a b", 1)
    assert not lib.is_benign_git_predicate("git diff --quiet HEAD", 128)
    assert not lib.is_benign_git_predicate("git commit -m x", 1)


# ── Breaker 1: STOP-file mid-turn circuit breaker ─────────────────────────────


def test_stop_file_blocks_by_sid8_full_sid_and_project_worktree(monkeypatch, tmp_path: Path):
    stop_dir, _ = _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_stop")

    # Create a real git repo + linked worktree to verify worktree resolves main repo slug.
    main_repo = tmp_path / "arena"
    main_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=main_repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=main_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=main_repo, check=True)
    (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, check=True)
    wt = tmp_path / "wt-lane-1"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "wt1", str(wt)], cwd=main_repo, check=True)

    payload_agy = {
        "hookEventName": "PreToolUse",
        "conversationId": "f4d10691-1111-2222-3333-444455556666",
        "cwd": str(wt),
        "toolCall": {"id": "t1", "name": "write_file", "args": {"Path": str(wt / "a.txt")}},
    }

    # Negative control: no STOP file -> allow
    assert mod.evaluate(payload_agy, dialect="agy") is None

    # Positive control 1: sid8 STOP file immediately denies mid-turn
    stop_dir.mkdir(parents=True)
    (stop_dir / "f4d10691").write_text("STOP NOW: arena-lane-1 billing", encoding="utf-8")
    reason = mod.evaluate(payload_agy, dialect="agy")
    assert reason is not None
    assert "STOP circuit breaker" in reason
    assert "STOP NOW: arena-lane-1 billing" in reason

    # Unconditional: even `.claude/telemetry-alarm-off` MUST NOT disable STOP!
    (wt / ".claude").mkdir(parents=True, exist_ok=True)
    (wt / ".claude" / "telemetry-alarm-off").write_text("", encoding="utf-8")
    assert mod.evaluate(payload_agy, dialect="agy") is not None

    # Positive control 2: different session is NOT blocked by f4d10691's STOP file
    other_payload = {**payload_agy, "conversationId": "9999aaaa-xxxx"}
    assert mod.evaluate(other_payload, dialect="agy") is None

    # Positive control 3: project-slug STOP (`arena`) blocks worktree `wt-lane-1` too!
    (stop_dir / "f4d10691").unlink()
    (stop_dir / "arena").write_text("FREEZE ARENA MAIN", encoding="utf-8")
    reason_proj = mod.evaluate(other_payload, dialect="agy")
    assert reason_proj is not None
    assert "FREEZE ARENA MAIN" in reason_proj

    # Positive control 4: empty `touch` STOP file still denies with default message
    (stop_dir / "arena").write_text("", encoding="utf-8")
    reason_empty = mod.evaluate(other_payload, dialect="agy")
    assert reason_empty is not None
    assert "halt work immediately" in reason_empty


def test_stop_file_cli_subprocess_both_dialects(tmp_path: Path):
    stop_dir = tmp_path / "STOP"
    env = os.environ.copy()
    env["AGENT_STOP_DIR"] = str(stop_dir)
    env["PRETOOL_BREAKER_STATE_DIR"] = str(tmp_path / "state")

    # Write STOP file via session-state-refresh.py --stop helper
    subprocess.run(
        [sys.executable, str(REFRESH), "--stop", "deadbeef", "Emergency halt"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    # agy dialect: exit 0 + {"decision":"deny","reason":...}
    p_agy = subprocess.run(
        [sys.executable, str(HOOK), "--dialect", "agy"],
        input=json.dumps(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "deadbeef-aaaa",
                "cwd": str(tmp_path),
                "toolCall": {"id": "t1", "name": "edit_file", "args": {"Path": "/tmp/x"}},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_agy.returncode == 0
    out_agy = json.loads(p_agy.stdout)
    assert out_agy["decision"] == "deny"
    assert "Emergency halt" in out_agy["reason"]

    # claude dialect: exit 2 + stderr BLOCKED
    p_cl = subprocess.run(
        [sys.executable, str(HOOK), "--dialect", "claude"],
        input=json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "deadbeef-aaaa",
                "cwd": str(tmp_path),
                "tool_name": "Edit",
                "tool_input": {"file_path": "/tmp/x"},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_cl.returncode == 2
    assert "BLOCKED:" in p_cl.stderr
    assert "Emergency halt" in p_cl.stderr


# ── Breaker 2: 3-strike CLI --help circuit breaker ────────────────────────────


def test_three_strike_cli_breaker_blocks_fourth_and_unlocks_on_help_agy(monkeypatch, tmp_path: Path):
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_cli_agy")
    tr = tmp_path / "transcript.jsonl"
    sid = "cli-agy-1"

    def pretool(cmd: str) -> str | None:
        return mod.evaluate(
            {
                "hookEventName": "PreToolUse",
                "conversationId": sid,
                "cwd": str(tmp_path),
                "transcriptPath": str(tr),
                "toolCall": {"id": "c", "name": "run_command", "args": {"CommandLine": cmd}},
            },
            dialect="agy",
        )

    # Simulate 2 consecutive failures of land.py (using real agy JSON-quoted CommandLine format!)
    for i in range(2):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(f"uv run python3 tools/land.py --bad-{i}")}}],
        })
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 2.\nerror: unrecognized arguments"})

    # 3rd attempt MUST still be allowed (streak == 2 < 3)
    assert pretool("uv run python3 tools/land.py --bad-2") is None

    # 3rd failure recorded
    _append(tr, {
        "type": "PLANNER_RESPONSE",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("uv run python3 tools/land.py --bad-2")}}],
    })
    _append(tr, {"type": "GENERIC", "content": "Command exited with code 2.\nerror: unrecognized arguments"})

    # Positive control: 4th consecutive land.py call MUST be BLOCKED!
    blocked = pretool("uv run python3 tools/land.py --bad-3")
    assert blocked is not None
    assert "3-strike CLI circuit breaker" in blocked
    assert "land.py" in blocked
    assert "--help" in blocked

    # Different CLI (git) MUST remain allowed while land.py is locked
    assert pretool("git status") is None

    # Running `land.py --help` MUST be allowed and unlock land.py!
    assert pretool("uv run python3 tools/land.py --help") is None
    assert pretool("uv run python3 tools/land.py --name ok") is None


def test_three_strike_cli_breaker_claude_dialect_and_cargo_tdd_exemption(monkeypatch, tmp_path: Path):
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_cli_claude")
    tr = tmp_path / "claude.jsonl"
    sid = "cli-claude-1"

    def pretool(cmd: str) -> str | None:
        return mod.evaluate(
            {
                "hook_event_name": "PreToolUse",
                "session_id": sid,
                "cwd": str(tmp_path),
                "transcript_path": str(tr),
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
            },
            dialect="claude",
        )

    # 3 consecutive modal failures in Claude transcript (failed Bash -> PostToolUseFailure -> only transcript sees it!)
    for i in range(3):
        tid = f"tu_m_{i}"
        _append(tr, {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": f"modal run --bad-{i} app.py"}}]},
        })
        _append(tr, {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "Exit code 2\nNo such option"}]},
        })

    # 4th modal attempt blocked
    blocked = pretool("modal run --bad-3 app.py")
    assert blocked is not None
    assert "'modal' failed 3 consecutive times" in blocked

    # Unlock with modal --help
    assert pretool("modal run --help") is None
    assert pretool("modal run app.py") is None

    # Negative control: normal edit -> cargo test TDD loop (3 assertion failures WITH edits) must NOT lock out!
    for i in range(3):
        tid = f"tu_c_{i}"
        _append(tr, {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": f"tu_e_{i}", "name": "Edit", "input": {"file_path": "src/lib.rs"}}]},
        })
        _append(tr, {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": f"tu_e_{i}", "is_error": False, "content": "ok"}]},
        })
        _append(tr, {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "cargo test -p arena-core"}}]},
        })
        _append(tr, {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "Exit code 101\ntest result: FAILED."}]},
        })
    assert pretool("cargo test -p arena-core") is None

    # Positive control: 3 cargo CLI usage errors (even with edits) DO trigger lockout!
    for i in range(3):
        tid = f"tu_cu_{i}"
        _append(tr, {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "cargo test --bogus-flag"}}]},
        })
        _append(tr, {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "Exit code 2\nerror: unexpected argument '--bogus-flag' found"}]},
        })
    blocked_cargo = pretool("cargo test --still-bogus")
    assert blocked_cargo is not None
    assert "'cargo'" in blocked_cargo


def test_benign_git_predicate_exit_1_does_not_trip_breaker(monkeypatch, tmp_path: Path):
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_git")
    tr = tmp_path / "git.jsonl"
    sid = "cli-git-pred"

    for _ in range(4):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "git diff --quiet HEAD"}}],
        })
        _append(tr, {"type": "GENERIC", "content": "Command exited with code 1.\n"})

    res = mod.evaluate(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "cwd": str(tmp_path),
            "transcriptPath": str(tr),
            "toolCall": {"id": "g1", "name": "run_command", "args": {"CommandLine": "git status"}},
        },
        dialect="agy",
    )
    assert res is None


def test_mid_session_attach_does_not_block_on_stale_failures(monkeypatch, tmp_path: Path):
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_attach")
    tr = tmp_path / "big.jsonl"
    # >16KB historical transcript containing 4 old cloud.py failures before attach
    for i in range(4):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "content": "x" * 4500,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"uv run python3 tools/cloud/cloud.py --old-{i}"}}],
        })
        _append(tr, {"type": "GENERIC", "content": "Command exited with code 2.\nerror"})
    assert tr.stat().st_size > 16_384

    res = mod.evaluate(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "mid-attach-1",
            "cwd": str(tmp_path),
            "transcriptPath": str(tr),
            "toolCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "uv run python3 tools/cloud/cloud.py status"}},
        },
        dialect="agy",
    )
    assert res is None


# ── Breaker 3: manage_task(Action="status") polling circuit breaker ───────────


def test_manage_task_polling_breaker_blocks_consecutive_and_resets_properly(monkeypatch, tmp_path: Path):
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_poll")
    sid = "poll-sess-1"
    t0 = 1_800_000_000.0

    def call(tool: str, args: dict, now: float) -> str | None:
        return mod.evaluate(
            {
                "hookEventName": "PreToolUse",
                "conversationId": sid,
                "cwd": str(tmp_path),
                "toolCall": {"id": "p", "name": tool, "args": args},
            },
            dialect="agy",
            now=now,
        )

    # 1st status poll on task-1 -> allowed
    assert call("manage_task", {"Action": "status", "TaskId": "s/task-1"}, t0) is None

    # Positive control: 2nd consecutive status poll on SAME task-1 within 90s -> BLOCKED!
    blocked = call("manage_task", {"Action": "status", "TaskId": "s/task-1"}, t0 + 12)
    assert blocked is not None
    assert "Polling circuit breaker" in blocked
    assert "s/task-1" in blocked
    assert "END YOUR TURN" in blocked

    # Positive control: manage_task(Action="list") does NOT count as intervening work -> still BLOCKED!
    assert call("manage_task", {"Action": "list"}, t0 + 15) is None
    blocked_after_list = call("manage_task", {"Action": "status", "TaskId": "s/task-1"}, t0 + 20)
    assert blocked_after_list is not None

    # Negative control 1: status poll on a DIFFERENT TaskId -> allowed
    assert call("manage_task", {"Action": "status", "TaskId": "s/task-2"}, t0 + 25) is None
    # And immediate repeat on task-2 -> blocked
    assert call("manage_task", {"Action": "status", "TaskId": "s/task-2"}, t0 + 30) is not None

    # Negative control 2: intervening real non-poll tool (read_file) clears poll streak -> allowed!
    assert call("read_file", {"Path": "/tmp/a.py"}, t0 + 35) is None
    assert call("manage_task", {"Action": "status", "TaskId": "s/task-2"}, t0 + 40) is None

    # Negative control 3: >90s after last allowed poll (t0+40) -> allowed again!
    assert call("manage_task", {"Action": "status", "TaskId": "s/task-2"}, t0 + 135) is None

    # Negative control 4: manage_task(Action="kill") clears poll streak
    assert call("manage_task", {"Action": "kill", "TaskId": "s/task-2"}, t0 + 140) is None
    assert call("manage_task", {"Action": "status", "TaskId": "s/task-2"}, t0 + 145) is None


def test_background_task_failures_and_user_turn_reset(monkeypatch, tmp_path: Path):
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_bg")
    tr = tmp_path / "bg.jsonl"
    sid = "bg-cli-1"
    t0 = 1_800_000_000.0

    # 3 background cloud.py failures via GENERIC start -> SYSTEM_MESSAGE finish
    for i in range(3):
        tid = f"{sid}/task-{i}"
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(f"tools/cloud/hcloud-env uv run python3 tools/cloud/cloud.py up --bad-{i}")}}],
        })
        _append(tr, {
            "type": "GENERIC",
            "content": f"Tool is running as a background task with task id: {tid}\nTask Description: Start cloud box",
        })
        _append(tr, {
            "type": "SYSTEM_MESSAGE",
            "content": f'Task id "{tid}" finished with result:\nDuration: 12s\nCommand exited with code 2.\nerror: unrecognized arguments',
        })

    blocked = mod.evaluate(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "cwd": str(tmp_path),
            "transcriptPath": str(tr),
            "toolCall": {"id": "c4", "name": "run_command", "args": {"CommandLine": "uv run python3 tools/cloud/cloud.py up"}},
        },
        dialect="agy",
        now=t0,
    )
    assert blocked is not None
    assert "cloud.py" in blocked

    # New human <USER_REQUEST> resets CLI streak AND polling lockout
    assert mod.evaluate(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "cwd": str(tmp_path),
            "transcriptPath": str(tr),
            "toolCall": {"id": "p1", "name": "manage_task", "args": {"Action": "status", "TaskId": "s/t9"}},
        },
        dialect="agy",
        now=t0 + 5,
    ) is None
    _append(tr, {"type": "USER_INPUT", "content": "<USER_REQUEST>check status and retry cloud.py</USER_REQUEST>"})

    assert mod.evaluate(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "cwd": str(tmp_path),
            "transcriptPath": str(tr),
            "toolCall": {"id": "p2", "name": "manage_task", "args": {"Action": "status", "TaskId": "s/t9"}},
        },
        dialect="agy",
        now=t0 + 10,
    ) is None
    assert mod.evaluate(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "cwd": str(tmp_path),
            "transcriptPath": str(tr),
            "toolCall": {"id": "c5", "name": "run_command", "args": {"CommandLine": "uv run python3 tools/cloud/cloud.py up"}},
        },
        dialect="agy",
        now=t0 + 15,
    ) is None


# ── Opus review (#44) regression tests (Probes 1-4) ───────────────────────────


def test_stop_exempts_clear_stop_coord_tools_and_project_writer(monkeypatch, tmp_path: Path):
    """Positive control for Opus #44 Finding 4 (STOP self-deadlock & reporting)."""
    stop_dir, _ = _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_stop_escape")
    repo = tmp_path / "arena"
    repo.mkdir()
    stop_dir.mkdir(parents=True)
    (stop_dir / "arena").write_text("STOP (2026-12-06T14:00:00Z from coord111): halt workers\n", encoding="utf-8")

    def call(sid: str, tool: str, args: dict) -> str | None:
        return mod.evaluate(
            {"conversationId": sid, "cwd": str(repo), "toolCall": {"name": tool, "args": args}},
            dialect="agy",
        )

    # Halted worker is blocked on normal tools, and deny text names both `rm` and `--clear-stop`.
    denied = call("work2222-aaaa", "run_command", {"CommandLine": "ls -la"})
    assert denied is not None
    assert "rm " in denied
    assert "--clear-stop arena" in denied
    assert "post_message" in denied

    # Halted worker CAN read the board, report status, and park cleanly.
    assert call("work2222-aaaa", "read_board", {"since": 10}) is None
    assert call("work2222-aaaa", "post_message", {"text": "@coordinator halted"}) is None
    assert call("work2222-aaaa", "swarm_wait", {"since": 10}) is None
    assert call("work2222-aaaa", "send_message", {"text": "halted"}) is None

    # Clean single-segment --clear-stop command is allowed; chained bypass is still blocked!
    clear_cmd = "python3 ~/Projects/agent-infra/scripts/hooks/session-state-refresh.py --clear-stop arena"
    assert call("work2222-aaaa", "run_command", {"CommandLine": clear_cmd}) is None
    assert call("work2222-aaaa", "run_command", {"CommandLine": f"{clear_cmd} && echo pwned"}) is not None

    # Writer session (`coord111`) is NOT self-deadlocked by its own project-level STOP file.
    assert call("coord111-zzzz", "run_command", {"CommandLine": "git status"}) is None

    # Session-targeted STOP file STILL halts `coord111` even if writer matches.
    (stop_dir / "coord111").write_text("STOP (2026-12-06T14:00:00Z from coord111): halt self\n", encoding="utf-8")
    assert call("coord111-zzzz", "run_command", {"CommandLine": "git status"}) is not None


def test_read_file_and_read_board_outputs_never_count_as_shell_failures_or_bg_starts(monkeypatch, tmp_path: Path):
    """Positive control for Opus #44 Finding 1 (GENERIC non-run_command isolation)."""
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_generic_iso")
    tr = tmp_path / "review.jsonl"
    sid = "rev-iso-1"

    _append(tr, {"type": "USER_INPUT", "content": "<USER_REQUEST>review logs</USER_REQUEST>"})
    _append(tr, {
        "type": "PLANNER_RESPONSE",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "git status"}}],
    })
    _append(tr, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 0.\nclean"})

    # 3 read_file / read_board results quoting exit codes AND bg-task regex source
    for i in range(3):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": f"/x/ci_{i}.log"}},
                {"name": "read_board", "args": {"since": i}},
            ],
        })
        _append(tr, {
            "type": "GENERIC",
            "content": "Created At: x\nShowing lines 1-20\n1: Command exited with code 1.\nTool is running as a background task with task id: \\s*(\\S+)(?:\\s+Task",
        })
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 1.\n"})

    res = mod.evaluate(
        {
            "conversationId": sid,
            "cwd": str(tmp_path),
            "transcriptPath": str(tr),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git log --oneline -3"}},
        },
        dialect="agy",
    )
    assert res is None
    state, _ = mod._load_state(sid)
    assert state["bg_starts"] == {}
    assert state["cli_streaks"].get("git", 0) == 0


def test_multi_cli_chain_does_not_misattribute_but_blocks_already_locked_cli(monkeypatch, tmp_path: Path):
    """Positive control for Opus #44 Finding 2 (multi-CLI chains)."""
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_chains")
    tr = tmp_path / "chain.jsonl"
    sid = "chain-1"

    # 3 failures of chained `git ... && cargo nextest ...` must NOT misattribute to git or cargo
    for _ in range(3):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "git -C repo diff --stat && cargo nextest run -p arena-core"}}],
        })
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 100.\ntest failed"})

    assert mod.evaluate(
        {"conversationId": sid, "cwd": str(tmp_path), "transcriptPath": str(tr),
         "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
        dialect="agy",
    ) is None

    # Security control: if land.py IS locked via 3 standalone failures, chaining `git status && land.py` STILL blocks!
    for i in range(3):
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"uv run python3 tools/land.py --bad-{i}"}}],
        })
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 2.\nerror: unrecognized arguments"})

    blocked = mod.evaluate(
        {"conversationId": sid, "cwd": str(tmp_path), "transcriptPath": str(tr),
         "toolCall": {"name": "run_command", "args": {"CommandLine": "git status && uv run python3 tools/land.py --bad-3"}}},
        dialect="agy",
    )
    assert blocked is not None
    assert "land.py" in blocked


def test_edit_fix_loop_exempts_land_and_git_while_usage_errors_still_lock(monkeypatch, tmp_path: Path):
    """Positive control for Opus #44 Finding 3 (universal edit-fix exemption vs CLI usage errors)."""
    _setup_dirs(monkeypatch, tmp_path)
    mod = _load_mod(HOOK, "pretool_cb_edit_all")
    tr = tmp_path / "edit_land.jsonl"
    sid = "edit-land-1"

    # 3x edit -> land.py clippy gate failure (non-usage error) must NOT lock land.py
    for _ in range(3):
        _append(tr, {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {}}]})
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nedited"})
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "uv run python3 tools/land.py --name a --item p m"}}],
        })
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 1.\nclippy gate failed"})

    assert mod.evaluate(
        {"conversationId": sid, "cwd": str(tmp_path), "transcriptPath": str(tr),
         "toolCall": {"name": "run_command", "args": {"CommandLine": "uv run python3 tools/land.py --name a --item p m"}}},
        dialect="agy",
    ) is None

    # Contrast: 3x edit -> land.py CLI usage error STILL locks out land.py until --help!
    for i in range(3):
        _append(tr, {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {}}]})
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nedited"})
        _append(tr, {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"uv run python3 tools/land.py --bogus-{i}"}}],
        })
        _append(tr, {"type": "GENERIC", "content": "Created At: x\nCommand exited with code 2.\nerror: unrecognized arguments: --bogus"})

    blocked = mod.evaluate(
        {"conversationId": sid, "cwd": str(tmp_path), "transcriptPath": str(tr),
         "toolCall": {"name": "run_command", "args": {"CommandLine": "uv run python3 tools/land.py --bogus-3"}}},
        dialect="agy",
    )
    assert blocked is not None
    assert "land.py" in blocked


# ── Breaker 4: Artifact-keyed Pre-Spend ML Diagnostic Gate ────────────────────

ML_GATE = Path(__file__).resolve().parent / "ml_diag_gate.py"


def _valid_receipt(now_ts: float = 1_796_500_000.0, **overrides) -> dict:
    created = datetime.fromtimestamp(now_ts - 3600.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = {
        "schema_version": "ml-diag-receipt/1",
        "project": "arena",
        "git_sha": "9177e13c",
        "created_utc": created,
        "producer": "arena_bots.learner.diagnose",
        "artifacts": [{"path": "~/.cache/arena/models/doe-w5b-ppo-latest.vm.arena", "sha256": "8f1fbd7f"}],
        "eval_roots_valid": True,
        "mech_interp_ok": True,
        "trace_autopsy_done": True,
        "frontier_checked": True,
        "frontier_refs": ["arXiv:2510.13786"],
        "lever_justification": "Fixed-bank GRU probe + deployment decode autopsy complete before spend.",
        "metrics": {"probe_r2": 0.81, "dead_btns_greedy": 0, "eval_root_min": 900000},
    }
    base.update(overrides)
    return base


def test_ml_spend_gate_target_classifier():
    gate = _load_mod(ML_GATE, "ml_diag_gate_cls")

    # Positive controls: training scripts/modules MUST be classified as training
    for ref, is_mod in (
        ("arena_bots.learner.modal_ppo", True),
        ("bots/arena_bots/learner/modal_ppo.py", False),
        ("scripts/train.py", False),
        ("scripts/train_sft.py", False),
        ("scripts/run_grpo.py", False),
        ("scripts/finetune_lora.py", False),
        ("scripts/fine_tune.py", False),
        ("scripts/self_play.py", False),
        ("scripts/bc_founder.py", False),
        ("scripts/my_app.py::train_model", False),
        ("bots/modal_ppo.py::e2_1_founder", False),
    ):
        assert gate.is_training_modal_target(ref, is_module=is_mod), f"expected training: {ref}"

    # Negative controls: eval/diagnose/referee/non-ML targets MUST NOT be gated
    for ref, is_mod in (
        ("arena_bots.learner.diagnose", True),
        ("arena_bots.learner.exploit_gate", True),
        ("arena_bots.referee", True),
        ("bots/referee.py", False),
        ("scripts/eval_ppo.py", False),
        ("scripts/diagnose_ppo.py", False),
        ("scripts/test_train.py", False),
        ("scripts/smoke_train.py", False),
        ("bots/modal_ppo.py::eval_panel", False),
        ("bots/modal_ppo.py::smoke_test", False),
        ("scripts/transcribe.py", False),
        ("app.py", False),
        ("-", False),
    ):
        assert not gate.is_training_modal_target(ref, is_module=is_mod), f"unexpected training: {ref}"


def test_ml_spend_gate_blocks_missing_stale_invalid_and_allows_bypasses_and_valid(monkeypatch, tmp_path: Path):
    _setup_dirs(monkeypatch, tmp_path)
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("ML_DIAG_CACHE_DIR", str(cache_dir))
    monkeypatch.delenv("ML_DIAG_RECEIPT_PATH", raising=False)
    mod = _load_mod(HOOK, "pretool_cb_ml_gate")

    repo = tmp_path / "arena"
    (repo / ".git").mkdir(parents=True)
    now_ts = 1_796_500_000.0

    def run_agy(cmd: str, cwd: Path = repo) -> str | None:
        return mod.evaluate(
            {
                "conversationId": "ml-gate-1",
                "cwd": str(cwd),
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            },
            dialect="agy",
            now=now_ts,
        )

    real_arena_cmd = (
        "ARENA_PPO_WHEEL=/tmp/w.whl PYTHONPATH=bots uv run --no-project "
        "--with 'modal[api-proxy-support]==1.6.4' --with torch==2.15.0 "
        "python -m modal run --detach -m arena_bots.learner.modal_ppo "
        "--stage e2.2 --run-id test-1 --max-dollars 1.50"
    )

    # Positive control 1: missing receipt blocks paid launch (even with telemetry-alarm-off!)
    (repo / ".claude").mkdir(parents=True, exist_ok=True)
    (repo / ".claude" / "telemetry-alarm-off").write_text("", encoding="utf-8")
    blocked = run_agy(real_arena_cmd)
    assert blocked is not None
    assert "Pre-spend ML diagnostic gate" in blocked
    assert "diag-receipt-latest.json" in blocked
    assert "arena_bots.learner.diagnose" in blocked

    # Positive control 2: dollar cap > 0.50 and last-flag-wins still block
    assert run_agy("modal run bots/modal_ppo.py --max-dollars 0.51") is not None
    assert run_agy("modal run bots/modal_ppo.py --max-dollars 0.50 --max-dollars 2.00") is not None
    assert run_agy("modal run bots/modal_ppo.py --max-dollars 0.25 && modal run bots/modal_ppo.py --max-dollars 1.50") is not None

    # Negative controls: dry-run, smoke, <=$0.50, help, non-training, unrelated CLIs ALL allowed
    assert run_agy(real_arena_cmd + " --dry-run") is None
    assert run_agy("modal run bots/modal_ppo.py --dry-run=true") is None
    assert run_agy("modal run bots/modal_ppo.py --smoke") is None
    assert run_agy("modal run bots/modal_ppo.py --max-dollars 0.50") is None
    assert run_agy("modal run bots/modal_ppo.py --max-dollars=0.25") is None
    assert run_agy("modal run bots/modal_ppo.py --help") is None
    assert run_agy("modal run --help") is None
    assert run_agy("modal run -m arena_bots.learner.diagnose --vm x.vm.arena") is None
    assert run_agy("modal run -m arena_bots.learner.exploit_gate") is None
    assert run_agy("modal run bots/referee.py") is None
    assert run_agy("modal run scripts/eval_ppo.py") is None
    assert run_agy("modal app list") is None
    assert run_agy("git status") is None
    assert run_agy("cargo nextest run -p arena-core") is None
    assert run_agy("python -m arena_bots.learner.modal_ppo --dry-run") is None

    receipt_path = cache_dir / "arena" / "diag-receipt-latest.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)

    # Positive control 3: stale receipt (>48h) blocks
    stale_ts = datetime.fromtimestamp(now_ts - 49 * 3600, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt_path.write_text(json.dumps(_valid_receipt(now_ts, created_utc=stale_ts)), encoding="utf-8")
    stale_deny = run_agy(real_arena_cmd)
    assert stale_deny is not None and "stale receipt" in stale_deny

    # Positive control 4: future-dated receipt blocks
    future_ts = datetime.fromtimestamp(now_ts + 600, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt_path.write_text(json.dumps(_valid_receipt(now_ts, created_utc=future_ts)), encoding="utf-8")
    assert run_agy(real_arena_cmd) is not None

    # Positive control 5: invalid field mutations each block
    for bad_patch, expected_substr in (
        ({"eval_roots_valid": False}, "eval_roots_valid"),
        ({"mech_interp_ok": False}, "mech_interp_ok"),
        ({"trace_autopsy_done": False}, "trace_autopsy_done"),
        ({"frontier_checked": False}, "frontier_checked"),
        ({"eval_roots_valid": 1}, "eval_roots_valid"),
        ({"mech_interp_ok": "true"}, "mech_interp_ok"),
        ({"git_sha": "TBD"}, "git_sha"),
        ({"git_sha": None}, "git_sha"),
        ({"frontier_refs": [], "lever_justification": ""}, "frontier_refs"),
        ({"frontier_refs": [], "lever_justification": "too short"}, "lever_justification"),
        ({"metrics": {"probe_r2": None}}, "null machine metric"),
    ):
        receipt_path.write_text(json.dumps(_valid_receipt(now_ts, **bad_patch)), encoding="utf-8")
        deny = run_agy(real_arena_cmd)
        assert deny is not None and expected_substr in deny, f"expected deny on {bad_patch}, got {deny!r}"

    # Positive control 6: NaN / Infinity in JSON machine metrics blocks (not silently accepted!)
    receipt_path.write_text(json.dumps(_valid_receipt(now_ts, metrics={"probe_r2": float("nan")})), encoding="utf-8")
    nan_deny = run_agy(real_arena_cmd)
    assert nan_deny is not None and "non-finite" in nan_deny

    # Positive control 7: empty JSON object blocks
    receipt_path.write_text("{}", encoding="utf-8")
    assert run_agy(real_arena_cmd) is not None

    # Negative control: valid fresh receipt with frontier_refs ALLOWS
    receipt_path.write_text(json.dumps(_valid_receipt(now_ts, lever_justification="")), encoding="utf-8")
    assert run_agy(real_arena_cmd) is None

    # Negative control: valid fresh receipt with lever_justification (no arXiv refs) ALLOWS
    receipt_path.write_text(
        json.dumps(_valid_receipt(now_ts, frontier_refs=[], lever_justification="ml-ladder: obs/action-repr fix verified on $0 probe")),
        encoding="utf-8",
    )
    assert run_agy(real_arena_cmd) is None

    # Repo-local receipt supersedes older stale cache receipt + `cd <repo> && modal run` resolves repo slug
    receipt_path.write_text(json.dumps(_valid_receipt(now_ts, created_utc=stale_ts)), encoding="utf-8")
    os.utime(receipt_path, (now_ts - 100, now_ts - 100))
    local_receipt = repo / ".claude" / "cache" / "diag-receipt-latest.json"
    local_receipt.parent.mkdir(parents=True, exist_ok=True)
    local_receipt.write_text(json.dumps(_valid_receipt(now_ts)), encoding="utf-8")
    os.utime(local_receipt, (now_ts, now_ts))
    assert run_agy(f"cd {repo} && {real_arena_cmd}", cwd=tmp_path) is None

    # Fail-open control: corrupt/truncated receipt JSON fails open (does not block)
    local_receipt.write_text("{truncated-json", encoding="utf-8")
    os.utime(local_receipt, (now_ts + 10, now_ts + 10))
    assert run_agy(real_arena_cmd) is None

    # Fail-open control: non-dict JSON root fails open
    local_receipt.write_text("[1, 2, 3]", encoding="utf-8")
    assert run_agy(real_arena_cmd) is None


def test_ml_spend_gate_cli_subprocess_both_dialects_and_malformed_stdin(tmp_path: Path):
    env = os.environ.copy()
    env["AGENT_STOP_DIR"] = str(tmp_path / "STOP")
    env["PRETOOL_BREAKER_STATE_DIR"] = str(tmp_path / "state")
    env["ML_DIAG_CACHE_DIR"] = str(tmp_path / "cache")
    env.pop("ML_DIAG_RECEIPT_PATH", None)

    cmd = "modal run bots/modal_ppo.py --stage e2.2 --max-dollars 1.50"

    # Claude dialect: exit 2 + stderr BLOCKED
    p_cl = subprocess.run(
        [sys.executable, str(HOOK), "--dialect", "claude"],
        input=json.dumps({"session_id": "s1", "cwd": str(tmp_path), "tool_name": "Bash", "tool_input": {"command": cmd}}),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_cl.returncode == 2
    assert "Pre-spend ML diagnostic gate" in p_cl.stderr

    # Agy dialect: exit 0 + {"decision":"deny","reason":...}
    p_agy = subprocess.run(
        [sys.executable, str(HOOK), "--dialect", "agy"],
        input=json.dumps({"conversationId": "s1", "cwd": str(tmp_path), "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_agy.returncode == 0
    out_agy = json.loads(p_agy.stdout)
    assert out_agy["decision"] == "deny"
    assert "Pre-spend ML diagnostic gate" in out_agy["reason"]

    # Malformed stdin fails open on BOTH dialects
    for dialect in ("claude", "agy"):
        p_bad = subprocess.run(
            [sys.executable, str(HOOK), "--dialect", dialect],
            input="{not valid json",
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_bad.returncode == 0
        if dialect == "agy":
            assert json.loads(p_bad.stdout) == {"decision": "allow"}
