#!/usr/bin/env python3
"""pretool-circuit-breaker.py — mechanical PreToolUse circuit breakers (STOP, ML spend gate, tool-neglect detector, 3-strike CLI --help, polling).

Stdlib-only, zero-LLM, fail-open on internal errors, zero subprocesses on happy path.
Supports both Claude Code (`--dialect claude`, exit 2 + stderr on deny,
`hookSpecificOutput.additionalContext` on advisory) and Antigravity (`--dialect agy`,
exit 0 + `{"decision":"deny"|"allow","reason":...}` plus one-shot PreInvocation
`systemMessage` handoff via `transcript-telemetry-alarm.py`).

Five deterministic circuit breakers / detectors (Fable A9 & #105 remediation):
  1. Mid-turn STOP file: checks `~/.claude/STOP/{session_id, session_id[:8], project_slug}`
     on EVERY PreToolUse; if present, immediately denies with the STOP file's text.
     Unconditional (never disabled by `.claude/telemetry-alarm-off`).
  2. Artifact-keyed Pre-Spend ML Diagnostic Gate (`ml_diag_gate.py`): intercepts live paid
     `modal run` ML training launches (`modal_ppo.py`, `train*.py`, etc. without `--dry-run`,
     `--eval-only`, `--allow-unverified-smoke`, `--smoke`, or `--max-dollars <= 0.50`) and
     requires (a) fresh proof artifacts for any `required_before_paid: true` tool in the repo's
     optional `tools/canonical_tools.json` (or `.claude/canonical-tools.json`), and (b) a fresh
     (<48h) SHA-256-verified `ml-diag-receipt/2` JSON receipt keyed by `(git_sha, config_hash)`
     (`~/.cache/<project>/diag-receipt-<sha>-<cfg>.json` or repo-local) with verified
     `evidence.{diagnose_report,eval_report}` digests, `prereg`, `frontier_refs`, and finite
     non-null metrics. Unconditional; corrupt, non-dict, oversized, or deeply-nested receipts are denied.
  3. Canonical-Tool Neglect & Scratch-Bypass Detector (`ml_diag_gate.py`): when a repo declares
     `tools/canonical_tools.json` or `.claude/canonical-tools.json`, warns (advisory-only, never
     deadlocks) on `write_file`/`edit_file` to `scratch/*.py` or inline `python -c` / heredoc
     matching `scratch_bypass_patterns` while a referenced canonical tool is stale/unused.
     Zero-cost no-op on repos without a manifest.
  4. 3-strike CLI `--help` guard: tracks consecutive non-zero exits of `cloud.py`,
     `land.py`, `modal`, `cargo`, and `git` via an O(delta) transcript cursor
     (separate state dir from `transcript-telemetry-alarm.py` so cursors never race).
     Blocks the 4th consecutive attempt of the same CLI until `<tool> --help` / `-h` / `help`
     is run (which is always allowed and unlocks the CLI). Resets on exit 0 or new user turn;
     exempts normal edit->`cargo test` TDD loops (unless CLI usage error) and benign exit-1
     `git` predicates (`git grep`, `git diff --quiet`, `git check-ignore`, `git merge-base --is-ancestor`).
  5. `manage_task(Action="status")` & sentinel `Read` polling breakers:
     (a) blocks >=2 `manage_task(Action="status")` polls on the same `TaskId` within 90s
         across an uninterrupted poll/wait streak (not bypassed by round-robin polling or
         `manage_task(list)`, `schedule`, `manage_subagents`, `read_board`, `swarm_wait`,
         or pure `sleep N` commands), plus a 3/5m sliding-window cap per `TaskId`;
     (b) blocks repeated `Read`/`read_file` polling on unchanged sentinel/status/missing
         files (`ENOENT`, or `<16KB` non-source `.done`/`.status`/`.pid`/`.lock`/`.log`/
         `.json`/`.jsonl`/`.tsv`/`ACTIVE`/`STOP`/`READY`/`HEARTBEAT`) using `(dev, ino,
         mtime_ns, ctime_ns, size)` fingerprints (>=2 consecutively within 90s or >=4 in
         5m), isolated per `agent_id`, with lazy transcript sync on compaction/human turn.
"""
# Gov-ID: hook:pretool-circuit-breaker
# goal: halt runaway agents mid-turn via STOP files, gate paid ML training on sha256-verified ml-diag-receipt/2 + canonical tools, warn on scratch bypasses, block 4th CLI guess until --help, and stop manage_task polling loops
# verifier: scripts/hooks/test_pretool_circuit_breaker.py
# blast_radius: shared
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any

_HOOK_DIR = Path(__file__).resolve().parent
if str(_HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOK_DIR))

from cli_breaker_lib import (
    CLI_HELP_HINTS,
    TRACKED_CLIS,
    detect_bare_arena_cargo,
    extract_tracked_cli,
    extract_tracked_clis,
    is_benign_git_predicate,
    is_clear_stop_only_cmd,
    is_cli_help_cmd,
    is_cli_usage_error,
    is_lldb_cmd,
    resolve_project_slug,
    slug,
    unquote_json_str,
)

CLI_ERR_STRIKE_LIMIT = 3
POLL_WINDOW_S = 90.0
POLL_RATE_WINDOW_S = 300.0
POLL_RATE_MAX = 3
INITIAL_TAIL_BYTES = 131_072
MID_SESSION_ATTACH_BYTES = 16_384

