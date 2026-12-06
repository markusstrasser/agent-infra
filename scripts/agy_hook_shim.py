#!/usr/bin/env python3
"""agy_hook_shim.py — run Claude-dialect hooks natively inside Antigravity (`agy`).

Single-source parity layer mirroring `codex_hook_shim.py`: keeps every shared
hook script under `~/Projects/skills/hooks/` and `~/Projects/agent-infra/scripts/`
untouched while translating Antigravity's camelCase JSON contracts at runtime.

Event translations (`agy` <-> Claude):
  - PreToolUse    : `toolCall.{id,name,args}` -> `tool_name`, `tool_input`
                    (run_command->Bash, read_file->Read, write_file->Write,
                     edit_file->Edit, invoke_subagent->Agent);
                    exit-2 / decision=block -> `{"decision":"deny","reason":...}`;
                    updatedInput -> `{"decision":"allow","overwrite":...}`.
  - PostToolUse   : runs post-tool hooks in the payload workspace `cwd` with live
                    `CLAUDE_PID`; skips failed `write_file`/`edit_file` calls
                    (`error` non-empty); supports `--run-repo <relpath>` to invoke
                    executable repo-local `.claude/hooks/*` across checkouts and
                    linked worktrees without duplicating `.agents/hooks.json`.
  - PreInvocation : `lastUserInput` -> `UserPromptSubmit` (`prompt`/`user_message`),
                    deduped by `(conversationId, sha256(lastUserInput))` so prompt
                    hooks fire ONCE per new user message, not on every tool-loop
                    model call! `additionalContext` -> `injectSteps` systemMessage.
  - SessionStart  : runs startup hooks; stdout / `additionalContext` -> `injectSteps`.
  - Stop          : `continuationActive` -> `stop_hook_active`; skips non-normal
                    terminations; block/advisory -> `{"decision":"continue","reason":...}`.

Usage in `~/.gemini/config/hooks.json`:
    python3 /Users/alien/Projects/agent-infra/scripts/agy_hook_shim.py \
      --event PreInvocation \
      --run "python3 /Users/alien/Projects/agent-infra/scripts/gov_intake.py" \
      --run "python3 /Users/alien/Projects/agent-infra/scripts/hooks/continuation-directive-guard.py" \
      --run "python3 /Users/alien/Projects/agent-infra/scripts/hooks/operator-catch-reflex.py"

Fail-open by design: any internal shim failure emits a safe allow / `{}` and exits 0.
"""
# Gov-ID: hook:agy_hook_shim
# goal: share Claude/Codex hooks in Antigravity (agy) without duplicating scripts
# verifier: scripts/test_agy_hook_shim.py
# blast_radius: shared
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

_SAFE_TOOL_USE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_AGENT_PROCESS_NAMES = frozenset({"agy", "antigravity", "claude", "codex"})
_SHELL_PROCESS_NAMES = frozenset({"sh", "bash", "zsh", "dash", "fish"})

_TOOL_NAME_MAP = {
    "run_command": "Bash",
    "read_file": "Read",
    "write_file": "Write",
    "edit_file": "Edit",
    "invoke_subagent": "Agent",
}

_REASON_KEYS = (
    "reason",
    "permissionDecisionReason",
    "additionalContext",
    "message",
    "stopReason",
)


def _state_dir() -> Path:
    return Path(os.environ.get("AGY_HOOK_STATE_DIR", "/tmp/agy-hook-seen"))


