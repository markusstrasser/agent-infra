#!/usr/bin/env python3
"""session-state-refresh.py — compact runtime state refresher + peer inbox drain.

Combats late-session context rot (64% steering tax past Turn 60 in 2026-11-19..12-03
audit), 14.1% repeated model/quota routing nudges, and 13% manual copy-paste between
peer sessions across agy, Claude Code, and Codex.

What it emits (only what is present & relevant; typically ~120-250 tokens):
  1. Mission State   — `<repo>/.claude/mission-state.md` (<=45 lines: standing auth,
                       spend cap, graveyard of ruled-out ideas, active ledger path).
  2. Live Seats/Quota — 2-line runtime card from `~/.claude/cache/rate-limits.tsv`,
                       today's `llmx-spend-cap-refused-<date>`, and installed CLI
                       seats in `~/.claude/cache/llmx-routing.json`.
  3. Peer Inbox      — unread messages from `~/.claude/inbox/<project>/broadcast.jsonl`
                       and `~/.claude/inbox/<project>/<sid8>.jsonl` (append-only,
                       per-session offset cursor, never echoes own sender).

Cadence:
  - `SessionStart` / `PostCompact`: emit Mission State + Live Seats/Quota + any unread Inbox.
  - `UserPromptSubmit` / `PreInvocation`:
      * ALWAYS drain unread peer inbox messages immediately.
      * Re-emit Mission State + Live Seats/Quota every N user turns (default 15,
        override via `SESSION_STATE_REFRESH_EVERY`), OR immediately whenever
        `.claude/mission-state.md` mtime changed since last injection.
      * Silent (`{}`) on ordinary in-between turns when nothing is unread/changed.

Also ships a 1-command CLI writer so any agent can post to a peer inbox:
    python3 scripts/hooks/session-state-refresh.py --post "message" [--to broadcast|<sid8>] [--from <label>] [--cwd <dir>]

Stdlib-only, zero-LLM, <20ms, fail-open (Constitution P10).
"""
# Gov-ID: hook:session-state-refresh
# goal: keep mission-state, live model quota/seats, and peer messages fresh across long sessions
# verifier: scripts/hooks/test_session_state_refresh.py
# blast_radius: shared
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_REFRESH_EVERY = 15
MISSION_MAX_LINES = 45
MISSION_MAX_CHARS = 2200
INBOX_MAX_MSGS = 8
INBOX_MAX_CHARS_PER_MSG = 800
STATE_TTL_S = 7 * 86400


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "default"


def _repo_root_and_project(cwd: str) -> tuple[Path | None, str]:
    """Resolve main repo root (shared across linked worktrees) and project slug."""
    if not cwd or not os.path.isdir(cwd):
        return None, "default"
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        common = proc.stdout.strip()
        if proc.returncode == 0 and common:
            p = Path(common)
            if p.name == ".git":
                root = p.parent
                return root, _slug(root.name)
    except (OSError, subprocess.SubprocessError):
        pass
    p = Path(cwd).resolve()
    return p, _slug(p.name)


def _state_dir() -> Path:
    return Path(os.environ.get("SESSION_STATE_REFRESH_DIR", "/tmp/session-state-refresh"))


def _inbox_root() -> Path:
    return Path(os.environ.get("AGENT_INBOX_HOME", Path.home() / ".claude" / "inbox"))


def _cache_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CACHE_DIR", Path.home() / ".claude" / "cache"))


