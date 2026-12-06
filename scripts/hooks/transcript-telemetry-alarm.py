#!/usr/bin/env python3
"""transcript-telemetry-alarm.py — $0 zero-LLM slow-tool, flaky-output, and grind alarm.

Addresses the structural gaps measured in the 2026-11-19..12-03 audit:
  1. Slow local-harness commands (pytest, cargo, nextest, ratchet.py, just, lint/verify)
     taking >=3 min once or >=2 min twice (213 such runs found across 6 agy sessions;
     agy backgrounds anything >10s via GENERIC start -> SYSTEM_MESSAGE finish, so sync
     PostToolUse hooks never saw them).
  2. Flaky / requeued / timeout harness defects in agy command outputs (bringing
     posttool-harness-defect.sh parity to agy, where PostToolUse lacks stdout).
  3. Tunnel-vision grind streaks: >=3 consecutive command failures or >=25 tool calls
     without a commit or user checkpoint (Zoom-out cadence).
  4. Context budget ceiling: >=300K prompt tokens (input + cache_read) nudges to
     /compact or checkpoint-and-handoff before riding agy's ~520K auto-compact wall
     and amplifying backend cache-routing misses (#2306).

Uses an incremental per-session byte-offset cursor over `transcriptPath` so every
invocation is O(delta) (<5ms), zero-LLM, and fires at most once per defect/cooldown.
Supports native agy PreInvocation output (`injectSteps`) and Claude Code
(`hookSpecificOutput.additionalContext`) via `--dialect agy|claude`.

Fail-open everywhere (Constitution P10). Opt out per repo with `.claude/telemetry-alarm-off`.
"""
# Gov-ID: hook:transcript-telemetry-alarm
# goal: fire deterministic slow-tool, flaky-defect, and grind zoom-out alarms from transcript telemetry
# verifier: scripts/hooks/test_transcript_telemetry_alarm.py
# blast_radius: shared
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover — non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

_HOOK_DIR = Path(__file__).resolve().parent
if str(_HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOK_DIR))

from cli_breaker_lib import (
    CLI_HELP_HINTS,
    extract_tracked_cli,
    is_benign_git_predicate,
    is_cli_help_cmd,
    unquote_json_str,
)

SLOW_ONCE_S = 180.0
SLOW_REPEAT_S = 120.0
SLOW_COOLDOWN_S = 45 * 60.0
ERR_STREAK_THRESHOLD = 3
ERR_COOLDOWN_S = 15 * 60.0
GRIND_TOOL_CALLS = 25
GRIND_COOLDOWN_S = 20 * 60.0
CTX_ALARM_TOKENS = 300_000
CTX_RESET_TOKENS = 240_000
CTX_COOLDOWN_S = 20 * 60.0
INITIAL_TAIL_BYTES = 131_072

_BG_START_RE = re.compile(
    r"Tool is running as a background task with task id:\s*([A-Za-z0-9._/-]+)(?:\s+Task Description:\s*(.*))?",
    re.DOTALL,
)
_BG_DONE_RE = re.compile(r'Task id "([^"]+)" finished with result:')
_MSG_TS_RE = re.compile(r"timestamp=(\S+)")
_EXIT_CODE_RE = re.compile(r"^Command exited with code (\d+)\.?\s*$", re.MULTILINE)

# Local harness tools whose slowness (>2-3 min) is a defect in our own test/build/gate loop.
_LOCAL_HARNESS_RE = re.compile(
    r"\b(?:"
    r"pytest|lane-pytest|nextest|cargo\s+(?:test|build|check|clippy|nextest)|lane-cargo|"
    r"just\s+|ratchet\.py|ruff|pyright|mypy|bun\s+run\s+test|npm\s+test|"
    r"hooks?_smoke|verify|check_repo|lint|pre-commit"
    r")\b",
    re.IGNORECASE,
)

