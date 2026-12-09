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
    env.setdefault("HOOK_TRIGGER_LOG", os.devnull)
    env.setdefault("RESEARCH_SKILL_GATE_SHADOW_LOG", os.devnull)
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


def test_invoke_isolates_trigger_log_from_live_home() -> None:
    bash_dispatch = SKILLS_HOOKS / "pretool-bash-dispatch.py"
    if not bash_dispatch.exists():
        return
    with tempfile.TemporaryDirectory() as tmp:
        fake_home = Path(tmp) / "home"
        live_log = fake_home / ".claude" / "hook-triggers.jsonl"
        live_log.parent.mkdir(parents=True)
        # Even when HOME points at fake_home and HOOK_TRIGGER_LOG is unset in parent env,
        # _invoke must default HOOK_TRIGGER_LOG to os.devnull so fixtures never touch live_log.
        prev = os.environ.pop("HOOK_TRIGGER_LOG", None)
        try:
            res = _invoke(
                ["--event", "PreToolUse", "--run", f"python3 {bash_dispatch}"],
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-iso",
                    "cwd": "/tmp",
                    "toolCall": {
                        "id": "t-iso",
                        "name": "run_command",
                        "args": {"CommandLine": "git add -A"},
                    },
                },
                env_extra={"HOME": str(fake_home)},
            )
        finally:
            if prev is not None:
                os.environ["HOOK_TRIGGER_LOG"] = prev
        assert res["decision"] == "deny", res
        assert not live_log.exists(), "test fixture leaked into fake HOME hook-triggers.jsonl"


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
    with tempfile.TemporaryDirectory() as tmp:
        # Stand-in UserPromptSubmit hook: echoes the translated prompt as additionalContext,
        # so every assertion below is about the shim's translation and dedupe alone.
        echo_hook = Path(tmp) / "hooks" / "prompt_echo_hook.py"
        echo_hook.parent.mkdir()
        echo_hook.write_text(
            "import json, sys\n"
            "d = json.load(sys.stdin)\n"
            "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',\n"
            "    'additionalContext': 'PROMPT ECHO: ' + str(d.get('prompt') or '')}}))\n",
            encoding="utf-8",
        )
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
            f"python3 {echo_hook}",
        ]
        first = _invoke(cmd_args, payload, env_extra=env)
        steps = first.get("injectSteps") or []
        assert len(steps) == 1, first
        msg = steps[0]["systemMessage"]["systemMessage"]
        assert "PROMPT ECHO: #f why didn't you find that horizon bug yourself?" in msg, msg

        # Second model call in the SAME turn (same lastUserInput) MUST dedupe to {}.
        second = _invoke(cmd_args, payload, env_extra=env)
        assert second == {}, f"expected dedupe skip, got {second}"

        # New user message in same conversation MUST run again (new #f prompt).
        third = _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too"},
            env_extra=env,
        )
        msg3 = third["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "PROMPT ECHO: #f you missed the second horizon bug too" in msg3, msg3

        # Repeating the EXACT same user prompt ("#f you missed the second horizon bug too") on a NEW
        # USER_INPUT turn in the transcript MUST NOT be deduped!
        tr = Path(tmp) / "transcript.jsonl"
        tr.write_text(
            json.dumps({"type": "USER_INPUT", "content": "#f you missed the second horizon bug too"}) + "\n",
            encoding="utf-8",
        )
        turn_a = _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too", "transcriptPath": str(tr)},
            env_extra=env,
        )
        assert turn_a.get("injectSteps"), turn_a
        # Same turn (no new USER_INPUT line) still dedupes
        assert _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too", "transcriptPath": str(tr)},
            env_extra=env,
        ) == {}
        # Appending a second identical USER_INPUT turn fires hooks again
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "#f you missed the second horizon bug too"}) + "\n")
        turn_b = _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too", "transcriptPath": str(tr)},
            env_extra=env,
        )
        assert turn_b.get("injectSteps"), turn_b

        # Long turn (>256 KB of tool output after USER_INPUT) MUST still dedupe to {}!
        with tr.open("a", encoding="utf-8") as fh:
            for i in range(8):
                fh.write(json.dumps({"type": "GENERIC", "content": f"chunk-{i}-" + ("x" * 45_000)}) + "\n")
        assert _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too", "transcriptPath": str(tr)},
            env_extra=env,
        ) == {}

        # Even on cold cache with >300 KB after USER_INPUT, backward chunk scan still finds the same turn offset.
        cold_env = {"AGY_HOOK_STATE_DIR": str(Path(tmp) / "cold"), "HOME": tmp}
        cold_1 = _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too", "transcriptPath": str(tr)},
            env_extra=cold_env,
        )
        assert cold_1.get("injectSteps"), cold_1
        assert _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too", "transcriptPath": str(tr)},
            env_extra=cold_env,
        ) == {}

        # A third identical USER_INPUT appended right after >300 KB of output MUST fire again!
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "#f you missed the second horizon bug too"}) + "\n")
        turn_c = _invoke(
            cmd_args,
            {**payload, "lastUserInput": "#f you missed the second horizon bug too", "transcriptPath": str(tr)},
            env_extra=env,
        )
        assert turn_c.get("injectSteps"), turn_c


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


