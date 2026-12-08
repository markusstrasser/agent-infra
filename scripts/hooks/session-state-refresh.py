#!/usr/bin/env python3
"""session-state-refresh.py — compact runtime state refresher + peer inbox drain.

Combats late-session context rot (64% steering tax past Turn 60 in 2026-11-19..12-03
audit), 14.1% repeated model/quota routing nudges, and 13% manual copy-paste between
peer sessions across agy, Claude Code, and Codex.

What it emits (only what is present & relevant; typically ~120-250 tokens):
  1. Mission State   — `<repo>/.claude/mission-state.md` (<=2200 chars / <=40 lines:
                       standing auth, spend cap, graveyard of ruled-out ideas, active
                       ledger path). Preserves Graveyard / Next Priorities tail blocks
                       when truncating oversized files.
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

Also ships 1-command CLI writers for peer inbox notes and mid-turn STOP files:
    python3 scripts/hooks/session-state-refresh.py --post "message" [--to broadcast|<sid8>] [--from <label>] [--cwd <dir>]
    python3 scripts/hooks/session-state-refresh.py --stop <sid8|project> "reason" [--from <label>] [--cwd <dir>]
    python3 scripts/hooks/session-state-refresh.py --clear-stop <sid8|project> [--cwd <dir>]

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
BROADCAST_TTL_S = 24 * 3600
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


def _stop_root() -> Path:
    return Path(os.environ.get("AGENT_STOP_DIR", Path.home() / ".claude" / "STOP"))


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


_PROTECTED_HEADING_RE = re.compile(
    r"^(#{1,6})\s+.*?\b(?:graveyard|(?:next\s+)?priorit\w*|ruled[- ]?out|do\s+not\s+retry)\b",
    re.IGNORECASE,
)
_PROTECTED_BULLET_RE = re.compile(
    r"^([ \t]*)[-*]\s+(?:\*{1,2})?(?:graveyard|(?:next\s+)?priorit\w*|ruled[- ]?out|do\s+not\s+retry)\b",
    re.IGNORECASE,
)
_GRAVEYARD_RE = re.compile(r"\b(?:graveyard|ruled[- ]?out|do\s+not\s+retry)\b", re.IGNORECASE)
_ANY_HEADING_RE = re.compile(r"^(#{1,6})\s+")


def _line_indent(line: str) -> int:
    expanded = line.expandtabs(2)
    return len(expanded) - len(expanded.lstrip(" "))


def _partition_mission_lines(lines: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Split mission-state lines into (body, next_priority_protected, graveyard_protected).

    Preserves heading blocks (`## Graveyard`, `## Next Priorities`) and bullet blocks
    (`- **Graveyard:**`, `- **Next Priorities:**` plus indented sub-bullets) so
    truncating oversized files drops earlier verbose bullets instead of dead-end history.
    """
    body: list[str] = []
    other_protected: list[str] = []
    graveyard: list[str] = []

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        mh = _PROTECTED_HEADING_RE.match(ln)
        if mh:
            lvl = len(mh.group(1))
            block = [ln]
            i += 1
            while i < n:
                nxt_h = _ANY_HEADING_RE.match(lines[i])
                if nxt_h and len(nxt_h.group(1)) <= lvl:
                    break
                block.append(lines[i])
                i += 1
            while len(block) > 1 and not block[-1].strip():
                block.pop()
            if _GRAVEYARD_RE.search(ln):
                graveyard.extend(block)
            else:
                other_protected.extend(block)
            continue

        mb = _PROTECTED_BULLET_RE.match(ln)
        if mb:
            base_ind = len(mb.group(1).expandtabs(2))
            block = [ln]
            i += 1
            while i < n:
                cur = lines[i]
                if not cur.strip():
                    j = i + 1
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and _line_indent(lines[j]) > base_ind:
                        block.append(cur)
                        i += 1
                        continue
                    break
                if _line_indent(cur) > base_ind:
                    block.append(cur)
                    i += 1
                else:
                    break
            if _GRAVEYARD_RE.search(ln):
                graveyard.extend(block)
            else:
                other_protected.extend(block)
            continue

        body.append(ln)
        i += 1

    return body, other_protected, graveyard


