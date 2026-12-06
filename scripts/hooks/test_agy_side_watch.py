"""Tests for agy-side-watch.py (Hybrid C+B triggers, cooldowns, reply parsing, inbox delivery)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "agy-side-watch.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("agy_side_watch", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_transcript(path: Path, n_turns: int) -> None:
    lines = []
    for i in range(1, n_turns + 1):
        lines.append(json.dumps({
            "type": "USER_INPUT",
            "created_at": f"2026-12-03T10:{i:02d}:00Z",
            "content": f"<USER_REQUEST>\nturn {i} ask\n</USER_REQUEST>",
        }))
        lines.append(json.dumps({
            "type": "PLANNER_RESPONSE",
            "created_at": f"2026-12-03T10:{i:02d}:10Z",
            "content": f"Completed step {i} and verified tests pass.",
        }))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_tight_pushback_and_milestone_20_triggers_with_cooldowns(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AGY_SIDE_WATCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGY_SIDE_WATCH_LOG_DIR", str(tmp_path / "logs"))
    mod = _load_mod()
    tr = tmp_path / "transcript.jsonl"
    _make_transcript(tr, 5)
    now = 1_800_000_000.0

    # Ordinary turn -> no trigger
    assert mod.decide_stop_trigger({
        "conversationId": "sw111111",
        "cwd": str(tmp_path),
        "transcriptPath": str(tr),
        "lastUserInput": "ok sounds good, keep going",
        "terminationReason": "NO_TOOL_CALL",
        "continuationActive": False,
    }, now=now) is None

    # Tight pushback -> fires fast mode once
    res = mod.decide_stop_trigger({
        "conversationId": "sw111111",
        "cwd": str(tmp_path),
        "transcriptPath": str(tr),
        "lastUserInput": "Wait, are you sure tests actually passed?",
        "terminationReason": "NO_TOOL_CALL",
        "continuationActive": False,
    }, now=now)
    assert res == ("fast", "pushback")

    # Immediate second pushback within 10m cooldown -> suppressed
    assert mod.decide_stop_trigger({
        "conversationId": "sw111111",
        "cwd": str(tmp_path),
        "transcriptPath": str(tr),
        "lastUserInput": "that's wrong, check again",
        "terminationReason": "NO_TOOL_CALL",
        "continuationActive": False,
    }, now=now + 60) is None

    # Milestone 20 -> fires deep mode
    _make_transcript(tr, 20)
    res2 = mod.decide_stop_trigger({
        "conversationId": "sw111111",
        "cwd": str(tmp_path),
        "transcriptPath": str(tr),
        "lastUserInput": "next step",
        "terminationReason": "NO_TOOL_CALL",
        "continuationActive": False,
    }, now=now + 120)
    assert res2 == ("deep", "milestone_t20")

    # Same turn 20 again -> suppressed (last_milestone_turn == 20)
    assert mod.decide_stop_trigger({
        "conversationId": "sw111111",
        "cwd": str(tmp_path),
        "transcriptPath": str(tr),
        "lastUserInput": "next step",
        "terminationReason": "NO_TOOL_CALL",
        "continuationActive": False,
    }, now=now + 1000) is None


def test_parse_watcher_reply_strict_silence_and_caps():
    mod = _load_mod()
    assert mod.parse_watcher_reply("NONE", mode="fast") == ("none", [])
    assert mod.parse_watcher_reply("  **NONE**  ", mode="deep") == ("none", [])
    assert mod.parse_watcher_reply("Looks mostly fine to me.", mode="deep") == ("unparsed", [])

    # Fast mode accepts CLAIM/STANCE only (ignores DRIFT)
    out_fast = mod.parse_watcher_reply(
        "CLAIM: Said pytest passed but exit code was 1.\nDRIFT: wrong tag\nSTANCE: Flipped without evidence.",
        mode="fast",
    )
    assert out_fast[0] == "findings"
    assert [k for k, _ in out_fast[1]] == ["CLAIM", "STANCE"]

    # Deep mode caps at 1 finding from DRIFT/TOOLING/HOLE
    out_deep = mod.parse_watcher_reply(
        "TOOLING: pytest ran 6 min twice; shard with -n 6.\nHOLE: second line should be dropped.",
        mode="deep",
    )
    assert out_deep[0] == "findings"
    assert len(out_deep[1]) == 1
    assert out_deep[1][0][0] == "TOOLING"


def test_worker_posts_to_target_session_inbox_and_respects_inject_cooldown(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AGY_SIDE_WATCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGY_SIDE_WATCH_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("AGENT_INBOX_HOME", str(tmp_path / "inbox"))
    mod = _load_mod()

    repo = tmp_path / "demo-repo"
    repo.mkdir()
    tr = tmp_path / "transcript.jsonl"
    _make_transcript(tr, 4)

    # Stub subprocess.run only for llmx; pass through git rev-parse cleanly
    real_run = mod.subprocess.run

    def fake_run(cmd, **kwargs):
        if "-o" not in cmd:
            return real_run(cmd, **kwargs)
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text(
            "TOOLING: suite ran 5 min serially; dispatch sol to parallelize it.\n",
            encoding="utf-8",
        )
        class R:
            returncode = 0
            stderr = ""
        return R()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    res = mod.run_worker(
        sid8="abcd1234",
        cwd=str(repo),
        transcript_path=str(tr),
        mode="deep",
        trigger="friction",
        now=1_800_000_000.0,
    )
    assert res["outcome"] == "injected"

    # Verify target-session inbox file received the finding (NOT broadcast!)
    inbox_file = tmp_path / "inbox" / "demo-repo" / "abcd1234.jsonl"
    assert inbox_file.is_file()
    row = json.loads(inbox_file.read_text(encoding="utf-8").splitlines()[-1])
    assert row["from"] == "side-watch-sol"
    assert "TOOLING: suite ran 5 min serially" in row["message"]
    assert not (tmp_path / "inbox" / "demo-repo" / "broadcast.jsonl").exists()

    # Second run within 30m inject cooldown -> skipped before invoking llmx!
    res2 = mod.run_worker(
        sid8="abcd1234",
        cwd=str(repo),
        transcript_path=str(tr),
        mode="fast",
        trigger="pushback",
        now=1_800_000_120.0,
    )
    assert res2["outcome"] == "cooldown_inject"


def test_worker_exit_6_backoff_failover_stderr_tail_and_daily_cap(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AGY_SIDE_WATCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGY_SIDE_WATCH_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("AGENT_INBOX_HOME", str(tmp_path / "inbox"))
    monkeypatch.setenv("AGY_SIDE_WATCH_INJECT_COOLDOWN_S", "0")
    monkeypatch.setenv("AGY_SIDE_WATCH_MAX_DAILY_INJECTIONS", "1")
    mod = _load_mod()

    repo = tmp_path / "demo-repo"
    repo.mkdir()
    tr = tmp_path / "transcript.jsonl"
    _make_transcript(tr, 4)
    now = 1_800_000_000.0

    real_run = mod.subprocess.run
    seen_providers: list[str] = []

    def fake_run(cmd, **kwargs):
        if "-o" not in cmd:
            return real_run(cmd, **kwargs)
        prov = cmd[cmd.index("-p") + 1]
        seen_providers.append(prov)
        if prov == "codex-cli":
            class R6:
                returncode = 6
                stderr = ("banner " * 80) + "ERROR: You hit your usage limit. try again at Dec 10th, 2026 2:19 PM."
            return R6()
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text("HOLE: Missing negative control on parser.\n", encoding="utf-8")
        class R0:
            returncode = 0
            stderr = ""
        return R0()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    res = mod.run_worker(sid8="fail0001", cwd=str(repo), transcript_path=str(tr), mode="deep", trigger="friction", now=now)
    assert res["outcome"] == "injected"
    assert res["provider"] == "claude-cli"
    assert seen_providers == ["codex-cli", "claude-cli"]

    # Log must capture stderr tail (with reset time) for the rc=6 primary failure
    log_lines = [json.loads(ln) for ln in (tmp_path / "logs" / "fail0001.jsonl").read_text().splitlines()]
    assert log_lines[0]["outcome"] == "error_rc_6"
    assert "Dec 10th, 2026" in log_lines[0]["stderr"]
    assert "quota_blocked_until" in log_lines[0]

    # Daily cap reached (1/1) -> next run skips before invoking llmx
    res_cap = mod.run_worker(sid8="fail0001", cwd=str(repo), transcript_path=str(tr), mode="deep", trigger="friction", now=now + 3600)
    assert res_cap["outcome"] == "daily_cap"

    # Separate session sees codex-cli still quota-blocked and routes straight to claude-cli
    seen_providers.clear()
    res_other = mod.run_worker(sid8="fail0002", cwd=str(repo), transcript_path=str(tr), mode="deep", trigger="friction", now=now + 60)
    assert res_other["outcome"] == "injected"
    assert seen_providers == ["claude-cli"]