_BG_START_RE = re.compile(
    r"Tool is running as a background task with task id:\s*([A-Za-z0-9._/-]+)(?:\s+Task Description:\s*(.*))?",
    re.DOTALL,
)
_BG_DONE_RE = re.compile(r'Task id "([^"]+)" finished with result:')
_EXIT_CODE_RE = re.compile(r"^(?:Command exited with code|Exit code)\s+(\d+)\.?\s*$", re.IGNORECASE | re.MULTILINE)
_GIT_FATAL_RE = re.compile(r"\bfatal:|\busage:", re.IGNORECASE)
_STOP_WRITER_RE = re.compile(r"^STOP\s*\([^)]*\bfrom\s+([A-Za-z0-9._-]+)\):", re.IGNORECASE)
_STOP_EXEMPT_TOOLS = frozenset({"read_board", "post_message", "swarm_wait", "send_message", "SendMessage"})
_POLL_NON_WORK_TOOLS = frozenset({"manage_subagents", "schedule", "read_board", "swarm_wait"})
_PURE_SLEEP_RE = re.compile(r"^\s*sleep\s+\d+(?:\.\d+)?\s*;?\s*$")
_SENTINEL_MAX_BYTES = 16_384
_SENTINEL_EXTS = frozenset({".done", ".status", ".pid", ".lock", ".log", ".json", ".jsonl", ".tsv"})
_SENTINEL_NAMES = frozenset({"ACTIVE", "STOP", "STATUS", "READY", "HEARTBEAT"})
_NONLOCAL_MOUNT_PREFIXES = ("/net/", "/mnt/", "/Network/")
_GENERIC_WRITERS = frozenset({"operator", "agent", "user", "human"})


def _stop_dir() -> Path:
    return Path(os.environ.get("AGENT_STOP_DIR", Path.home() / ".claude" / "STOP"))


def _state_dir() -> Path:
    return Path(os.environ.get("PRETOOL_BREAKER_STATE_DIR", "/tmp/pretool-circuit-breaker"))