def _fit_lines(lines: list[str], char_budget: int, line_budget: int) -> str:
    """Keep as many leading lines as fit within char_budget and line_budget."""
    if char_budget <= 0 or line_budget <= 0 or not lines:
        return ""
    kept: list[str] = []
    used = 0
    for ln in lines[:line_budget]:
        sep = 1 if kept else 0
        if used + sep + len(ln) <= char_budget:
            kept.append(ln)
            used += sep + len(ln)
        else:
            if not kept and char_budget > 20:
                kept.append(ln[:char_budget].rstrip())
            break
    return "\n".join(kept).rstrip()


def _read_mission_state(root: Path | None) -> tuple[str, float]:
    if root is None:
        return "", 0.0
    p = root / ".claude" / "mission-state.md"
    if not p.is_file():
        return "", 0.0
    try:
        mtime = p.stat().st_mtime
        raw_text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", 0.0

    raw_bytes = len(raw_text.encode("utf-8"))
    lines = raw_text.splitlines()
    full_text = "\n".join(lines).strip()
    if len(lines) <= MISSION_MAX_LINES and len(full_text) <= MISSION_MAX_CHARS:
        return full_text, mtime

    body_lines, other_prot, graveyard_lines = _partition_mission_lines(lines)
    protected_lines = [*other_prot, *graveyard_lines]

    if not protected_lines:
        notice = (
            f"[... truncated ({raw_bytes} bytes, {len(lines)} lines); "
            f"keep .claude/mission-state.md <={MISSION_MAX_CHARS} chars / <=40 lines (hard cap {MISSION_MAX_LINES})]"
        )
        head = _fit_lines(body_lines, MISSION_MAX_CHARS - len(notice) - 1, max(1, MISSION_MAX_LINES - 1))
        return (f"{head}\n{notice}" if head else notice), mtime

    notice = (
        f"[... middle truncated ({raw_bytes} bytes, {len(lines)} lines); "
        f"keep .claude/mission-state.md <={MISSION_MAX_CHARS} chars / <=40 lines (hard cap {MISSION_MAX_LINES})]"
    )
    tail_budget = MISSION_MAX_CHARS - len(notice) - 2
    protected_text = "\n".join(protected_lines).strip()

    if len(protected_text) > tail_budget:
        # Protected blocks alone exceed budget: prioritize Graveyard verbatim, then fit Next Priorities.
        gy_text = "\n".join(graveyard_lines).strip()
        if gy_text:
            if len(gy_text) > tail_budget:
                gy_text = gy_text[:tail_budget].rstrip()
            rem = tail_budget - len(gy_text) - 1
            np_text = _fit_lines(other_prot, rem, max(0, MISSION_MAX_LINES - len(graveyard_lines) - 2))
            protected_text = f"{np_text}\n{gy_text}" if np_text else gy_text
        else:
            protected_text = _fit_lines(protected_lines, tail_budget, max(1, MISSION_MAX_LINES - 2))

    body_char_budget = MISSION_MAX_CHARS - len(protected_text) - len(notice) - 2
    body_line_budget = max(1, MISSION_MAX_LINES - len(protected_text.splitlines()) - 1)
    head = _fit_lines(body_lines, body_char_budget, body_line_budget)

    parts = [part for part in (head, notice, protected_text) if part]
    return "\n".join(parts), mtime


def _fmt_delta(seconds: float) -> str:
    if seconds <= 0:
        return "now"
    if seconds < 3600:
        return f"{round(seconds / 60)}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _exhaustion_note(lines: list[str], now: float, reset_ts: float) -> str:
    """At the last ~24h burn of the current 7d window, warn when the meter hits 100% before it resets."""
    points = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 5 or not parts[3] or parts[4] != f"{reset_ts:.0f}":
            continue
        try:
            points.append((datetime.fromisoformat(parts[0]).timestamp(), float(parts[3])))
        except ValueError:
            continue
    recent = [point for point in points if point[0] >= now - 86400]
    if len(recent) < 2 or recent[-1][0] - recent[0][0] < 3 * 3600:
        return ""
    hours = (recent[-1][0] - recent[0][0]) / 3600
    burn = (recent[-1][1] - recent[0][1]) / hours
    if burn <= 0:
        return ""
    left = (100 - recent[-1][1]) / burn * 3600
    if now + left >= reset_ts:
        return ""
    return f" [QUOTA-CLIFF: {burn:.1f}%/h over {hours:.0f}h exhausts in ~{_fmt_delta(left)}, before reset]"