def _scan_last_user_input(
    fh: Any, start: int, end: int, *, skip_first_partial: bool = False
) -> tuple[int, int]:
    """Scan `[start, end)` in binary file `fh` for the last complete USER_INPUT line.

    Returns `(last_user_offset, complete_end_offset)` where `complete_end_offset` is the
    byte offset after the last newline observed (so partial trailing lines are rescanned).
    """
    if start >= end:
        return -1, start
    fh.seek(start)
    if skip_first_partial and start > 0:
        # Advance to the next newline so we never split a line when starting mid-file.
        fh.readline()
    base = fh.tell()
    if base >= end:
        return -1, base
    data = fh.read(end - base)
    last_off = -1
    pos = 0
    complete_end = base
    for line in data.splitlines(keepends=True):
        if line.endswith(b"\n"):
            if b'"USER_INPUT"' in line and b'"type"' in line:
                last_off = base + pos
            complete_end = base + pos + len(line)
        pos += len(line)
    return last_off, complete_end


def _latest_user_turn_token(transcript_path: str, *, conversation_id: str = "") -> str:
    """Return a cheap per-turn token (byte offset of the latest USER_INPUT line) so repeating
    an identical prompt ('continue', 'continue') fires PreInvocation hooks on the new turn
    while multiple model calls within the same turn — including turns whose tool output
    exceeds 256 KB — still dedupe."""
    if not transcript_path:
        return ""
    p = Path(transcript_path)
    if not p.is_file():
        return ""
    try:
        size = p.stat().st_size
    except OSError:
        return ""

    safe_cid = "".join(c for c in (conversation_id or "default") if c.isalnum() or c in "-_")[:48] or "default"
    path_sig = hashlib.sha256(str(p).encode("utf-8", errors="replace")).hexdigest()[:10]
    cache_dir = _state_dir()
    cache_file = cache_dir / f"{safe_cid}-{path_sig}.turn.json"

    cached_scanned = -1
    cached_off = -1
    try:
        if cache_file.is_file():
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("path") == str(p):
                sc = int(raw.get("scanned_to", -1))
                lo = int(raw.get("last_off", -1))
                if 0 <= sc <= size and lo >= 0:
                    cached_scanned = sc
                    cached_off = lo
    except (OSError, ValueError):
        pass

    last_off = cached_off
    complete_end = cached_scanned
    chunk_size = 262_144
    max_backscan = 16 * 1024 * 1024
    try:
        with p.open("rb") as fh:
            if cached_scanned >= 0:
                if size == cached_scanned:
                    return str(cached_off)
                delta_off, complete_end = _scan_last_user_input(
                    fh, cached_scanned, size, skip_first_partial=False
                )
                if delta_off >= 0:
                    last_off = delta_off
            else:
                # Cold start or truncated file: scan backward in 256 KB windows until USER_INPUT is found.
                end = size
                floor = max(0, size - max_backscan)
                complete_end = size
                first_window = True
                while end > floor:
                    start = max(floor, end - chunk_size)
                    win_off, win_end = _scan_last_user_input(
                        fh, start, end, skip_first_partial=(start > 0)
                    )
                    if first_window:
                        complete_end = win_end
                        first_window = False
                    if win_off >= 0:
                        last_off = win_off
                        break
                    if start == 0:
                        break
                    # Overlap slightly so a line straddling the boundary isn't dropped.
                    end = min(end - 1, start + 4096)
    except OSError:
        return str(cached_off) if cached_off >= 0 else ""

    if last_off >= 0:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cache_dir / f".{cache_file.name}.{os.getpid()}.tmp"
            tmp.write_text(
                json.dumps({"path": str(p), "scanned_to": complete_end, "last_off": last_off}),
                encoding="utf-8",
            )
            tmp.replace(cache_file)
        except OSError:
            pass
        return str(last_off)
    return ""