def _state_file(sid_key: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", sid_key)[:32] or "default"
    return _state_dir() / f"{safe}.json"


def _default_state() -> dict[str, Any]:
    return {
        "offset": -1,
        "bg_starts": {},
        "pending_tools": [],
        "last_cmd": "",
        "claude_tool_starts": {},
        "cli_streaks": {},
        "cli_edited_since": {},
        "poll_streak_tasks": {},
        "task_poll_ts": {},
        "read_poll_streak": {},
        "read_poll_ts": {},
    }


def _load_state(sid_key: str) -> tuple[dict[str, Any], bool]:
    p = _state_file(sid_key)
    base = _default_state()
    if not p.is_file():
        return base, False
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base.update(raw)
            return base, True
    except (OSError, ValueError):
        pass
    return base, False


def _save_state(sid_key: str, state: dict[str, Any]) -> None:
    d = _state_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        if len(state.get("pending_tools") or []) > 64:
            state["pending_tools"] = state["pending_tools"][-64:]
        if len(state.get("bg_starts") or {}) > 64:
            keys = list(state["bg_starts"].keys())[-64:]
            state["bg_starts"] = {k: state["bg_starts"][k] for k in keys}
        if len(state.get("claude_tool_starts") or {}) > 64:
            keys = list(state["claude_tool_starts"].keys())[-64:]
            state["claude_tool_starts"] = {k: state["claude_tool_starts"][k] for k in keys}
        if len(state.get("poll_streak_tasks") or {}) > 64:
            keys = list(state["poll_streak_tasks"].keys())[-64:]
            state["poll_streak_tasks"] = {k: state["poll_streak_tasks"][k] for k in keys}
        if len(state.get("task_poll_ts") or {}) > 64:
            keys = list(state["task_poll_ts"].keys())[-64:]
            state["task_poll_ts"] = {k: state["task_poll_ts"][k] for k in keys}
        if len(state.get("read_poll_streak") or {}) > 64:
            keys = list(state["read_poll_streak"].keys())[-64:]
            state["read_poll_streak"] = {k: state["read_poll_streak"][k] for k in keys}
        if len(state.get("read_poll_ts") or {}) > 64:
            keys = list(state["read_poll_ts"].keys())[-64:]
            state["read_poll_ts"] = {k: state["read_poll_ts"][k] for k in keys}
        p = _state_file(sid_key)
        tmp = p.parent / f".{p.name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


# ── Breaker 1: STOP-file mid-turn halt ────────────────────────────────────────

def check_stop_file(
    session_id: str, cwd: str, *, tool_name: str = "", tool_args: dict[str, Any] | None = None
) -> str | None:
    """If `~/.claude/STOP/{session_id, session_id[:8], project_slug}` exists, return deny reason.

    Exempts coordination/parking tools (`read_board`, `post_message`, `swarm_wait`, `send_message`, `SendMessage`),
    single-segment `session-state-refresh.py --clear-stop <target>` commands, and the originating
    writer session on project-level (non-session-targeted) STOP files to prevent self-deadlock.
    """
    if tool_name in _STOP_EXEMPT_TOOLS:
        return None
    if tool_name in ("run_command", "Bash") and isinstance(tool_args, dict):
        cmd = str(tool_args.get("CommandLine") or tool_args.get("command") or "")
        if is_clear_stop_only_cmd(cmd):
            return None

    stop_dir = _stop_dir()
    if not stop_dir.is_dir():
        return None
    try:
        entries = {p.name: p for p in stop_dir.iterdir() if p.is_file() and not p.name.startswith(".")}
    except OSError:
        return None
    if not entries:
        return None

    session_keys: set[str] = set()
    candidates: list[str] = []
    safe_full = ""
    if session_id:
        safe_full = re.sub(r"[^a-zA-Z0-9._-]", "", session_id)[:64]
        if safe_full:
            candidates.append(safe_full)
            session_keys.add(safe_full)
        if len(safe_full) >= 8 and safe_full[:8] not in candidates:
            candidates.append(safe_full[:8])
            session_keys.add(safe_full[:8])
    if cwd:
        proj = resolve_project_slug(cwd)
        if proj and proj != "default" and proj not in candidates:
            candidates.append(proj)
        leaf = slug(Path(cwd).name)
        if leaf and leaf != "default" and leaf not in candidates:
            candidates.append(leaf)

    for key in candidates:
        path = entries.get(key)
        if path is None:
            continue
        try:
            note = path.read_text(encoding="utf-8", errors="replace").strip()[:1000]
        except OSError:
            note = ""
        # On project-level STOP files, do not self-deadlock the session that wrote it.
        if key not in session_keys and safe_full and note:
            mw = _STOP_WRITER_RE.match(note)
            if mw:
                writer = mw.group(1).strip()
                if writer.lower() not in _GENERIC_WRITERS and (
                    writer == safe_full or (len(safe_full) >= 8 and writer == safe_full[:8])
                ):
                    continue
        if not note:
            note = "STOP file present — halt work immediately and await operator instructions."
        return (
            f"BLOCKED: STOP circuit breaker ({path}): {note}\n"
            "Halt immediately — report status via post_message/reply and park (swarm_wait / end turn). "
            f"To lift this STOP: `rm {path}` or "
            f"`python3 ~/Projects/agent-infra/scripts/hooks/session-state-refresh.py --clear-stop {key}`."
        )
    return None


# ── Breaker 2: O(delta) transcript sync for 3-strike CLI --help guard ─────────

def _read_new_lines(transcript: Path, prev_offset: int) -> tuple[list[dict[str, Any]], int]:
    if not transcript.is_file():
        return [], prev_offset
    try:
        size = transcript.stat().st_size
    except OSError:
        return [], prev_offset

    discard_partial = False
    if prev_offset < 0:
        start = max(0, size - INITIAL_TAIL_BYTES)
        discard_partial = start > 0
    elif size < prev_offset:
        start = 0
    elif size == prev_offset:
        return [], prev_offset
    else:
        start = prev_offset

    try:
        with transcript.open("rb") as fh:
            fh.seek(start)
            if discard_partial:
                fh.readline()
            raw = fh.read()
            new_offset = fh.tell()
    except OSError:
        return [], prev_offset

    objs: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                objs.append(obj)
        except ValueError:
            continue
    return objs, new_offset


def _mark_all_clis_edited(state: dict[str, Any]) -> None:
    edited = state.setdefault("cli_edited_since", {})
    for c in TRACKED_CLIS:
        edited[c] = True


def _record_cli_result(cmd: str, exit_code: int, output: str, state: dict[str, Any]) -> None:
    # Chains with >1 distinct tracked CLI (e.g. `git diff && cargo nextest`) are ambiguous:
    # never misattribute a downstream failure to an upstream CLI.
    cli = extract_tracked_cli(cmd)
    if cli is None:
        return
    streaks = state["cli_streaks"]
    edited = state["cli_edited_since"]
    if is_cli_help_cmd(cmd, cli) or exit_code == 0:
        streaks[cli] = 0
        edited[cli] = False
        return
    if cli == "git" and is_benign_git_predicate(cmd, exit_code) and not _GIT_FATAL_RE.search(output[:500]):
        return
    if edited.get(cli) and not is_cli_usage_error(output):
        # Normal edit -> test/land/commit fix cycle (non-usage error): hold streak at 1 instead of locking out.
        streaks[cli] = 1
        edited[cli] = False
        return
    streaks[cli] = int(streaks.get(cli) or 0) + 1
    edited[cli] = False


def _extract_claude_result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [str(item.get("text") or "") for item in content if isinstance(item, dict)]
        return "\n".join(parts)
    return ""


def _process_agy_event(o: dict[str, Any], state: dict[str, Any]) -> None:
    t = o.get("type")
    c = o.get("content") if isinstance(o.get("content"), str) else ""

    if t == "USER_INPUT":
        if "<USER_REQUEST>" in c:
            state["cli_streaks"] = {}
            state["cli_edited_since"] = {}
            state["poll_streak_tasks"] = {}
            state["task_poll_ts"] = {}
            state["read_poll_streak"] = {}
            state["read_poll_ts"] = {}
        return

    if t == "PLANNER_RESPONSE":
        tcs = o.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            batch: list[list[str]] = []
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                cmd = ""
                if name == "run_command":
                    cmd = unquote_json_str(args.get("CommandLine") or args.get("toolSummary") or "")
                    state["last_cmd"] = cmd
                    for cli in extract_tracked_clis(cmd):
                        if is_cli_help_cmd(cmd, cli):
                            state["cli_streaks"][cli] = 0
                            state["cli_edited_since"][cli] = False
                elif name in ("write_file", "edit_file"):
                    _mark_all_clis_edited(state)
                batch.append([name, cmd])
            state["pending_tools"] = batch
        return

    if t == "GENERIC":
        pending = state.get("pending_tools")
        slot = pending.pop(0) if isinstance(pending, list) and pending else None
        if slot is not None:
            tool_name = str(slot[0] or "")
            cmd = str(slot[1] or "")
            if tool_name != "run_command":
                return  # Never parse read_file / read_board / edit_file output as shell results.
        else:
            # Orphan GENERIC (no preceding PLANNER_RESPONSE, e.g. synthetic test or mid-turn attach).
            cmd = str(state.get("last_cmd") or "")

        head_lines = "\n".join(c.splitlines()[:3])
        if "Tool is running as a background task" in head_lines:
            m = _BG_START_RE.search(c[:500])
            if m:
                tid = m.group(1)
                raw_desc = (m.group(2) or "").strip()
                desc = (raw_desc.splitlines() or [""])[0].strip()
                state["bg_starts"][tid] = cmd or desc
            return
        m_exit = _EXIT_CODE_RE.search(c[:800])
        if m_exit:
            code = int(m_exit.group(1))
            _record_cli_result(cmd, code, c, state)
        return

    if t == "SYSTEM_MESSAGE" and "finished with result:" in c:
        m = _BG_DONE_RE.search(c)
        if not m:
            return
        tid = m.group(1)
        cmd = str(state["bg_starts"].pop(tid, "") or "")
        m_exit = _EXIT_CODE_RE.search(c[:800])
        if cmd and m_exit:
            _record_cli_result(cmd, int(m_exit.group(1)), c, state)


def _process_claude_event(
    o: dict[str, Any], state: dict[str, Any], *, allow_sidechain: bool = False
) -> None:
    if o.get("isSidechain") and not allow_sidechain:
        return
    t = o.get("type")
    if t == "system":
        if o.get("subtype") == "compact_boundary":
            state["read_poll_streak"] = {}
            state["read_poll_ts"] = {}
        return
    msg = o.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None

    if t == "assistant" and isinstance(content, list):
        for b in content:
            if not isinstance(b, dict) or b.get("type") != "tool_use":
                continue
            name = str(b.get("name") or "")
            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
            if name == "Bash":
                cmd = _normalize_shell_cmd(inp.get("command"))
                tid = str(b.get("id") or "")
                if tid:
                    state["claude_tool_starts"][tid] = cmd
                for cli in extract_tracked_clis(cmd):
                    if is_cli_help_cmd(cmd, cli):
                        state["cli_streaks"][cli] = 0
                        state["cli_edited_since"][cli] = False
            elif name in ("Write", "Edit", "MultiEdit"):
                _mark_all_clis_edited(state)
        return

    if t == "user":
        if o.get("isCompactSummary"):
            state["read_poll_streak"] = {}
            state["read_poll_ts"] = {}
            return
        if isinstance(content, list):
            has_tool_result = False
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_result":
                    continue
                has_tool_result = True
                tid = str(b.get("tool_use_id") or "")
                cmd = str(state["claude_tool_starts"].pop(tid, "") or "")
                if not cmd:
                    continue
                out_text = _extract_claude_result_text(b)
                if b.get("is_error"):
                    if "BLOCKED:" in out_text[:300] or "PreToolUse" in out_text[:300]:
                        continue
                    m_exit = _EXIT_CODE_RE.search(out_text[:400])
                    code = int(m_exit.group(1)) if m_exit else 1
                    _record_cli_result(cmd, code, out_text, state)
                else:
                    _record_cli_result(cmd, 0, out_text, state)
            if not has_tool_result and not o.get("isMeta"):
                state["cli_streaks"] = {}
                state["cli_edited_since"] = {}
                state["poll_streak_tasks"] = {}
                state["task_poll_ts"] = {}
                state["read_poll_streak"] = {}
                state["read_poll_ts"] = {}
        elif isinstance(content, str) and not o.get("isMeta"):
            state["cli_streaks"] = {}
            state["cli_edited_since"] = {}
            state["poll_streak_tasks"] = {}
            state["task_poll_ts"] = {}
            state["read_poll_streak"] = {}
            state["read_poll_ts"] = {}


def _resolve_effective_transcript(
    transcript_path: str, agent_id: str, *, agent_transcript_path: str = ""
) -> tuple[str, bool]:
    """Return `(effective_transcript_path, allow_sidechain)` for main vs subagent hooks.

    Claude Code passes the parent session's `transcript_path` even for subagent PreToolUse
    calls (`agent_id` set). Syncing the parent transcript into a subagent's breaker state
    makes the subagent blind to its own CLI exit codes and inherit parent failures.
    Subagent JSONLs live under `<session_dir>/subagents/agent-<agent_id>.jsonl` and mark
    every event `isSidechain: true`, so we resolve that file and allow sidechain events.
    """
    if not agent_id:
        return transcript_path, False
    if agent_transcript_path:
        return agent_transcript_path, True
    if transcript_path:
        tp = Path(transcript_path)
        clean_aid = agent_id[6:] if agent_id.startswith("agent-") else agent_id
        for cand in (
            tp.parent / tp.stem / "subagents" / f"agent-{clean_aid}.jsonl",
            tp.parent / tp.stem / f"agent-{clean_aid}.jsonl",
        ):
            if cand.is_file():
                return str(cand), True
    # Subagent transcript not created yet: stay isolated rather than syncing parent's transcript.
    return "", True


def _sync_transcript(
    transcript_path: str, state: dict[str, Any], *, allow_sidechain: bool = False
) -> bool:
    if not transcript_path:
        return False
    transcript = Path(transcript_path)
    prev_offset = int(state.get("offset", -1))
    objs, new_offset = _read_new_lines(transcript, prev_offset)
    if new_offset == prev_offset:
        return False
    state["offset"] = new_offset
    is_mid_session_attach = prev_offset < 0 and new_offset > MID_SESSION_ATTACH_BYTES
    for o in objs:
        ot = o.get("type")
        if ot in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE"):
            _process_agy_event(o, state)
        elif ot in ("assistant", "user", "system"):
            _process_claude_event(o, state, allow_sidechain=allow_sidechain)
    if is_mid_session_attach:
        state["cli_streaks"] = {}
        state["cli_edited_since"] = {}
        state["pending_tools"] = []
    return True


# ── Main PreToolUse handler ───────────────────────────────────────────────────

def _extract_envelope(payload: dict[str, Any], dialect: str) -> tuple[str, str, str, str, dict[str, Any]]:
    if dialect == "agy":
        sid = str(
            payload.get("conversationId")
            or payload.get("session_id")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or ""
        )
        cwd = str(payload.get("cwd") or "")
        if not cwd:
            ws = payload.get("workspacePaths")
            if isinstance(ws, list) and ws and isinstance(ws[0], str):
                cwd = ws[0]
        transcript_path = str(payload.get("transcriptPath") or payload.get("transcript_path") or "")
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        tool_name = str(tc.get("name") or payload.get("tool_name") or "")
        raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else payload.get("tool_input")
        tool_args = raw_args if isinstance(raw_args, dict) else {}
    else:
        sid = str(
            payload.get("session_id")
            or payload.get("conversationId")
            or os.environ.get("CLAUDE_SESSION_ID")
            or ""
        )
        cwd = str(payload.get("cwd") or "")
        transcript_path = str(payload.get("transcript_path") or payload.get("transcriptPath") or "")
        tool_name = str(payload.get("tool_name") or "")
        raw_args = payload.get("tool_input")
        tool_args = raw_args if isinstance(raw_args, dict) else {}
    return sid, cwd, transcript_path, tool_name, tool_args


def _extract_workspace_cwd(payload: dict[str, Any]) -> str:
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str):
        return ws[0]
    return ""