def _read_claude_meter(now: float) -> str:
    tsv = _cache_dir() / "rate-limits.tsv"
    if not tsv.is_file():
        return ""
    try:
        size = tsv.stat().st_size
        with tsv.open("rb") as fh:
            if size > 262144:  # about a day of minute rows, for the 7d burn forecast
                fh.seek(size - 262144)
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
            bits.append(f"{label}={pct}% (resets in {_fmt_delta(reset_ts - now)})"
                        + (_exhaustion_note(lines, now, reset_ts) if label == "7d" else ""))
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


def _parse_iso_ts(raw: str) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _drain_inbox(
    project: str,
    sid8: str,
    offsets: dict[str, int],
    *,
    now_ts: float | None = None,
) -> list[str]:
    inbox_dir = _inbox_root() / project
    if not inbox_dir.is_dir():
        return []
    now_val = time.time() if now_ts is None else now_ts
    try:
        bcast_ttl = float(os.environ.get("AGENT_INBOX_BROADCAST_TTL_S", str(BROADCAST_TTL_S)))
    except ValueError:
        bcast_ttl = float(BROADCAST_TTL_S)
    targets = [(inbox_dir / "broadcast.jsonl", True)]
    if sid8:
        targets.append((inbox_dir / f"{sid8}.jsonl", False))

    drained: list[str] = []
    for path, is_broadcast in targets:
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
            raw_ts = str(obj.get("ts") or "")
            if is_broadcast and bcast_ttl > 0:
                msg_ts = _parse_iso_ts(raw_ts)
                if msg_ts is not None and (now_val - msg_ts) > bcast_ttl:
                    continue  # drop stale broadcasts so new sessions don't get days-old alerts
            ts_label = raw_ts[5:16].replace("T", " ") if len(raw_ts) >= 16 else raw_ts
            prefix = f"[{ts_label} from {sender}]" if ts_label else f"[from {sender}]"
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

    inbox_msgs = _drain_inbox(project, sid8, state["offsets"], now_ts=now_ts)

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


def _resolve_stop_target(target: str, cwd: str) -> str:
    raw = target.strip()
    if raw.lower() in ("project", "."):
        _, project = _repo_root_and_project(cwd or os.getcwd())
        return project
    safe = re.sub(r"[^a-zA-Z0-9._-]", "", raw)[:64]
    if not safe or safe in (".", ".."):
        raise ValueError(f"invalid STOP target: {target!r}")
    return safe


def write_stop_file(target: str, reason: str, *, cwd: str = "", sender: str = "") -> Path:
    safe_target = _resolve_stop_target(target, cwd)
    stop_dir = _stop_root()
    stop_dir.mkdir(parents=True, exist_ok=True)
    path = stop_dir / safe_target
    who = (
        sender
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")[:8]
        or os.environ.get("CLAUDE_SESSION_ID", "")[:8]
        or "operator"
    )
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    msg = reason.strip() or "Halt immediately and await operator instructions."
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(f"STOP ({ts} from {who}): {msg}\n", encoding="utf-8")
    tmp.replace(path)
    return path


def clear_stop_file(target: str, *, cwd: str = "") -> tuple[Path, bool]:
    safe_target = _resolve_stop_target(target, cwd)
    path = _stop_root() / safe_target
    if path.is_file():
        path.unlink()
        return path, True
    return path, False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Runtime state refresh hook, peer inbox writer, and STOP helper.")
    ap.add_argument("--post", default="", help="Post a message to the project's peer inbox and exit.")
    ap.add_argument("--to", default="broadcast", help="Recipient: 'broadcast' or peer session 8-char ID.")
    ap.add_argument("--from", dest="sender", default="", help="Sender label (default: session id prefix).")
    ap.add_argument("--cwd", default="", help="Project directory (default: current working directory).")
    ap.add_argument(
        "--stop",
        nargs=2,
        metavar=("TARGET", "REASON"),
        default=None,
        help="Write a mid-turn PreToolUse STOP file for <sid8|session_id|project_slug|project> and exit.",
    )
    ap.add_argument(
        "--clear-stop",
        default="",
        metavar="TARGET",
        help="Remove a previously written PreToolUse STOP file and exit.",
    )
    args = ap.parse_args(argv)

    if args.stop is not None:
        target, reason = args.stop
        path = write_stop_file(target, reason, cwd=args.cwd or os.getcwd(), sender=args.sender)
        print(f"stopped {path}")
        return 0

    if args.clear_stop:
        path, removed = clear_stop_file(args.clear_stop, cwd=args.cwd or os.getcwd())
        print(f"{'cleared' if removed else 'not found:'} {path}")
        return 0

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