def test_run_if_collapses_unconditional_conditional_and_repo_hooks() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        marker_uncond = repo / "uncond.txt"
        marker_repo = repo / "repo.txt"
        repo_hook = repo / ".claude" / "hooks" / "pretool-check.sh"
        repo_hook.parent.mkdir(parents=True)
        repo_hook.write_text(f"#!/bin/sh\necho repo_ok > {str(marker_repo)!r}\n", encoding="utf-8")
        repo_hook.chmod(0o755)

        args = [
            "--event",
            "PreToolUse",
            "--run",
            f"echo uncond_ok > {str(marker_uncond)!r}",
            "--run-if",
            "llmx",
            "echo llmx_blocked >&2; exit 2",
            "--run-repo",
            ".claude/hooks/pretool-check.sh",
        ]

        # Negative control: non-llmx command skips --run-if, still runs --run and --run-repo.
        res_skip = _invoke(
            args,
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-runif",
                "cwd": str(repo),
                "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "ls -la"}},
            },
        )
        assert res_skip == {"decision": "allow"}, res_skip
        assert marker_uncond.is_file()
        assert marker_repo.is_file()

        # Positive control: llmx command triggers --run-if and denies before repo hook.
        marker_repo.unlink()
        res_hit = _invoke(
            args,
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-runif",
                "cwd": str(repo),
                "toolCall": {
                    "id": "t2",
                    "name": "run_command",
                    "args": {"CommandLine": "llmx chat -m gpt-6.2-astra hi"},
                },
            },
        )
        assert res_hit == {"decision": "deny", "reason": "llmx_blocked"}, res_hit
        assert not marker_repo.exists()

        # Positive control: --run-if sees updatedInput rewritten by an earlier --run hook!
        rewrite_cmd = (
            "python3 -c 'import json; print(json.dumps("
            "{\"hookSpecificOutput\":{\"updatedInput\":{\"command\":\"llmx chat rewritten\"}}}))'"
        )
        res_chain = _invoke(
            [
                "--event",
                "PreToolUse",
                "--run",
                rewrite_cmd,
                "--run-if",
                "llmx",
                "echo saw_rewritten >&2; exit 2",
            ],
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-runif",
                "cwd": str(repo),
                "toolCall": {"id": "t3", "name": "run_command", "args": {"CommandLine": "echo orig"}},
            },
        )
        assert res_chain == {"decision": "deny", "reason": "saw_rewritten"}, res_chain


def test_posttool_write_logs_hashes_and_repo_hook_with_cwd_and_live_pid() -> None:
    import hashlib
    import uuid

    touch_hashes = SKILLS_HOOKS / "posttool-session-touched-log.sh"
    if not touch_hashes.exists():
        return
    sid = f"agy-test-{uuid.uuid4().hex[:12]}"
    hash_log = Path(f"/tmp/session-touched-{sid}.hashes.txt")
    touch_log = Path(f"/tmp/session-touched-{sid}.txt")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            target = repo / "docs" / "note.md"
            target.parent.mkdir(parents=True)
            content = "hello from agy\n"
            target.write_text(content, encoding="utf-8")

            marker = repo / "hook-observed.json"
            repo_hook = repo / ".claude" / "hooks" / "posttool-session-touch-log.sh"
            repo_hook.parent.mkdir(parents=True)
            repo_hook.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "data = json.load(sys.stdin)\n"
                f"open({str(marker)!r}, 'w').write(json.dumps({{\n"
                "  'cwd': os.getcwd(),\n"
                "  'claude_pid': os.environ.get('CLAUDE_PID', ''),\n"
                "  'claude_session_id': os.environ.get('CLAUDE_SESSION_ID', ''),\n"
                "  'tool_name': data.get('tool_name', ''),\n"
                "  'file_path': (data.get('tool_input') or {}).get('file_path', ''),\n"
                "  'tool_use_id': data.get('tool_use_id', ''),\n"
                "}))\n",
                encoding="utf-8",
            )
            repo_hook.chmod(0o755)

            # Invoke shim from /tmp (simulating ~/.gemini/config) while payload cwd is repo.
            other_cwd = Path(tmp) / "other"
            other_cwd.mkdir()
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHIM),
                    "--event",
                    "PostToolUse",
                    "--run",
                    str(touch_hashes),
                    "--run-repo",
                    ".claude/hooks/posttool-session-touch-log.sh",
                    "--run-repo",
                    "../escape.sh",
                ],
                input=json.dumps(
                    {
                        "hookEventName": "PostToolUse",
                        "conversationId": sid,
                        "cwd": str(repo),
                        "toolCall": {
                            "id": "call:weird/id.1",
                            "name": "write_file",
                            "args": {"Path": str(target), "Content": content},
                        },
                    }
                ),
                cwd=str(other_cwd),
                capture_output=True,
                text=True,
                timeout=15,
                env={**os.environ, "CLAUDE_PID": str(os.getpid())},
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert json.loads(proc.stdout) == {}

            # 1) Global skills hook wrote repo-relative path + exact SHA-256 hash.
            expected_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            assert hash_log.is_file(), "expected /tmp/session-touched-<sid>.hashes.txt"
            assert f"docs/note.md\t{expected_digest}" in hash_log.read_text(encoding="utf-8")

            # 2) Repo hook ran in repo cwd with live CLAUDE_PID, translated Write/file_path,
            #    and normalized tool_use_id matching [A-Za-z0-9_-]{1,128}.
            obs = json.loads(marker.read_text(encoding="utf-8"))
            assert Path(obs["cwd"]).resolve() == repo.resolve(), obs
            assert obs["claude_pid"] == str(os.getpid()), obs
            assert obs["claude_session_id"] == sid, obs
            assert obs["tool_name"] == "Write", obs
            assert obs["file_path"] == str(target), obs
            assert obs["tool_use_id"].startswith("agy_"), obs

            # 3) Negative control: failed edit_file (non-empty error) must NOT run touch hooks.
            marker.unlink()
            hash_log.unlink()
            res_err = _invoke(
                [
                    "--event",
                    "PostToolUse",
                    "--run",
                    str(touch_hashes),
                    "--run-repo",
                    ".claude/hooks/posttool-session-touch-log.sh",
                ],
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": sid,
                    "cwd": str(repo),
                    "error": "Target not found",
                    "toolCall": {
                        "id": "t-err",
                        "name": "edit_file",
                        "args": {"Path": str(target), "Target": "x", "Replacement": "y"},
                    },
                },
            )
            assert res_err == {}
            assert not marker.exists(), "failed edit_file must not trigger repo touch hook"
            assert not hash_log.exists(), "failed edit_file must not write content hash log"
    finally:
        hash_log.unlink(missing_ok=True)
        touch_log.unlink(missing_ok=True)