def _telemetry_dir() -> Path:
    return Path(os.environ.get("TRANSCRIPT_TELEMETRY_DIR", "/tmp/transcript-telemetry"))


_ALLOWED_AGY_ADVISORY_PREFIXES = ("TOOL-NEGLECT ALARM:", "LANE-CARGO ADVISORY:", "DATA-AUDIT ADVISORY:")


def _queue_agy_advisory(sid: str, message: str, now_ts: float) -> None:
    """Append a one-shot PreInvocation advisory for transcript-telemetry-alarm.py (agy)."""
    if not sid or not message or not message.startswith(_ALLOWED_AGY_ADVISORY_PREFIXES):
        return
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", sid[:8])[:32]
    if not safe:
        return
    d = _telemetry_dir()
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        p = d / f"pending-advisory-{safe}.jsonl"
        if p.is_symlink():
            return
        existing_lines: list[str] = []
        if p.is_file():
            existing_lines = [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        entry = json.dumps({"ts": now_ts, "message": message[:1200]}, ensure_ascii=False)
        existing_lines.append(entry)
        kept = existing_lines[-4:]
        tmp = d / f".{p.name}.{os.getpid()}.tmp"
        tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _log_hook_error(exc: BaseException, dialect: str) -> None:
    """Record unexpected fail-open hook exceptions to a local diagnostic log (never stdout/stderr)."""
    try:
        d = _state_dir()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        log_path = d / "hook-errors.log"
        if log_path.is_symlink():
            return
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} dialect={dialect} {type(exc).__name__}: {exc}\n"
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line[:500])
    except OSError:
        pass