def _dedupe_pre_invocation(
    conversation_id: str,
    last_user_input: str,
    cmd_sig: str,
    *,
    turn_token: str = "",
) -> bool:
    """Return True if this `(conversationId, turn_token, lastUserInput)` was already processed."""
    if os.environ.get("AGY_HOOK_NO_DEDUPE") == "1":
        return False
    if not last_user_input.strip():
        return True
    safe_cid = "".join(c for c in (conversation_id or "default") if c.isalnum() or c in "-_")[:64]
    key = hashlib.sha256(
        f"{cmd_sig}\n{turn_token}\n{last_user_input}".encode("utf-8", errors="replace")
    ).hexdigest()
    state_dir = _state_dir()
    state_file = state_dir / f"{safe_cid}-{cmd_sig[:12]}.hash"
    try:
        if state_file.exists() and state_file.read_text(encoding="utf-8").strip() == key:
            return True
        state_dir.mkdir(parents=True, exist_ok=True)
        state_file.write_text(key, encoding="utf-8")
    except OSError:
        return False
    return False


def _resolve_cwd(payload: dict[str, Any]) -> str:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str):
        return ws[0]
    return os.getcwd()


def _translate_tool_call(tool_call: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    raw_name = str(tool_call.get("name") or "")
    raw_args = tool_call.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    claude_name = _TOOL_NAME_MAP.get(raw_name, raw_name)
    if raw_name == "run_command":
        tool_input: dict[str, Any] = {"command": str(args.get("CommandLine") or "")}
    elif raw_name == "read_file":
        tool_input = {"file_path": str(args.get("Path") or "")}
    elif raw_name == "write_file":
        tool_input = {
            "file_path": str(args.get("Path") or ""),
            "content": str(args.get("Content") or ""),
        }
    elif raw_name == "edit_file":
        tool_input = {
            "file_path": str(args.get("Path") or ""),
            "old_string": str(args.get("Target") or ""),
            "new_string": str(args.get("Replacement") or ""),
        }
    elif raw_name == "invoke_subagent":
        tool_input = {
            "prompt": str(args.get("Prompt") or ""),
            "description": str(args.get("Role") or ""),
        }
    else:
        tool_input = dict(args)
    return claude_name, tool_input, raw_name


def _normalize_tool_use_id(raw_id: Any) -> str:
    text = str(raw_id or "").strip()
    if not text:
        return ""
    if _SAFE_TOOL_USE_ID_RE.fullmatch(text):
        return text
    return f"agy_{hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()[:32]}"


def _find_repo_root(start: str) -> Path | None:
    if not start:
        return None
    cur = Path(start)
    try:
        if not cur.exists():
            cur = cur.parent
        if cur.is_file():
            cur = cur.parent
        cur = cur.resolve()
    except OSError:
        return None
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _resolve_repo_hook(
    rel_hook: str,
    claude_env: dict[str, Any],
    raw_tool_name: str,
) -> tuple[str, str] | None:
    rel_path = Path(rel_hook)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        return None
    cwd = str(claude_env.get("cwd") or "")
    start = cwd
    if raw_tool_name in ("write_file", "edit_file"):
        tool_input = claude_env.get("tool_input")
        file_path = str(tool_input.get("file_path") or "") if isinstance(tool_input, dict) else ""
        if file_path:
            fp = Path(file_path)
            if not fp.is_absolute() and cwd:
                fp = Path(cwd) / fp
            start = str(fp.parent)
    repo_root = _find_repo_root(start)
    if repo_root is None and start != cwd:
        repo_root = _find_repo_root(cwd)
    if repo_root is None:
        return None
    try:
        hook_path = (repo_root / rel_path).resolve()
        if not hook_path.is_relative_to(repo_root):
            return None
    except OSError:
        return None
    if not hook_path.is_file() or not os.access(hook_path, os.X_OK):
        return None
    run_cwd = str(repo_root)
    if cwd and os.path.isdir(cwd):
        try:
            if Path(cwd).resolve().is_relative_to(repo_root):
                run_cwd = cwd
        except OSError:
            pass
    return shlex.quote(str(hook_path)), run_cwd


def _resolve_agent_pid() -> int:
    """Return the live host agent PID so PID-keyed trackers outlive this shim."""
    existing = os.environ.get("CLAUDE_PID", "").strip()
    if existing.isdigit() and int(existing) > 1:
        return int(existing)
    pid = os.getppid()
    first_ppid = pid
    non_shell_pid: int | None = None
    for _ in range(8):
        if pid <= 1:
            break
        try:
            proc = subprocess.run(
                ["ps", "-p", str(pid), "-o", "ppid=,comm="],
                capture_output=True,
                text=True,
                timeout=1,
                check=False,
            )
            line = (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            break
        if not line:
            break
        parts = line.split(None, 1)
        if len(parts) < 2:
            break
        try:
            parent_pid = int(parts[0])
        except ValueError:
            break
        comm = os.path.basename(parts[1].strip()).lstrip("-").lower()
        if comm in _AGENT_PROCESS_NAMES or comm.startswith(("agy-", "antigravity")):
            return pid
        if non_shell_pid is None and comm not in _SHELL_PROCESS_NAMES:
            non_shell_pid = pid
        if parent_pid == pid:
            break
        pid = parent_pid
    return non_shell_pid or first_ppid


def _to_claude_envelope(event: str, payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    session_id = str(
        payload.get("conversationId")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or "agy-session"
    )
    cwd = _resolve_cwd(payload)
    transcript = str(payload.get("transcriptPath") or "")
    last_input = str(payload.get("lastUserInput") or "")

    claude_event = "UserPromptSubmit" if event == "PreInvocation" else event
    env: dict[str, Any] = {
        "hook_event_name": claude_event,
        "session_id": session_id,
        "cwd": cwd,
        "transcript_path": transcript,
    }
    raw_tool_name = ""
    if event in ("PreToolUse", "PostToolUse"):
        tc = payload.get("toolCall")
        tc_dict = tc if isinstance(tc, dict) else {}
        claude_name, tool_input, raw_tool_name = _translate_tool_call(tc_dict)
        env["tool_name"] = claude_name
        env["tool_input"] = tool_input
        env["tool_use_id"] = _normalize_tool_use_id(tc_dict.get("id"))
        if event == "PostToolUse" and "error" in payload:
            env["error"] = payload.get("error")
    elif event == "PreInvocation":
        env["prompt"] = last_input
        env["user_message"] = last_input
    elif event == "Stop":
        env["stop_hook_active"] = bool(payload.get("continuationActive", False))
        env["stop_reason"] = str(payload.get("terminationReason") or "")
    return env, raw_tool_name


def _parse_json_maybe(text: str) -> dict[str, Any] | None:
    s = text.strip()
    if not s or not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _extract_reason(stdout: str, stderr: str) -> str:
    obj = _parse_json_maybe(stdout)
    if obj:
        for k in _REASON_KEYS:
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        hs = obj.get("hookSpecificOutput")
        if isinstance(hs, dict):
            for k in _REASON_KEYS:
                v = hs.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    if stderr.strip():
        return stderr.strip()
    return stdout.strip()


def _extract_advisory(stdout: str, allow_plain_text: bool) -> str:
    text = stdout.strip()
    if not text:
        return ""
    obj = _parse_json_maybe(text)
    if obj is None:
        return text if allow_plain_text else ""
    parts: list[str] = []
    hs = obj.get("hookSpecificOutput")
    if isinstance(hs, dict):
        ac = hs.get("additionalContext")
        if isinstance(ac, str) and ac.strip():
            parts.append(ac.strip())
    for k in ("additionalContext", "systemMessage", "reason"):
        v = obj.get(k)
        if isinstance(v, str) and v.strip() and v.strip() not in parts:
            parts.append(v.strip())
    return "\n".join(parts)


def _map_updated_input_to_overwrite(raw_tool_name: str, updated: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if raw_tool_name == "run_command" and isinstance(updated.get("command"), str):
        out["CommandLine"] = updated["command"]
    elif raw_tool_name in ("read_file", "write_file", "edit_file") and isinstance(
        updated.get("file_path"), str
    ):
        out["Path"] = updated["file_path"]
    return out


def _run_hook(
    cmd: str,
    claude_env: dict[str, Any],
    timeout_s: float,
    *,
    run_cwd: str | None = None,
    agent_pid: int | None = None,
) -> tuple[int, str, str]:
    sub_env = os.environ.copy()
    sub_env["CLAUDE_SESSION_ID"] = str(claude_env.get("session_id") or "")
    if "tool_name" in claude_env:
        sub_env["CLAUDE_TOOL_NAME"] = str(claude_env["tool_name"])
    if agent_pid and agent_pid > 1:
        sub_env["CLAUDE_PID"] = str(agent_pid)
    effective_cwd = run_cwd if (run_cwd and os.path.isdir(run_cwd)) else None
    if effective_cwd:
        sub_env["CLAUDE_PROJECT_DIR"] = effective_cwd
    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(claude_env),
            text=True,
            capture_output=True,
            shell=True,
            executable="/bin/bash",
            cwd=effective_cwd,
            timeout=timeout_s,
            env=sub_env,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError):
        return 0, "", ""


def handle(
    event: str,
    commands: list[str],
    payload: dict[str, Any],
    *,
    conditional_commands: list[tuple[str, str]] | None = None,
    repo_hooks: list[str] | None = None,
    only_if_contains: str = "",
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    conditional_list = [(str(sub), str(cmd)) for sub, cmd in (conditional_commands or []) if cmd]
    repo_hook_list = list(repo_hooks or [])
    if not commands and not conditional_list and not repo_hook_list:
        return {"decision": "allow"} if event == "PreToolUse" else {}

    if event == "PreInvocation":
        cmd_sig = hashlib.sha256(
            "\0".join([*commands, *(f"{s}:{c}" for s, c in conditional_list), *repo_hook_list]).encode("utf-8")
        ).hexdigest()
        turn_token = _latest_user_turn_token(
            str(payload.get("transcriptPath") or payload.get("transcript_path") or ""),
            conversation_id=str(payload.get("conversationId") or ""),
        )
        if _dedupe_pre_invocation(
            str(payload.get("conversationId") or ""),
            str(payload.get("lastUserInput") or ""),
            cmd_sig,
            turn_token=turn_token,
        ):
            return {}

    if event == "Stop":
        if payload.get("continuationActive"):
            return {}
        term = str(payload.get("terminationReason") or "NO_TOOL_CALL")
        if term and term != "NO_TOOL_CALL":
            return {}

    claude_env, raw_tool_name = _to_claude_envelope(event, payload)

    if (
        event == "PostToolUse"
        and raw_tool_name in ("write_file", "edit_file")
        and str(payload.get("error") or "").strip()
    ):
        return {}

    if only_if_contains and event == "PreToolUse":
        haystack = json.dumps(claude_env.get("tool_input") or {}, ensure_ascii=False).lower()
        if only_if_contains.lower() not in haystack:
            return {"decision": "allow"}

    default_cwd = str(claude_env.get("cwd") or "")
    if not (default_cwd and os.path.isdir(default_cwd)):
        default_cwd = None
    steps: list[tuple[str, str | None, str]] = [(cmd, default_cwd, "") for cmd in commands]
    for req_substr, cmd in conditional_list:
        steps.append((cmd, default_cwd, req_substr))
    for rel_hook in repo_hook_list:
        resolved = _resolve_repo_hook(rel_hook, claude_env, raw_tool_name)
        if resolved is not None:
            steps.append((resolved[0], resolved[1], ""))

    if not steps:
        return {"decision": "allow"} if event == "PreToolUse" else {}

    agent_pid: int | None = None
    advisories: list[str] = []
    overwrite: dict[str, Any] = {}

    for cmd, run_cwd, req_substr in steps:
        if req_substr and event == "PreToolUse":
            haystack = json.dumps(claude_env.get("tool_input") or {}, ensure_ascii=False).lower()
            if req_substr.lower() not in haystack:
                continue
        if agent_pid is None:
            agent_pid = _resolve_agent_pid()
        rc, stdout, stderr = _run_hook(
            cmd,
            claude_env,
            timeout_s,
            run_cwd=run_cwd,
            agent_pid=agent_pid,
        )
        obj = _parse_json_maybe(stdout)
        hs = obj.get("hookSpecificOutput") if isinstance(obj, dict) else None

        if event == "PreToolUse":
            is_deny = (
                rc == 2
                or (isinstance(obj, dict) and obj.get("decision") in ("block", "deny"))
                or (isinstance(hs, dict) and hs.get("permissionDecision") == "deny")
            )
            if is_deny:
                reason = _extract_reason(stdout, stderr) or "Blocked by PreToolUse hook."
                return {"decision": "deny", "reason": reason}
            if isinstance(hs, dict) and isinstance(hs.get("updatedInput"), dict):
                upd = hs["updatedInput"]
                mapped = _map_updated_input_to_overwrite(raw_tool_name, upd)
                if mapped:
                    overwrite.update(mapped)
                    # Chain mutation into subsequent commands in the same shim call.
                    if "command" in upd and isinstance(claude_env.get("tool_input"), dict):
                        claude_env["tool_input"]["command"] = upd["command"]
            adv = _extract_advisory(stdout, allow_plain_text=False)
            if adv:
                advisories.append(adv)
        elif event in ("PreInvocation", "SessionStart"):
            adv = _extract_advisory(stdout, allow_plain_text=True)
            if adv:
                advisories.append(adv)
        elif event == "Stop":
            is_block = rc == 2 or (isinstance(obj, dict) and obj.get("decision") == "block")
            adv = _extract_advisory(stdout, allow_plain_text=False)
            if is_block:
                reason = _extract_reason(stdout, stderr) or "Blocked by Stop hook."
                return {"decision": "continue", "reason": reason}
            if adv:
                advisories.append(adv)

    if event == "PreToolUse":
        out: dict[str, Any] = {"decision": "allow"}
        if overwrite:
            out["overwrite"] = overwrite
        if advisories:
            out["reason"] = "\n\n".join(advisories)
        return out

    if event in ("PreInvocation", "SessionStart"):
        if not advisories:
            return {}
        return {
            "injectSteps": [
                {"systemMessage": {"systemMessage": "\n\n".join(advisories)}}
            ]
        }

    if event == "Stop":
        if advisories:
            return {"decision": "continue", "reason": "\n\n".join(advisories)}
        return {}

    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Claude-dialect hooks under agy.")
    parser.add_argument(
        "--event",
        default="",
        help="Override hookEventName (PreToolUse, PostToolUse, PreInvocation, SessionStart, Stop).",
    )
    parser.add_argument(
        "--run",
        action="append",
        default=[],
        help="Claude-dialect hook command to run (may be repeated).",
    )
    parser.add_argument(
        "--run-if",
        nargs=2,
        action="append",
        default=[],
        metavar=("SUBSTR", "CMD"),
        help="For PreToolUse: run CMD only when SUBSTR appears in translated tool_input (may be repeated).",
    )
    parser.add_argument(
        "--run-repo",
        action="append",
        default=[],
        help="Repo-relative executable hook path to run when present in the target git repo.",
    )
    parser.add_argument(
        "--only-if-contains",
        default="",
        help="For PreToolUse: fast-skip unless substring appears in translated tool_input.",
    )
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}

    event = args.event or str(payload.get("hookEventName") or "")
    try:
        result = handle(
            event,
            args.run,
            payload,
            conditional_commands=[(s, c) for s, c in args.run_if],
            repo_hooks=args.run_repo,
            only_if_contains=args.only_if_contains,
            timeout_s=args.timeout,
        )
    except Exception:  # noqa: BLE001 — fail-open boundary
        result = {"decision": "allow"} if event == "PreToolUse" else {}

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
