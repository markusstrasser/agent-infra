#!/usr/bin/env python3
"""End-to-end positive and negative control tests for agy_hook_shim.py."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SHIM = SCRIPTS / "agy_hook_shim.py"
SKILLS_HOOKS = Path.home() / "Projects" / "skills" / "hooks"


def _invoke(
    args: list[str],
    payload: dict,
    *,
    env_extra: dict[str, str] | None = None,
) -> dict:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(SHIM), *args],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"shim must always exit 0, got {proc.returncode}: {proc.stderr}"
    return json.loads(proc.stdout)


def test_pretool_bash_dispatch_blocks_and_rewrites() -> None:
    bash_dispatch = SKILLS_HOOKS / "pretool-bash-dispatch.py"
    if not bash_dispatch.exists():
        return
    # Positive control: git add -A MUST be denied by pretool-bash-dispatch.py.
    res_block = _invoke(
        ["--event", "PreToolUse", "--run", f"python3 {bash_dispatch}"],
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-1",
            "cwd": "/tmp",
            "toolCall": {
                "id": "t1",
                "name": "run_command",
                "args": {"CommandLine": "git add -A"},
            },
        },
    )
    assert res_block["decision"] == "deny", res_block
    assert res_block.get("reason"), res_block

    # Negative control: harmless command allowed.
    res_ok = _invoke(
        ["--event", "PreToolUse", "--run", f"python3 {bash_dispatch}"],
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-1",
            "cwd": "/tmp",
            "toolCall": {
                "id": "t2",
                "name": "run_command",
                "args": {"CommandLine": "echo hello"},
            },
        },
    )
    assert res_ok["decision"] == "allow", res_ok


def test_pretool_secret_read_guard() -> None:
    guard = SKILLS_HOOKS / "pretool-secret-path-read-guard.py"
    if not guard.exists():
        return
    # Positive control: reading ~/.config/sops/age/keys.txt MUST be denied.
    res_deny = _invoke(
        ["--event", "PreToolUse", "--run", f"python3 {guard}"],
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-2",
            "cwd": "/tmp",
            "toolCall": {
                "id": "t3",
                "name": "read_file",
                "args": {"Path": str(Path.home() / ".config" / "sops" / "age" / "keys.txt")},
            },
        },
    )
    assert res_deny["decision"] == "deny", res_deny

    # Negative control: normal README allowed.
    res_allow = _invoke(
        ["--event", "PreToolUse", "--run", f"python3 {guard}"],
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-2",
            "cwd": "/tmp",
            "toolCall": {
                "id": "t4",
                "name": "read_file",
                "args": {"Path": "/tmp/README.md"},
            },
        },
    )
    assert res_allow["decision"] == "allow", res_allow


def test_preinvocation_injects_and_dedupes_across_tool_loop() -> None:
    reflex = SCRIPTS / "hooks" / "operator-catch-reflex.py"
    cont = SCRIPTS / "hooks" / "continuation-directive-guard.py"
    with tempfile.TemporaryDirectory() as tmp:
        env = {"AGY_HOOK_STATE_DIR": tmp, "HOME": tmp}
        payload = {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-dedupe-1",
            "cwd": tmp,
            "lastUserInput": "#f why didn't you find that horizon bug yourself?",
        }
        cmd_args = [
            "--event",
            "PreInvocation",
            "--run",
            f"python3 {cont}",
            "--run",
            f"python3 {reflex}",
        ]
        first = _invoke(cmd_args, payload, env_extra=env)
        steps = first.get("injectSteps") or []
        assert len(steps) == 1, first
        msg = steps[0]["systemMessage"]["systemMessage"]
        assert "OPERATOR-CATCH REFLEX" in msg, msg

        # Second model call in the SAME turn (same lastUserInput) MUST dedupe to {}.
        second = _invoke(cmd_args, payload, env_extra=env)
        assert second == {}, f"expected dedupe skip, got {second}"

        # New user message in same conversation MUST run again (continuation prompt).
        third = _invoke(
            cmd_args,
            {**payload, "lastUserInput": "Continue from where you left off"},
            env_extra=env,
        )
        msg3 = third["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "CONTINUATION DIRECTIVE" in msg3, msg3


def test_stop_mass_deletion_and_continuation_guard() -> None:
    stop_guard = SKILLS_HOOKS / "stop-mass-deletion-guard.py"
    if not stop_guard.exists():
        return
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
        for i in range(6):
            (Path(tmp) / f"f{i}.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=tmp, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp, check=True)
        for i in range(6):
            (Path(tmp) / f"f{i}.txt").unlink()

        # Positive control: >=5 unstaged tracked deletions -> decision="continue".
        res_warn = _invoke(
            ["--event", "Stop", "--run", f"python3 {stop_guard}"],
            {
                "hookEventName": "Stop",
                "conversationId": "conv-stop",
                "cwd": tmp,
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            },
        )
        assert res_warn.get("decision") == "continue", res_warn
        assert "MASS DELETION GUARD" in res_warn.get("reason", ""), res_warn

        # Re-entrancy control: continuationActive=True MUST return {} (no infinite loop).
        res_skip = _invoke(
            ["--event", "Stop", "--run", f"python3 {stop_guard}"],
            {
                "hookEventName": "Stop",
                "conversationId": "conv-stop",
                "cwd": tmp,
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": True,
            },
        )
        assert res_skip == {}, res_skip


def test_only_if_contains_prefilter() -> None:
    # A command that would fail/block if invoked is skipped when substring absent.
    res_skip = _invoke(
        [
            "--event",
            "PreToolUse",
            "--only-if-contains",
            "llmx",
            "--run",
            "echo blocked >&2; exit 2",
        ],
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-prefilter",
            "cwd": "/tmp",
            "toolCall": {"id": "t5", "name": "run_command", "args": {"CommandLine": "ls -la"}},
        },
    )
    assert res_skip == {"decision": "allow"}, res_skip

    res_hit = _invoke(
        [
            "--event",
            "PreToolUse",
            "--only-if-contains",
            "llmx",
            "--run",
            "echo blocked >&2; exit 2",
        ],
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-prefilter",
            "cwd": "/tmp",
            "toolCall": {
                "id": "t6",
                "name": "run_command",
                "args": {"CommandLine": "llmx chat -m gpt-6.2-astra hi"},
            },
        },
    )
    assert res_hit == {"decision": "deny", "reason": "blocked"}, res_hit


if __name__ == "__main__":
    test_pretool_bash_dispatch_blocks_and_rewrites()
    test_pretool_secret_read_guard()
    test_preinvocation_injects_and_dedupes_across_tool_loop()
    test_stop_mass_deletion_and_continuation_guard()
    test_only_if_contains_prefilter()
    print("agy_hook_shim tests: PASS")