def _normalize_shell_cmd(raw: Any) -> str:
    """Normalize shell command string or Codex argv list to a plain string."""
    if isinstance(raw, list):
        return " ".join(str(x) for x in raw if x is not None)
    return str(raw or "")


def _resolve_read_target(raw_path: str, cwd: str, workspace_cwd: str = "") -> Path | None:
    if not raw_path:
        return None
    p = Path(raw_path).expanduser()
    base = cwd or workspace_cwd
    if not p.is_absolute() and base:
        p = Path(base) / p
    try:
        return p.resolve(strict=False)
    except OSError:
        return p


def _sentinel_read_fingerprint(resolved: Path) -> tuple[bool, str, str]:
    """Return `(is_sentinel_target, fingerprint, human_status)` for a Read path.

    Scoped strictly to sentinel/status/artifact names (`.done`, `.status`, `.pid`,
    `.lock`, `.log`, `.json`, `.jsonl`, `.tsv`, `ACTIVE`, `STOP`, `STATUS`, `READY`,
    `HEARTBEAT`) that are either missing (`ENOENT`) or `<16KB`, so source files
    (`.py`, `.rs`, `.md`, etc.) are never blocked even when missing.
    """
    if str(resolved).startswith(_NONLOCAL_MOUNT_PREFIXES):
        return False, "", ""
    if resolved.suffix.lower() not in _SENTINEL_EXTS and resolved.name not in _SENTINEL_NAMES:
        return False, "", ""
    try:
        st = resolved.stat()
    except FileNotFoundError:
        return True, "ENOENT", "file still does not exist"
    except OSError:
        return False, "", ""
    if st.st_size >= _SENTINEL_MAX_BYTES:
        return False, "", ""
    fp = f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_size}"
    return True, fp, f"unchanged on disk ({st.st_size}B)"


def _maybe_scratch_bypass(tool_name: str, tool_args: dict[str, Any]) -> bool:
    """Cheap O(1) pre-filter so normal tool calls never import ml_diag_gate or stat manifests."""
    if tool_name in ("write_file", "edit_file", "Write", "Edit", "MultiEdit"):
        fp = str(tool_args.get("Path") or tool_args.get("file_path") or "").lower()
        return fp.endswith(".py") and "scratch" in fp
    if tool_name in ("run_command", "Bash"):
        cmd = _normalize_shell_cmd(tool_args.get("CommandLine") or tool_args.get("command"))
        low = cmd.lower()
        return ("python" in low and ("-c" in cmd or "<<" in cmd)) or ("scratch" in low and ".py" in low)
    return False


def _read_poll_wait_hint(resolved: Path, fp: str) -> str:
    """Build a blocking wait command matching whether the sentinel is missing or unchanged."""
    qpath = shlex.quote(str(resolved))
    if fp == "ENOENT":
        return f"timeout 240 bash -c 'until [ -f {qpath} ]; do sleep 15; done'"
    return (
        f"timeout 240 bash -c 'old=$(stat -f %m:%z {qpath} 2>/dev/null); "
        f'while [ "$(stat -f %m:%z {qpath} 2>/dev/null)" = "$old" ]; do sleep 15; done\''
    )