def _state_file(sid8: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", sid8)[:32] or "default"
    return _state_dir() / f"{safe}.json"


def _load_state(sid8: str) -> dict[str, Any]:
    p = _state_file(sid8)
    if not p.is_file():
        return {"turns": 0, "last_refresh_turn": -999, "mission_mtime": 0.0, "offsets": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("turns", 0)
            data.setdefault("last_refresh_turn", -999)
            data.setdefault("mission_mtime", 0.0)
            data.setdefault("offsets", {})
            return data
    except (OSError, ValueError):
        pass
    return {"turns": 0, "last_refresh_turn": -999, "mission_mtime": 0.0, "offsets": {}}


def _save_state(sid8: str, state: dict[str, Any]) -> None:
    d = _state_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        p = _state_file(sid8)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _read_mission_state(root: Path | None) -> tuple[str, float]:
    if root is None:
        return "", 0.0
    p = root / ".claude" / "mission-state.md"
    if not p.is_file():
        return "", 0.0
    try:
        mtime = p.stat().st_mtime
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", 0.0
    trimmed = [ln for ln in lines[:MISSION_MAX_LINES]]
    text = "\n".join(trimmed).strip()
    if len(text) > MISSION_MAX_CHARS:
        text = text[:MISSION_MAX_CHARS].rstrip() + "\n[... truncated; keep .claude/mission-state.md <=40 lines]"
    elif len(lines) > MISSION_MAX_LINES:
        text += f"\n[... {len(lines) - MISSION_MAX_LINES} lines omitted; keep <=40 lines]"
    return text, mtime


def _fmt_delta(seconds: float) -> str:
    if seconds <= 0:
        return "now"
    if seconds < 3600:
        return f"{round(seconds / 60)}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _read_claude_meter(now: float) -> str:
    tsv = _cache_dir() / "rate-limits.tsv"
    if not tsv.is_file():
        return ""
    try:
        size = tsv.stat().st_size
        with tsv.open("rb") as fh:
            if size > 4096:
                fh.seek(size - 4096)
                fh.readline()
            lines = [ln for ln in fh.read().decode("utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return ""
    if not lines:
        return ""
    parts = lines[-1].split("\t")
    if len(parts) < 5:
        return ""
    ts_str, p5, r5, p7, r7 = parts[0], parts[1], parts[2], parts[3], parts[4]
    age_tag = ""
    try:
        dt = datetime.fromisoformat(ts_str)
        age_s = max(0.0, now - dt.timestamp())
        age_tag = f" ({_fmt_delta(age_s)} ago)"
    except ValueError:
        pass

    bits: list[str] = []
    for label, pct, reset in (("5h", p5, r5), ("7d", p7, r7)):
        if not pct:
            continue
        try:
            reset_ts = float(reset) if reset else 0.0
        except ValueError:
            reset_ts = 0.0
        if reset_ts and now >= reset_ts:
            bits.append(f"{label} reset passed")
        elif reset_ts:
            bits.append(f"{label}={pct}% (resets in {_fmt_delta(reset_ts - now)})")
        else:
            bits.append(f"{label}={pct}%")
    if not bits:
        return ""
    return f"Claude sub meter: {', '.join(bits)}{age_tag}"


def _read_seats_card(now: float) -> str:
    cache = _cache_dir()
    lines: list[str] = []

    routing = cache / "llmx-routing.json"
    installed: set[str] = set()
    if routing.is_file():
        try:
            data = json.loads(routing.read_text(encoding="utf-8"))
            for k, v in (data.get("cli_providers") or {}).items():
                if isinstance(v, dict) and v.get("installed"):
                    installed.add(k)
        except (OSError, ValueError):
            pass

    seats: list[str] = []
    if not installed or "codex-cli" in installed:
        seats.append("grunt/code=gpt-6.2-sol")
        seats.append("review/math=gpt-6.2-astra")
    if not installed or "claude-cli" in installed:
        seats.append("design/audit=claude-opus-5-5/fable-5-2")
    if not installed or "agy-cli" in installed:
        seats.append("coord/breakthrough=gemini-4-neon")
    lines.append("Seats ($0 sub via llmx; /model-guide): " + " | ".join(seats))

    meter = _read_claude_meter(now)
    if meter:
        lines.append(meter)

    today = datetime.fromtimestamp(now, tz=UTC).strftime("%Y-%m-%d")
    today_local = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    for d in {today, today_local}:
        if (cache / f"llmx-spend-cap-refused-{d}").exists():
            lines.append(f"Metered API cap ($10/day) hit on {d} — stay on subscription routes.")
            break

    return "\n".join(lines)


def _drain_inbox(project: str, sid8: str, offsets: dict[str, int]) -> list[str]:
    inbox_dir = _inbox_root() / project
    if not inbox_dir.is_dir():
        return []
    targets = [inbox_dir / "broadcast.jsonl"]
    if sid8:
        targets.append(inbox_dir / f"{sid8}.jsonl")

    drained: list[str] = []
    for path in targets:
        if not path.is_file():
            continue
        key = path.name
        prev_off = int(offsets.get(key, 0) or 0)
        try:
            size = path.stat().st_size
            if size < prev_off:
                prev_off = 0  # file was rotated/truncated
            if size == prev_off:
                continue
            with path.open("rb") as fh:
                fh.seek(prev_off)
                chunk = fh.read()
                new_off = fh.tell()
            offsets[key] = new_off
        except OSError:
            continue

        for raw in chunk.decode("utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            sender = str(obj.get("from") or "peer")
            if sid8 and sender.startswith(sid8):
                continue  # never echo own broadcast back to self
            msg = str(obj.get("message") or obj.get("text") or "").strip()
            if not msg:
                continue
            ts = str(obj.get("ts") or "")[11:16]
            prefix = f"[{ts} from {sender}]" if ts else f"[from {sender}]"
            drained.append(f"- {prefix} {msg[:INBOX_MAX_CHARS_PER_MSG]}")

    return drained[-INBOX_MAX_MSGS:]


def post_inbox_message(cwd: str, message: str, *, to: str = "broadcast", sender: str = "") -> Path:
    _, project = _repo_root_and_project(cwd)
    inbox_dir = _inbox_root() / project
    inbox_dir.mkdir(parents=True, exist_ok=True)
    target_name = "broadcast" if to in ("", "broadcast", "all") else re.sub(r"[^a-zA-Z0-9_-]", "", to)[:32]
    path = inbox_dir / f"{target_name}.jsonl"
    rec = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from": sender or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")[:8] or os.environ.get("CLAUDE_SESSION_ID", "")[:8] or "agent",
        "to": target_name,
        "message": message.strip(),
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def handle_payload(env: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    now_ts = time.time() if now is None else now
    event = str(env.get("hook_event_name") or "UserPromptSubmit")
    cwd = str(env.get("cwd") or os.getcwd())
    sid = str(env.get("session_id") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "default")
    sid8 = sid[:8]
    root, project = _repo_root_and_project(cwd)

    try:
        interval = max(1, int(os.environ.get("SESSION_STATE_REFRESH_EVERY", str(DEFAULT_REFRESH_EVERY))))
    except ValueError:
        interval = DEFAULT_REFRESH_EVERY

    state = _load_state(sid8)
    mission_text, mission_mtime = _read_mission_state(root)
    mission_changed = bool(mission_text) and mission_mtime > float(state.get("mission_mtime", 0.0) or 0.0)

    is_start = event in ("SessionStart", "PostCompact")
    if is_start:
        state["turns"] = 0
        do_refresh = True
    else:
        state["turns"] = int(state.get("turns") or 0) + 1
        raw_last = state.get("last_refresh_turn")
        last_refresh = -999 if raw_last is None else int(raw_last)
        since = state["turns"] - last_refresh
        do_refresh = mission_changed or (since >= interval)

    inbox_msgs = _drain_inbox(project, sid8, state["offsets"])

    sections: list[str] = []
    if do_refresh:
        state["last_refresh_turn"] = state["turns"]
        if mission_mtime:
            state["mission_mtime"] = mission_mtime
        if mission_text:
            tag = "UPDATED " if (mission_changed and not is_start) else ""
            sections.append(f"MISSION STATE ({tag}.claude/mission-state.md):\n{mission_text}")
        seats = _read_seats_card(now_ts)
        if seats:
            sections.append(f"RUNTIME SEATS & QUOTA:\n{seats}")
        if not is_start and state["turns"] >= 45 and state["turns"] % 15 == 0:
            sections.append(
                f"SESSION HYGIENE (turn {state['turns']}): context has compacted or grown deep — "
                "re-check standing auth/graveyard above and consider rolling cleanly to a fresh "
                "checkpointed session at the next milestone."
            )

    if inbox_msgs:
        sections.append(
            f"PEER INBOX ({project}, {len(inbox_msgs)} unread — verify before acting):\n"
            + "\n".join(inbox_msgs)
        )

    _save_state(sid8, state)

    if not sections:
        return {}

    body = "\n\n".join(sections)
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": body,
        }
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Runtime state refresh hook and peer inbox writer.")
    ap.add_argument("--post", default="", help="Post a message to the project's peer inbox and exit.")
    ap.add_argument("--to", default="broadcast", help="Recipient: 'broadcast' or peer session 8-char ID.")
    ap.add_argument("--from", dest="sender", default="", help="Sender label (default: session id prefix).")
    ap.add_argument("--cwd", default="", help="Project directory (default: current working directory).")
    args = ap.parse_args(argv)

    if args.post:
        path = post_inbox_message(args.cwd or os.getcwd(), args.post, to=args.to, sender=args.sender)
        print(f"posted to {path}")
        return 0

    try:
        raw = sys.stdin.read()
        env = json.loads(raw) if raw.strip() else {}
        if not isinstance(env, dict):
            return 0
        out = handle_payload(env)
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 — fail-open boundary
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
