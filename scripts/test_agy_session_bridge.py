"""Positive and negative control tests for agy-session-bridge.py via agy_hook_shim.py."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SHIM = SCRIPTS / "agy_hook_shim.py"
BRIDGE = SCRIPTS / "hooks" / "agy-session-bridge.py"


def _invoke_session_start(
    cwd: str,
    *,
    conversation_id: str = "agy-conv-12345678",
    agents_file: Path,
) -> dict:
    env = os.environ.copy()
    env["AGY_ACTIVE_AGENTS_FILE"] = str(agents_file)
    proc = subprocess.run(
        [
            sys.executable,
            str(SHIM),
            "--event",
            "SessionStart",
            "--run",
            f"python3 {BRIDGE}",
        ],
        input=json.dumps(
            {
                "hookEventName": "SessionStart",
                "conversationId": conversation_id,
                "cwd": cwd,
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"shim failed: {proc.returncode}: {proc.stderr}"
    return json.loads(proc.stdout)


def _init_git(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo, check=True)


def test_surfaces_project_claude_md_checkpoints_plans_claims_and_preserves_current_session_id() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        sub = root / "subdir"
        sub.mkdir(parents=True)
        _init_git(root)

        (root / "CLAUDE.md").write_text("# Repo rules\n", encoding="utf-8")
        claude_dir = root / ".claude"
        (claude_dir / "rules").mkdir(parents=True)
        (claude_dir / "rules" / "safety.md").write_text("# Safety\n", encoding="utf-8")
        (claude_dir / "plans").mkdir(parents=True)
        (claude_dir / "plans" / "abcd1234-feature.md").write_text(
            "---\nstatus: running\ncompleted_phases: [1]\n---\n### Phase 1\n### Phase 2\n",
            encoding="utf-8",
        )
        (claude_dir / "active_work").mkdir(parents=True)
        (claude_dir / "active_work" / "peer.json").write_text(
            json.dumps(
                {
                    "session_id": "peer-99999999",
                    "pid": os.getpid(),
                    "plan_paths": ["foo.md"],
                    "scope_note": "editing engine/core",
                }
            ),
            encoding="utf-8",
        )
        # Live Claude peer owns current-session-id — agy MUST NOT overwrite it!
        sid_file = claude_dir / "current-session-id"
        sid_file.write_text("0615f357-live-claude\n", encoding="utf-8")

        # Peer checkpoints (auto + hand-written brief)
        (claude_dir / "checkpoint-auto-0615f357.md").write_text(
            "<!-- session: 0615f357-live-claude -->\n# Auto\n", encoding="utf-8"
        )
        (claude_dir / "checkpoint-0615f357.md").write_text(
            "<!-- session: 0615f357-live-claude -->\n# Brief\n", encoding="utf-8"
        )

        agents_file = Path(tmp) / "active-agents.json"
        # Run from subdir to prove project_root resolution works!
        out = _invoke_session_start(
            str(sub),
            conversation_id="d339f0a8-agy-test",
            agents_file=agents_file,
        )
        steps = out.get("injectSteps") or []
        assert len(steps) == 1, out
        msg = steps[0]["systemMessage"]["systemMessage"]

        assert f"PROJECT CLAUDE.md (not auto-loaded by agy — read before editing): {root.resolve() / 'CLAUDE.md'}" in msg, msg
        assert "safety.md" in msg, msg
        assert "checkpoint-auto-0615f357.md" in msg, msg
        assert "checkpoint-0615f357.md" in msg, msg
        assert "0615f357-live-claude" in msg, msg
        assert "checkpoint-d339f0a8.md" in msg, msg
        assert "delete ONLY" in msg, msg
        assert "LIVE WORK-CLAIMS" in msg and "editing engine/core" in msg, msg
        assert "INCOMPLETE PLANS" in msg and "abcd1234-feature.md" in msg and "1/2 phases" in msg, msg
        assert "RECENT COMMITS" in msg and "initial commit" in msg, msg

        # Critical safety invariant: Claude's current-session-id untouched!
        assert sid_file.read_text(encoding="utf-8") == "0615f357-live-claude\n"

        # Registered in active-agents.json with agent="agy" and live PID
        reg = json.loads(agents_file.read_text(encoding="utf-8"))
        assert len(reg) == 1 and reg[0]["session_id"] == "d339f0a8-agy-test"
        assert reg[0]["agent"] == "agy"
        assert reg[0]["cwd"] == str(root.resolve())
        assert reg[0]["pid"] > 1


def test_negative_control_skips_claude_md_when_agents_md_exists_and_handles_clean_dir() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        root.mkdir()
        (root / "CLAUDE.md").write_text("# Repo rules\n", encoding="utf-8")
        (root / "AGENTS.md").write_text("# Bridged\n", encoding="utf-8")
        agents_file = Path(tmp) / "active-agents.json"

        out = _invoke_session_start(str(root), agents_file=agents_file)
        assert out == {}, f"expected empty output when AGENTS.md exists and no .claude/.git, got {out}"


def test_ignores_stale_peer_claims_and_handwritten_checkpoints() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        claude_dir = root / ".claude"
        (claude_dir / "active_work").mkdir(parents=True)
        stale_claim = claude_dir / "active_work" / "old.json"
        stale_claim.write_text(
            json.dumps({"session_id": "dead-peer", "pid": 999999, "scope_note": "stale"}),
            encoding="utf-8",
        )
        old_ts = time.time() - 3600 * 5
        os.utime(stale_claim, (old_ts, old_ts))

        stale_ckpt = claude_dir / "checkpoint-oldpeer1.md"
        stale_ckpt.write_text("<!-- session: oldpeer1 -->\n", encoding="utf-8")
        very_old = time.time() - 86400 * 10
        os.utime(stale_ckpt, (very_old, very_old))

        agents_file = Path(tmp) / "active-agents.json"
        out = _invoke_session_start(str(root), conversation_id="fresh123-id", agents_file=agents_file)
        msg = (out.get("injectSteps") or [{}])[0].get("systemMessage", {}).get("systemMessage", "")
        assert "LIVE WORK-CLAIMS" not in msg, msg
        assert "checkpoint-oldpeer1.md" not in msg, msg
        assert "CHECKPOINT TARGET" in msg and "checkpoint-fresh123.md" in msg, msg