def _evaluate_deny(
    sid: str,
    cwd: str,
    workspace_cwd: str,
    transcript_path: str,
    tool_name: str,
    tool_args: dict[str, Any],
    now_ts: float,
    *,
    agent_id: str = "",
    agent_transcript_path: str = "",
) -> str | None:
    """Run all hard-deny circuit breakers and return a BLOCKED reason string, or None."""
    # 1. STOP-file mid-turn circuit breaker (unconditional; never opt-outable).
    stop_reason = check_stop_file(sid, cwd, tool_name=tool_name, tool_args=tool_args)
    if stop_reason:
        return stop_reason

    # 1b. Hard-block `lldb` (unconditional — Developer Mode off hangs every x86_64 process on macOS).
    if tool_name in ("run_command", "Bash"):
        raw_cmd = str(tool_args.get("CommandLine") or tool_args.get("command") or "")
        if "lldb" in raw_cmd.lower() and is_lldb_cmd(raw_cmd):
            return (
                "BLOCKED: `lldb` triggers a macOS password dialog that hangs all x86_64 processes — "
                "read crash backtraces from newest ~/Library/Logs/DiagnosticReports/<binary>-*.ips instead."
            )

    # 2. Artifact-keyed Pre-Spend ML Diagnostic Gate (unconditional; never disabled by telemetry-alarm-off).
    if tool_name in ("run_command", "Bash"):
        ml_cmd = _normalize_shell_cmd(tool_args.get("CommandLine") or tool_args.get("command"))
        if "modal" in ml_cmd.lower():
            from ml_diag_gate import check_ml_spend_gate

            ml_deny = check_ml_spend_gate(ml_cmd, cwd=cwd, workspace_cwd=workspace_cwd, now=now_ts)
            if ml_deny:
                return ml_deny

    # Repo opt-out applies only to telemetry-driven heuristic breakers (never STOP, ML spend gate, or manifest checks).
    if cwd and (Path(cwd) / ".claude" / "telemetry-alarm-off").exists():
        return None

    sid_key = sid or (Path(transcript_path).stem if transcript_path else "") or "default"
    # Isolate concurrent subagents that share a parent session_id (D7) and sync from their own transcript.
    poll_sid_key = f"{sid_key[:20]}-{agent_id[:10]}" if agent_id else sid_key
    eff_transcript, allow_sidechain = _resolve_effective_transcript(
        transcript_path, agent_id, agent_transcript_path=agent_transcript_path
    )

    # 3. Polling circuit breaker (`manage_task(Action="status")`):
    #    (a) consecutive / round-robin / wait-interleaved repeat on same TaskId within 90s;
    #    (b) >3 status polls on same TaskId in a 5-min sliding window even with intervening tools.
    if tool_name == "manage_task":
        action = unquote_json_str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        task_id = unquote_json_str(tool_args.get("TaskId") or tool_args.get("task_id") or "").strip()
        if action == "status" and task_id:
            state, _ = _load_state(poll_sid_key)
            streak = state.get("poll_streak_tasks")
            if not isinstance(streak, dict):
                streak = {}
                state["poll_streak_tasks"] = streak
            rate_map = state.get("task_poll_ts")
            if not isinstance(rate_map, dict):
                rate_map = {}
                state["task_poll_ts"] = rate_map

            # Layer A: same TaskId within 90s in an uninterrupted poll/wait streak (incl. A->B->A).
            prev_ts = streak.get(task_id)
            if prev_ts is not None:
                elapsed = now_ts - float(prev_ts or 0.0)
                if 0.0 <= elapsed <= POLL_WINDOW_S:
                    if _sync_transcript(eff_transcript, state, allow_sidechain=allow_sidechain) and not (state.get("poll_streak_tasks") or {}):
                        streak = state.setdefault("poll_streak_tasks", {})
                        rate_map = state.setdefault("task_poll_ts", {})
                    else:
                        return (
                            f"BLOCKED: Polling circuit breaker — consecutive manage_task(Action='status') "
                            f"poll on TaskId '{task_id}' ({elapsed:.0f}s after previous poll; window "
                            f"{int(POLL_WINDOW_S)}s) with no intervening non-poll work. Background tasks "
                            "wake you reactively on completion. Stop polling: do other independent work or "
                            "END YOUR TURN (call no more tools) to wait reactively; use schedule() or "
                            "NotificationTimeoutSeconds if you need a timeout."
                        )

            # Layer B: sliding-window cap per TaskId (max 3 polls / 300s even with intervening reads/cmds).
            recent = [
                float(t)
                for t in (rate_map.get(task_id) or [])
                if 0.0 <= (now_ts - float(t)) <= POLL_RATE_WINDOW_S
            ]
            if len(recent) >= POLL_RATE_MAX:
                if _sync_transcript(eff_transcript, state, allow_sidechain=allow_sidechain):
                    rate_map = state.setdefault("task_poll_ts", {})
                    streak = state.setdefault("poll_streak_tasks", {})
                    recent = [
                        float(t)
                        for t in (rate_map.get(task_id) or [])
                        if 0.0 <= (now_ts - float(t)) <= POLL_RATE_WINDOW_S
                    ]
                if len(recent) >= POLL_RATE_MAX:
                    return (
                        f"BLOCKED: Polling circuit breaker — TaskId '{task_id}' already polled "
                        f"{len(recent)} times in the last {int(POLL_RATE_WINDOW_S)}s "
                        f"(limit {POLL_RATE_MAX}/5m). Background tasks wake you reactively on "
                        "completion; stop polling between other calls and END YOUR TURN to wait, "
                        "or use schedule() / NotificationTimeoutSeconds."
                    )

            streak[task_id] = now_ts
            recent.append(now_ts)
            rate_map[task_id] = recent
            _save_state(poll_sid_key, state)
            return None
        if action == "list":
            # Listing tasks is not real intervening work; preserve poll state so status->list->status cannot bypass.
            return None
        # `kill` / `send_input` are real actions -> clear poll streak and rate history for that task.
        state, existed = _load_state(poll_sid_key)
        if existed:
            dirty = False
            if state.get("poll_streak_tasks"):
                state["poll_streak_tasks"] = {}
                dirty = True
            rate_map = state.get("task_poll_ts")
            if isinstance(rate_map, dict) and task_id and task_id in rate_map:
                rate_map.pop(task_id, None)
                dirty = True
            if dirty:
                _save_state(poll_sid_key, state)
        return None

    # 3b. Unchanged-file sentinel `Read`/`read_file` polling breaker (D7-D13).
    if tool_name in ("Read", "read_file"):
        raw_path = unquote_json_str(tool_args.get("Path") or tool_args.get("file_path") or "").strip()
        resolved = _resolve_read_target(raw_path, cwd, workspace_cwd)
        if resolved is not None:
            is_sentinel, fp, status_note = _sentinel_read_fingerprint(resolved)
            if is_sentinel:
                start_k = str(tool_args.get("StartLine") or tool_args.get("offset") or "")
                end_k = str(tool_args.get("EndLine") or tool_args.get("limit") or "")
                rkey = f"{resolved}|{start_k}|{end_k}"
                state, _ = _load_state(poll_sid_key)
                r_streak = state.get("read_poll_streak")
                if not isinstance(r_streak, dict):
                    r_streak = {}
                    state["read_poll_streak"] = r_streak
                r_rate = state.get("read_poll_ts")
                if not isinstance(r_rate, dict):
                    r_rate = {}
                    state["read_poll_ts"] = r_rate

                # If file changed on disk since last read (e.g. ENOENT -> created or mtime/size changed), reset and allow.
                prev_streak = r_streak.get(rkey)
                if isinstance(prev_streak, dict) and prev_streak.get("fp") != fp:
                    r_streak.pop(rkey, None)
                    prev_streak = None
                prev_rate = r_rate.get(rkey)
                if isinstance(prev_rate, dict) and prev_rate.get("fp") != fp:
                    r_rate.pop(rkey, None)
                    prev_rate = None

                # Layer A: consecutive / round-robin / sleep-interleaved repeat on unchanged sentinel within 90s.
                if isinstance(prev_streak, dict):
                    elapsed = now_ts - float(prev_streak.get("ts") or 0.0)
                    if 0.0 <= elapsed <= POLL_WINDOW_S:
                        if _sync_transcript(eff_transcript, state, allow_sidechain=allow_sidechain) and not (state.get("read_poll_streak") or {}):
                            r_streak = state.setdefault("read_poll_streak", {})
                            r_rate = state.setdefault("read_poll_ts", {})
                            prev_rate = r_rate.get(rkey)
                        else:
                            wait_hint = _read_poll_wait_hint(resolved, fp)
                            return (
                                f"BLOCKED: Read polling circuit breaker — '{resolved.name}' is {status_note} "
                                f"({elapsed:.0f}s after previous identical Read; window {int(POLL_WINDOW_S)}s). "
                                f"Stop polling status/sentinel files with Read: use Monitor or one blocking wait "
                                f"(`{wait_hint}`, with Bash timeout=250000) before re-reading; "
                                "checkpoint and hand off only for waits >30 min."
                            )

                # Layer B: sliding-window cap (max 3 unchanged Reads / 5 min even with intervening work).
                recent_r = [
                    float(t)
                    for t in ((prev_rate.get("ts") if isinstance(prev_rate, dict) else None) or [])
                    if 0.0 <= (now_ts - float(t)) <= POLL_RATE_WINDOW_S
                ]
                if len(recent_r) >= POLL_RATE_MAX:
                    if _sync_transcript(eff_transcript, state, allow_sidechain=allow_sidechain):
                        r_streak = state.setdefault("read_poll_streak", {})
                        r_rate = state.setdefault("read_poll_ts", {})
                        prev_rate = r_rate.get(rkey)
                        recent_r = [
                            float(t)
                            for t in ((prev_rate.get("ts") if isinstance(prev_rate, dict) else None) or [])
                            if 0.0 <= (now_ts - float(t)) <= POLL_RATE_WINDOW_S
                        ]
                    if len(recent_r) >= POLL_RATE_MAX:
                        wait_hint = _read_poll_wait_hint(resolved, fp)
                        return (
                            f"BLOCKED: Read polling circuit breaker — '{resolved.name}' ({status_note}) "
                            f"already Read {len(recent_r)} times unchanged in the last {int(POLL_RATE_WINDOW_S)}s "
                            f"(limit {POLL_RATE_MAX}/5m). Stop polling with Read: use Monitor or one blocking wait "
                            f"(`{wait_hint}`, with Bash timeout=250000) instead; "
                            "checkpoint and hand off only for waits >30 min."
                        )

                r_streak[rkey] = {"fp": fp, "ts": now_ts}
                recent_r.append(now_ts)
                r_rate[rkey] = {"fp": fp, "ts": recent_r}
                _save_state(poll_sid_key, state)
                return None

    # Non-manage_task / non-sentinel tool call: wait/coord tools preserve poll streaks; real tools
    # clear consecutive streaks (keeping 5-min sliding-window caps intact).
    is_shell = tool_name in ("run_command", "Bash")
    is_edit = tool_name in ("write_file", "edit_file", "Write", "Edit", "MultiEdit")
    clears_poll_streak = tool_name not in _POLL_NON_WORK_TOOLS

    if not is_shell:
        state, existed = _load_state(poll_sid_key)
        dirty = False
        if existed and clears_poll_streak:
            if state.get("poll_streak_tasks"):
                state["poll_streak_tasks"] = {}
                dirty = True
            if state.get("read_poll_streak"):
                state["read_poll_streak"] = {}
                dirty = True
        if is_edit and existed:
            raw_ep = unquote_json_str(tool_args.get("Path") or tool_args.get("file_path") or "").strip()
            ep_resolved = _resolve_read_target(raw_ep, cwd, workspace_cwd) if raw_ep else None
            if ep_resolved is not None and isinstance(state.get("read_poll_ts"), dict):
                prefix = f"{ep_resolved}|"
                drop_keys = [k for k in state["read_poll_ts"] if k.startswith(prefix)]
                for k in drop_keys:
                    state["read_poll_ts"].pop(k, None)
                    dirty = True
            if any(int(v or 0) > 0 for v in (state.get("cli_streaks") or {}).values()):
                _mark_all_clis_edited(state)
                dirty = True
        if dirty:
            _save_state(poll_sid_key, state)
        return None

    # 4. 3-strike CLI `--help` circuit breaker on shell tools (`run_command` / `Bash`).
    cmd = _normalize_shell_cmd(tool_args.get("CommandLine") or tool_args.get("command"))
    is_pure_sleep = bool(_PURE_SLEEP_RE.match(cmd))
    clis = extract_tracked_clis(cmd)
    state, existed = _load_state(poll_sid_key)
    dirty = False
    if not is_pure_sleep:
        if state.get("poll_streak_tasks"):
            state["poll_streak_tasks"] = {}
            dirty = True
        if state.get("read_poll_streak"):
            state["read_poll_streak"] = {}
            dirty = True

    if not clis:
        if dirty:
            _save_state(poll_sid_key, state)
        return None

    if _sync_transcript(eff_transcript, state, allow_sidechain=allow_sidechain):
        dirty = True

    for cli in clis:
        if is_cli_help_cmd(cmd, cli) and int((state.get("cli_streaks") or {}).get(cli) or 0) > 0:
            state["cli_streaks"][cli] = 0
            state["cli_edited_since"][cli] = False
            dirty = True

    if dirty:
        _save_state(poll_sid_key, state)

    for cli in clis:
        if is_cli_help_cmd(cmd, cli):
            continue
        streak = int((state.get("cli_streaks") or {}).get(cli) or 0)
        if streak >= CLI_ERR_STRIKE_LIMIT:
            hint = CLI_HELP_HINTS.get(cli, f"{cli} --help")
            return (
                f"BLOCKED: 3-strike CLI circuit breaker — '{cli}' failed {streak} consecutive times. "
                f"Stop guessing flags or retrying blindly: run `{hint}` (or `{cli} <subcommand> --help`) "
                f"first to verify the exact interface; running --help unlocks '{cli}'."
            )
    return None