# Intentional long-running remote/LLM/training/watcher jobs — never alarm as slow local tools.
_INTENTIONAL_LONG_RE = re.compile(
    r"\b(?:"
    r"llmx|codex\s+exec|claude\s+-p|modal\s+run|bgrun\b|lane\s+run|"
    r"watch\b|sleep\b|train\.py|dagger|ppo|ssh\s+.*train"
    r")\b",
    re.IGNORECASE,
)

# File-reading and ad-hoc analysis commands that may quote defect strings from logs/source.
_FILE_READ_CMD_RE = re.compile(
    r"\b(?:cat|head|tail|sed|rg|grep|less|bat|agentlogs|sqlite3)\b|"
    r"\bpython3?\s+(?:-c\b|-\s*<<)|\bgit\s+(?:log|show|diff)\b",
    re.IGNORECASE,
)
_REAL_RUN_OVERRIDE_RE = re.compile(r"\b(?:ratchet\.py|nextest|lane-cargo|lane-pytest|pytest|just\s+)\b", re.IGNORECASE)

_FLAKY_RE = re.compile(
    r"did not reproduce|batch requeued|requeued after|^\s*FLAKY\b|^\s*TRY [2-9] (?:FAIL|PASS)\b|^\s*TIMEOUT \[",
    re.MULTILINE,
)

_COMMIT_CMD_RE = re.compile(r"\bgit\b.*\bcommit\b", re.IGNORECASE)

_TOOL_FAMILIES: list[tuple[str, re.Pattern[str]]] = [
    ("pytest", re.compile(r"\b(?:lane-)?pytest\b", re.IGNORECASE)),
    ("cargo", re.compile(r"\b(?:lane-)?cargo\b|\bnextest\b", re.IGNORECASE)),
    ("ratchet", re.compile(r"\bratchet\.py\b", re.IGNORECASE)),
    ("just", re.compile(r"\bjust\s+\S+", re.IGNORECASE)),
    ("lint", re.compile(r"\b(?:ruff|pyright|mypy|lint|pre-commit)\b", re.IGNORECASE)),
    ("js-test", re.compile(r"\b(?:bun\s+run\s+test|npm\s+test)\b", re.IGNORECASE)),
    ("verify", re.compile(r"\b(?:hooks?_smoke|verify|check_repo)\b", re.IGNORECASE)),
]


def _parse_iso(s: str) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _tool_family(cmd: str) -> str:
    for name, rx in _TOOL_FAMILIES:
        if rx.search(cmd):
            return name
    return "harness"


def _is_slow_local_harness_cmd(cmd: str) -> bool:
    if not cmd:
        return False
    return bool(_LOCAL_HARNESS_RE.search(cmd)) and not bool(_INTENTIONAL_LONG_RE.search(cmd))


def _is_file_view_only(cmd: str) -> bool:
    if not cmd:
        return False
    if _INTENTIONAL_LONG_RE.search(cmd):
        return True
    return bool(_FILE_READ_CMD_RE.search(cmd)) and not bool(_REAL_RUN_OVERRIDE_RE.search(cmd))


def _state_dir() -> Path:
    return Path(os.environ.get("TRANSCRIPT_TELEMETRY_DIR", "/tmp/transcript-telemetry"))