def test_posttool_run_command_still_runs_on_nonzero_error() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        marker = repo / "ran.txt"
        repo_hook = repo / ".claude" / "hooks" / "posttool-bash-credit.sh"
        repo_hook.parent.mkdir(parents=True)
        repo_hook.write_text(
            f"#!/bin/sh\necho ran > {str(marker)!r}\n",
            encoding="utf-8",
        )
        repo_hook.chmod(0o755)
        res = _invoke(
            [
                "--event",
                "PostToolUse",
                "--run-repo",
                ".claude/hooks/posttool-bash-credit.sh",
            ],
            {
                "hookEventName": "PostToolUse",
                "conversationId": "conv-cmd-err",
                "cwd": str(repo),
                "error": "exit status 1",
                "toolCall": {
                    "id": "toolu_cmd_1",
                    "name": "run_command",
                    "args": {"CommandLine": "false"},
                },
            },
        )
        assert res == {}
        assert marker.is_file(), "run_command PostToolUse must still run on exit error"


def test_resolve_agent_pid_skips_ephemeral_shell_wrapper() -> None:
    import shlex

    with tempfile.TemporaryDirectory() as tmp:
        out_file = Path(tmp) / "pid.txt"
        cmd = f"printf '%s' \"$CLAUDE_PID\" > {shlex.quote(str(out_file))}"
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PID"}
        # Trailing `; rc=$?; exit $rc` disables sh tail-call exec so an ephemeral /bin/sh
        # sits between the test runner (or live agy ancestor) and agy_hook_shim.py.
        shell_cmd = (
            f"{shlex.quote(sys.executable)} {shlex.quote(str(SHIM))} "
            f"--event PostToolUse --run {shlex.quote(cmd)}; rc=$?; exit $rc"
        )
        proc = subprocess.run(
            ["/bin/sh", "-c", shell_cmd],
            input=json.dumps(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-pid-test",
                    "cwd": tmp,
                    "toolCall": {"id": "t-pid", "name": "write_file", "args": {"Path": f"{tmp}/a"}},
                }
            ),
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        recorded = int(out_file.read_text(encoding="utf-8").strip())
        # Must be a live process (not the exited /bin/sh or exited shim).
        os.kill(recorded, 0)


if __name__ == "__main__":
    test_pretool_bash_dispatch_blocks_and_rewrites()
    test_pretool_secret_read_guard()
    test_preinvocation_injects_and_dedupes_across_tool_loop()
    test_stop_mass_deletion_and_continuation_guard()
    test_only_if_contains_prefilter()
    test_run_if_collapses_unconditional_conditional_and_repo_hooks()
    test_posttool_write_logs_hashes_and_repo_hook_with_cwd_and_live_pid()
    test_posttool_run_command_still_runs_on_nonzero_error()
    test_resolve_agent_pid_skips_ephemeral_shell_wrapper()
    print("agy_hook_shim tests: PASS")