def evaluate_decision(
    payload: dict[str, Any], *, dialect: str = "claude", now: float | None = None
) -> tuple[str | None, str | None]:
    """Return `(deny_reason, advisory)` for a PreToolUse payload.

    At most one of `deny_reason` or `advisory` is non-None; hard denies take precedence.
    """
    now_ts = time.time() if now is None else now
    sid, cwd, transcript_path, tool_name, tool_args = _extract_envelope(payload, dialect)
    workspace_cwd = _extract_workspace_cwd(payload)
    agent_id = str(payload.get("agent_id") or "")
    agent_transcript_path = str(payload.get("agent_transcript_path") or "")

    deny_reason = _evaluate_deny(
        sid,
        cwd,
        workspace_cwd,
        transcript_path,
        tool_name,
        tool_args,
        now_ts,
        agent_id=agent_id,
        agent_transcript_path=agent_transcript_path,
    )
    if deny_reason:
        return deny_reason, None

    if _maybe_scratch_bypass(tool_name, tool_args):
        from ml_diag_gate import check_canonical_tool_neglect

        advisory = check_canonical_tool_neglect(
            tool_name, tool_args, cwd=cwd, workspace_cwd=workspace_cwd, now=now_ts
        )
        if advisory:
            return None, advisory

    if tool_name in ("run_command", "Bash"):
        cmd = _normalize_shell_cmd(tool_args.get("CommandLine") or tool_args.get("command"))
        if "modal" in cmd.lower():
            from ml_diag_gate import check_ml_data_audit_advisory

            da_adv = check_ml_data_audit_advisory(cmd, cwd=cwd, workspace_cwd=workspace_cwd, now=now_ts)
            if da_adv:
                return None, da_adv
        if "cargo" in cmd.lower():
            bare_sub = detect_bare_arena_cargo(cmd, cwd=cwd, workspace_cwd=workspace_cwd)
            if bare_sub:
                msg = (
                    f"LANE-CARGO ADVISORY: Bare `cargo {bare_sub}` in `arena` — "
                    f"use `tools/lane-cargo {bare_sub} ...` instead so Cargo lock slots and "
                    "remote builder routing stay safe across parallel lanes."
                )
                return None, msg

    return None, None