def _state_file(sid8: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", sid8)[:32] or "default"
    return _state_dir() / f"{safe}.json"


def _default_state() -> dict[str, Any]:
    return {
        "offset": -1,
        "bg_starts": {},
        "pending_tools": [],
        "claude_tool_starts": {},
        "last_cmd": "",
        "slow_counts": {},
        "slow_last_alarm": {},
        "flaky_seen": [],
        "err_streak": 0,
        "err_last_alarm": 0.0,
        "tool_burst": 0,
        "grind_last_alarm": 0.0,
        "ctx_last_alarm": 0.0,
        "last_ctx": 0,
        "compact_count": 0,
        "awaiting_compact_summary": False,
    }


def _load_state(sid8: str) -> dict[str, Any]:
    p = _state_file(sid8)
    base = _default_state()
    if not p.is_file():
        return base
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base.update(raw)
    except (OSError, ValueError):
        pass
    return base


@contextmanager
def _try_session_lock(sid8: str) -> Iterator[bool]:
    """Acquire a non-blocking per-session flock so parallel hooks never emit duplicate alarms or race writes."""
    if fcntl is None or not sid8:
        yield True
        return
    d = _state_dir()
    fh = None
    try:
        d.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", sid8)[:32] or "default"
        fh = (d / f"{safe}.lock").open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    except OSError:
        yield True  # fail-open if lockfile cannot be created
    finally:
        if fh is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass


def _save_state(sid8: str, state: dict[str, Any]) -> None:
    d = _state_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        # Bound maps so state files stay tiny across multi-day sessions.
        if len(state.get("flaky_seen") or []) > 100:
            state["flaky_seen"] = state["flaky_seen"][-100:]
        if len(state.get("pending_tools") or []) > 64:
            state["pending_tools"] = state["pending_tools"][-64:]
        if len(state.get("bg_starts") or {}) > 64:
            items = sorted(state["bg_starts"].items(), key=lambda kv: kv[1][0])[-64:]
            state["bg_starts"] = dict(items)
        if len(state.get("claude_tool_starts") or {}) > 64:
            items = sorted(state["claude_tool_starts"].items(), key=lambda kv: kv[1][0])[-64:]
            state["claude_tool_starts"] = dict(items)
        p = _state_file(sid8)
        tmp = p.parent / f".{p.name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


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
        start = 0  # file truncated/rotated
    elif size == prev_offset:
        return [], prev_offset
    else:
        start = prev_offset

    try:
        with transcript.open("rb") as fh:
            fh.seek(start)
            if discard_partial:
                fh.readline()  # align to next full line when seeking into tail
            raw = fh.read()
            new_offset = fh.tell()
    except OSError:
        return [], prev_offset

    objs: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
            if isinstance(o, dict):
                objs.append(o)
        except ValueError:
            continue
    return objs, new_offset


def _maybe_slow_alarm(
    cmd: str, dur_s: float, state: dict[str, Any], now_ts: float, alarms: list[str]
) -> None:
    if dur_s < SLOW_REPEAT_S or not _is_slow_local_harness_cmd(cmd):
        return
    fam = _tool_family(cmd)
    counts = state["slow_counts"]
    counts[fam] = int(counts.get(fam, 0)) + 1
    should_fire = dur_s >= SLOW_ONCE_S or counts[fam] >= 2
    last_alarm = float(state["slow_last_alarm"].get(fam, 0.0) or 0.0)
    if should_fire and (now_ts - last_alarm >= SLOW_COOLDOWN_S):
        state["slow_last_alarm"][fam] = now_ts
        snippet = " ".join(cmd.split())[:110]
        alarms.append(
            f'HARNESS SPEED ALARM ({fam}, {dur_s / 60.0:.1f} min, count={counts[fam]}): "{snippet}". '
            "Own the harness (CLAUDE.md): slow/serial tests, builds, or gates >2 min are defects "
            "in scope, not weather. Profile, shard, or dispatch a gpt-6.2-sol speedup lane before rerunning."
        )


def _maybe_flaky_alarm(cmd: str, output: str, state: dict[str, Any], alarms: list[str]) -> None:
    if not output or _is_file_view_only(cmd):
        return
    hits = [
        ln.strip()
        for ln in output.splitlines()
        if _FLAKY_RE.search(ln) and "HARNESS DEFECT ALARM" not in ln
    ]
    if not hits:
        return
    seen = set(state["flaky_seen"])
    for h in hits:
        digest = hashlib.sha1(h.encode("utf-8", errors="replace")).hexdigest()[:16]
        if digest not in seen:
            seen.add(digest)
            state["flaky_seen"].append(digest)
            alarms.append(
                f'HARNESS DEFECT ALARM: "{h[:180]}". A requeue, flaky retry, timeout, or '
                "non-reproducing failure in our own tests/tools is a defect to fix, not a transient. "
                "Record it and dispatch the fix before rerunning."
            )
            return


def _record_exit_code(
    code: int, state: dict[str, Any], now_ts: float, alarms: list[str], *, cmd: str = ""
) -> None:
    if code == 0:
        state["err_streak"] = 0
        return
    if cmd and is_benign_git_predicate(cmd, code):
        return
    cli = extract_tracked_cli(cmd) if cmd else None
    if cli and is_cli_help_cmd(cmd, cli):
        return
    state["err_streak"] = int(state.get("err_streak") or 0) + 1
    last_err = float(state.get("err_last_alarm") or 0.0)
    if state["err_streak"] >= ERR_STREAK_THRESHOLD and (now_ts - last_err >= ERR_COOLDOWN_S):
        state["err_last_alarm"] = now_ts
        cli_hint = (
            f" PreToolUse circuit breaker will block the next '{cli}' call until `{CLI_HELP_HINTS[cli]}` is run."
            if cli and cli in CLI_HELP_HINTS
            else ""
        )
        alarms.append(
            f"ZOOM-OUT ALARM ({state['err_streak']} consecutive command failures): stop retrying "
            "the same path. Check the error root cause, positive-control ceiling, and whether a "
            f"tooling/environment fix is needed before another attempt.{cli_hint}"
        )


def _record_tool_burst(n_calls: int, state: dict[str, Any], now_ts: float, alarms: list[str]) -> None:
    state["tool_burst"] = int(state.get("tool_burst") or 0) + n_calls
    last_grind = float(state.get("grind_last_alarm") or 0.0)
    if state["tool_burst"] >= GRIND_TOOL_CALLS and (now_ts - last_grind >= GRIND_COOLDOWN_S):
        state["grind_last_alarm"] = now_ts
        count = state["tool_burst"]
        state["tool_burst"] = 0
        alarms.append(
            f"ZOOM-OUT ALARM ({count} tool calls without a commit or checkpoint): pause one step "
            "before continuing the grind. Verify you are optimizing the right layer, check adjacent "
            "seams, and ask if a small script or parallel gpt-6.2-sol lane cuts the work by 5x."
        )


def _int_or_zero(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _maybe_context_alarm(
    total_ctx: int, state: dict[str, Any], now_ts: float, ctx_alarms: list[str]
) -> None:
    if total_ctx <= 0:
        return
    if total_ctx < CTX_RESET_TOKENS:
        state["ctx_last_alarm"] = 0.0
        ctx_alarms.clear()
        return
    if total_ctx < CTX_ALARM_TOKENS:
        return
    last_ctx = float(state.get("ctx_last_alarm") or 0.0)
    if now_ts - last_ctx >= CTX_COOLDOWN_S:
        state["ctx_last_alarm"] = now_ts
        cc = _int_or_zero(state.get("compact_count"))
        if cc >= 1:
            ctx_alarms.append(
                f"CONTEXT BUDGET ALARM ({total_ctx // 1000}K tokens >= {CTX_ALARM_TOKENS // 1000}K, "
                f"post-compact #{cc}): do NOT chain another /compact (summary-of-summary chains "
                "collapse recall). Finish the current step, write a structured checkpoint "
                "(.claude/checkpoint-<sid8>.md), and hand off to a fresh session."
            )
        else:
            ctx_alarms.append(
                f"CONTEXT BUDGET ALARM ({total_ctx // 1000}K tokens >= {CTX_ALARM_TOKENS // 1000}K): "
                "high context multiplies cache-read burn and mid-session cache misses (#2306). "
                "Finish the current step, then /compact or write a checkpoint and hand off to a "
                "fresh session (especially before going idle >10 min)."
            )


def _process_agy_event(
    o: dict[str, Any],
    state: dict[str, Any],
    now_ts: float,
    alarms: list[str],
    ctx_alarms: list[str],
) -> None:
    t = o.get("type")
    ts = _parse_iso(str(o.get("created_at") or "")) or now_ts
    c = o.get("content") if isinstance(o.get("content"), str) else ""

    if t == "USER_INPUT":
        if "<USER_REQUEST>" in c:
            state["tool_burst"] = 0
            state["err_streak"] = 0
        return

    if t == "PLANNER_RESPONSE":
        total_ctx = _int_or_zero(o.get("input_tokens")) + _int_or_zero(o.get("cache_read_tokens"))
        if total_ctx > 0:
            prev_ctx = _int_or_zero(state.get("last_ctx"))
            if prev_ctx >= 100_000 and total_ctx < int(prev_ctx * 0.65):
                state["compact_count"] = _int_or_zero(state.get("compact_count")) + 1
            state["last_ctx"] = total_ctx
            _maybe_context_alarm(total_ctx, state, now_ts, ctx_alarms)
        tcs = o.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            _record_tool_burst(len(tcs), state, now_ts, alarms)
            batch: list[list[str]] = []
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                cmd = ""
                if name == "run_command":
                    args = tc.get("args")
                    if isinstance(args, dict):
                        cmd = unquote_json_str(args.get("CommandLine") or args.get("toolSummary") or "")
                        state["last_cmd"] = cmd
                        if _COMMIT_CMD_RE.search(cmd):
                            state["tool_burst"] = 0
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
                return  # Ignore read_file / read_board / edit_file output; not a shell result.
        else:
            cmd = str(state.get("last_cmd") or "")

        head_lines = "\n".join(c.splitlines()[:3])
        if "Tool is running as a background task" in head_lines:
            m = _BG_START_RE.search(c[:500])
            if m:
                tid = m.group(1)
                raw_desc = (m.group(2) or "").strip()
                desc = (raw_desc.splitlines() or [""])[0].strip() or cmd
                state["bg_starts"][tid] = [ts, desc]
            return
        m_exit = _EXIT_CODE_RE.search(c[:800])
        if m_exit:
            code = int(m_exit.group(1))
            _record_exit_code(code, state, now_ts, alarms, cmd=cmd)
            _maybe_flaky_alarm(cmd, c, state, alarms)
        return

    if t == "SYSTEM_MESSAGE" and "finished with result:" in c:
        m = _BG_DONE_RE.search(c)
        if not m:
            return
        tid = m.group(1)
        mts = _MSG_TS_RE.search(c)
        end_ts = (_parse_iso(mts.group(1)) if mts else None) or ts
        entry = state["bg_starts"].pop(tid, None)
        cmd = ""
        if isinstance(entry, list) and len(entry) >= 2:
            t0, cmd = float(entry[0]), str(entry[1])
            _maybe_slow_alarm(cmd, max(0.0, end_ts - t0), state, now_ts, alarms)
        m_exit = _EXIT_CODE_RE.search(c[:800])
        if m_exit:
            _record_exit_code(int(m_exit.group(1)), state, now_ts, alarms, cmd=cmd)
        _maybe_flaky_alarm(cmd, c, state, alarms)


def _process_claude_event(
    o: dict[str, Any],
    state: dict[str, Any],
    now_ts: float,
    alarms: list[str],
    ctx_alarms: list[str],
) -> None:
    if o.get("isSidechain"):
        return
    t = o.get("type")
    if t == "system":
        if o.get("subtype") == "compact_boundary":
            state["compact_count"] = _int_or_zero(state.get("compact_count")) + 1
            state["awaiting_compact_summary"] = True
            state["ctx_last_alarm"] = 0.0
            ctx_alarms.clear()
        return

    ts = _parse_iso(str(o.get("timestamp") or "")) or now_ts
    msg = o.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None

    if t == "assistant" and isinstance(msg, dict):
        usage = msg.get("usage")
        if isinstance(usage, dict):
            total_ctx = (
                _int_or_zero(usage.get("input_tokens"))
                + _int_or_zero(usage.get("cache_read_input_tokens"))
                + _int_or_zero(usage.get("cache_creation_input_tokens"))
            )
            if total_ctx > 0:
                state["last_ctx"] = total_ctx
                _maybe_context_alarm(total_ctx, state, now_ts, ctx_alarms)
        if isinstance(content, list):
            tool_uses = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
            if tool_uses:
                _record_tool_burst(len(tool_uses), state, now_ts, alarms)
                for tu in tool_uses:
                    if tu.get("name") == "Bash":
                        cmd = str((tu.get("input") or {}).get("command") or "")
                        tid = str(tu.get("id") or "")
                        if tid:
                            state["claude_tool_starts"][tid] = [ts, cmd]
                        if _COMMIT_CMD_RE.search(cmd):
                            state["tool_burst"] = 0
        return

    if t == "user":
        if o.get("isCompactSummary"):
            if state.get("awaiting_compact_summary"):
                state["awaiting_compact_summary"] = False
            else:
                state["compact_count"] = max(1, _int_or_zero(state.get("compact_count")) + 1)
            state["ctx_last_alarm"] = 0.0
            ctx_alarms.clear()
            state["tool_burst"] = 0
            state["err_streak"] = 0
            return
        if isinstance(content, list):
            has_tool_result = False
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_result":
                    continue
                has_tool_result = True
                tid = str(b.get("tool_use_id") or "")
                entry = state["claude_tool_starts"].pop(tid, None)
                if isinstance(entry, list) and len(entry) >= 2:
                    t0, cmd = float(entry[0]), str(entry[1])
                    _maybe_slow_alarm(cmd, max(0.0, ts - t0), state, now_ts, alarms)
                    if b.get("is_error"):
                        _record_exit_code(1, state, now_ts, alarms, cmd=cmd)
                    else:
                        _record_exit_code(0, state, now_ts, alarms, cmd=cmd)
            if not has_tool_result and not o.get("isMeta"):
                state["tool_burst"] = 0
                state["err_streak"] = 0
        elif isinstance(content, str) and not o.get("isMeta"):
            state["tool_burst"] = 0
            state["err_streak"] = 0


def _pop_pending_advisory(sid8: str, now_ts: float) -> str | None:
    """Pop one-shot TOOL-NEGLECT PreToolUse advisories queued by pretool-circuit-breaker.py (agy).

    Hardened against spoofing & parallel overwrites: rejects symlinks, verifies UID ownership,
    reads a bounded JSONL queue, and allows ONLY `TOOL-NEGLECT ALARM:` prefixed messages.
    """
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", sid8)[:32]
    if not safe:
        return None
    p = _state_dir() / f"pending-advisory-{safe}.jsonl"
    try:
        if p.is_symlink() or not p.is_file():
            return None
        st = p.stat()
        if st.st_uid != os.getuid() or st.st_size > 32_768:
            p.unlink(missing_ok=True)
            return None
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass

    messages: list[str] = []
    for line in lines[-4:]:
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        msg = str(raw.get("message") or "").strip()[:1200]
        if not msg.startswith(("TOOL-NEGLECT ALARM:", "LANE-CARGO ADVISORY:")):
            continue
        try:
            ts = float(raw.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(now_ts - ts) > 300.0:
            continue
        if msg not in messages:
            messages.append(msg)
    return "\n".join(messages) if messages else None


def handle_payload(
    payload: dict[str, Any], *, dialect: str = "agy", now: float | None = None
) -> dict[str, Any]:
    now_ts = time.time() if now is None else now
    cwd = str(payload.get("cwd") or "")
    if not cwd:
        ws = payload.get("workspacePaths")
        if isinstance(ws, list) and ws and isinstance(ws[0], str):
            cwd = ws[0]

    transcript_raw = str(payload.get("transcriptPath") or payload.get("transcript_path") or "")
    transcript = Path(transcript_raw) if transcript_raw else None
    sid = str(
        payload.get("conversationId")
        or payload.get("session_id")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or os.environ.get("CLAUDE_SESSION_ID")
        or (transcript.stem if transcript is not None else "")
    )
    sid8 = sid[:8]

    telemetry_off = bool(cwd and (Path(cwd) / ".claude" / "telemetry-alarm-off").exists())

    alarms: list[str] = []
    ctx_alarms: list[str] = []
    pending_advisory: str | None = None
    with _try_session_lock(sid8) as acquired:
        if not acquired:
            return {}
        pending_advisory = _pop_pending_advisory(sid8, now_ts) if sid8 else None
        if not telemetry_off and transcript is not None and transcript.is_file():
            state = _load_state(sid8)

            prev_offset = int(state.get("offset", -1))
            objs, new_offset = _read_new_lines(transcript, prev_offset)
            if new_offset != prev_offset:
                state["offset"] = new_offset

            # Seed compact_count if attaching to a resumed post-compact file whose header
            # predates INITIAL_TAIL_BYTES (D3).
            if prev_offset < 0 and new_offset > INITIAL_TAIL_BYTES and _int_or_zero(state.get("compact_count")) == 0:
                try:
                    with transcript.open("rb") as fh:
                        head_chunk = fh.read(4096)
                    if b'"isCompactSummary":true' in head_chunk or b'"isCompactSummary": true' in head_chunk:
                        state["compact_count"] = 1
                except OSError:
                    pass

            # First attach mid-session (large existing file): seed bg_starts/offset/compact_count
            # silently so we never fire stale alarms for work that happened before hook attach.
            is_mid_session_attach = prev_offset < 0 and new_offset > 16_384

            for o in objs:
                if o.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE"):
                    _process_agy_event(o, state, now_ts, alarms, ctx_alarms)
                elif o.get("type") in ("assistant", "user", "system"):
                    _process_claude_event(o, state, now_ts, alarms, ctx_alarms)

            if is_mid_session_attach:
                alarms.clear()
                ctx_alarms.clear()
                state["tool_burst"] = 0
                state["err_streak"] = 0
                state["pending_tools"] = []
                state["ctx_last_alarm"] = 0.0

            _save_state(sid8, state)

    all_alarms: list[str] = ([pending_advisory] if pending_advisory else []) + alarms + ctx_alarms
    if not all_alarms:
        return {}

    # When a real friction alarm fires in agy, also trigger the detached cross-lab
    # side-watch (Policy C friction trigger, cooldown-gated, fail-open).
    if alarms and transcript is not None and dialect == "agy" and not os.environ.get("TRANSCRIPT_TELEMETRY_NO_WATCH"):
        try:
            sw = Path(__file__).resolve().parent / "agy-side-watch.py"
            if sw.is_file():
                import importlib.util as _ilu
                spec = _ilu.spec_from_file_location("agy_side_watch", sw)
                if spec and spec.loader:
                    sw_mod = _ilu.module_from_spec(spec)
                    spec.loader.exec_module(sw_mod)
                    sw_mod.maybe_spawn_friction(
                        sid8=sid8,
                        cwd=cwd,
                        transcript_path=str(transcript),
                        reason="friction",
                    )
        except Exception:  # noqa: BLE001, S110 — never let watcher spawn break telemetry alarm
            pass

    # Cap to 2 distinct alarms per step so injections stay concise.
    body = "\n".join(all_alarms[:2])
    if dialect == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": body}}]}
    event = str(payload.get("hook_event_name") or "PostToolUse")
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": body}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic slow-tool, flaky, and grind telemetry alarm.")
    ap.add_argument("--dialect", choices=("agy", "claude"), default="agy")
    args = ap.parse_args(argv)
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        out = handle_payload(payload, dialect=args.dialect)
        if out:
            print(json.dumps(out))
        elif args.dialect == "agy":
            print("{}")
    except Exception:  # noqa: BLE001 — fail-open boundary
        if args.dialect == "agy":
            print("{}")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