def evaluate(
    payload: dict[str, Any], *, dialect: str = "claude", now: float | None = None
) -> str | None:
    """Return a BLOCKED reason string if the tool call must be denied, else None."""
    deny_reason, _ = evaluate_decision(payload, dialect=dialect, now=now)
    return deny_reason


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="PreToolUse STOP-file, ML diagnostic gate, tool-neglect alarm, 3-strike CLI --help, and polling circuit breakers."
    )
    ap.add_argument("--dialect", choices=("claude", "agy"), default="claude")
    args = ap.parse_args(argv)

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        now_ts = time.time()
        deny_reason, advisory = evaluate_decision(payload, dialect=args.dialect, now=now_ts)
    except Exception as exc:  # noqa: BLE001 — fail-open boundary (Constitution P10)
        _log_hook_error(exc, args.dialect)
        if args.dialect == "agy":
            print(json.dumps({"decision": "allow"}))
        return 0

    if deny_reason:
        if args.dialect == "agy":
            print(json.dumps({"decision": "deny", "reason": deny_reason}))
            return 0
        sys.stderr.write(deny_reason + "\n")
        return 2

    if advisory:
        if args.dialect == "agy":
            sid, _, _, _, _ = _extract_envelope(payload, "agy")
            _queue_agy_advisory(sid, advisory, now_ts)
            print(json.dumps({"decision": "allow", "reason": advisory}))
            return 0
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "additionalContext": advisory,
                    }
                }
            )
        )
        return 0

    if args.dialect == "agy":
        print(json.dumps({"decision": "allow"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
