#!/usr/bin/env python3
"""agy-session-bridge.py — SessionStart bridge for Claude project infra in Antigravity (`agy`).

Invoked through `agy_hook_shim.py --event SessionStart`. Keeps all Claude checkpoint
selection single-sourced in `~/Projects/skills/hooks/checkpoint_resume.py`, while
bridging the gaps specific to `agy`:
  1. Surfaces `<repo>/CLAUDE.md` (and `.claude/rules/*.md`) when neither `AGENTS.md`
     nor `GEMINI.md` exists at the project root (`agy` does not auto-load `CLAUDE.md`).
  2. Surfaces active `.claude/checkpoint*.md` files with honest session provenance
     via `checkpoint_resume.py`, and names this session's own checkpoint target
     `<root>/.claude/checkpoint-<sid8>.md` (since `agy` has no `PreCompact` hook).
  3. Registers the live `agy` process in `~/.claude/active-agents.json` (atomic write)
     and surfaces live peer work-claims in `<root>/.claude/active_work/*.json`
     without touching `<root>/.claude/current-session-id` (owned by Claude Code).
  4. Surfaces incomplete `.claude/plans/*.md` (`status: partial|running`), overview
     paths, and recent commits (`git log --oneline -5`).

Fail-open by design: emits `{}` and exits 0 on any internal error.
"""
# Gov-ID: hook:agy-session-bridge
# goal: bridge Claude project CLAUDE.md, checkpoints, plans, and active-agents into agy SessionStart
# verifier: scripts/test_agy_session_bridge.py
# blast_radius: shared
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SKILLS_HOOKS_DIR = Path.home() / "Projects" / "skills" / "hooks"
if str(SKILLS_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_HOOKS_DIR))

try:
    import checkpoint_resume as _ckpt  # type: ignore[import-not-found]
except Exception:  # noqa: BLE001 — fail open if skills repo absent
    _ckpt = None

_ACTIVE_AGENTS_TTL_S = 7200
_CLAIM_TTL_DEFAULT_MIN = 30
_HANDWRITTEN_MAX_AGE_DAYS = 7


def _project_root(cwd: str) -> str:
    if not cwd:
        return ""
    if _ckpt is not None:
        try:
            root = _ckpt.project_root(cwd)
            if root:
                return root
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return cwd
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        top = proc.stdout.strip()
        if proc.returncode == 0 and top:
            return top
    except (OSError, subprocess.SubprocessError):
        pass
    return cwd


def _resolve_pid() -> int:
    raw = os.environ.get("CLAUDE_PID", "").strip()
    if raw.isdigit() and int(raw) > 1:
        return int(raw)
    return os.getppid()


def _register_active_agent(session: str, root: str, pid: int, now: float) -> None:
    if not session or not root or pid <= 1:
        return
    agents_path = Path(
        os.environ.get("AGY_ACTIVE_AGENTS_FILE")
        or (Path.home() / ".claude" / "active-agents.json")
    )
    entries: list[dict[str, Any]] = []
    if agents_path.is_file():
        try:
            loaded = json.loads(agents_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                for entry in loaded:
                    if not isinstance(entry, dict):
                        continue
                    if now - float(entry.get("started_at", 0) or 0) >= _ACTIVE_AGENTS_TTL_S:
                        continue
                    try:
                        os.kill(int(entry["pid"]), 0)
                    except PermissionError:
                        pass
                    except (OSError, KeyError, TypeError, ValueError):
                        continue
                    entries.append(entry)
        except (OSError, ValueError):
            entries = []

    entries = [e for e in entries if e.get("session_id") != session]
    entries.append(
        {
            "session_id": session,
            "agent": "agy",
            "project": os.path.basename(root),
            "cwd": root,
            "started_at": now,
            "pid": pid,
        }
    )
    try:
        agents_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = agents_path.with_name(f"{agents_path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        os.replace(tmp, agents_path)
    except OSError:
        pass


def _live_work_claims(root: str, session: str, now: float) -> str:
    try:
        ttl_s = int(os.environ.get("CLAIM_TTL_MINUTES", str(_CLAIM_TTL_DEFAULT_MIN))) * 60
    except ValueError:
        ttl_s = _CLAIM_TTL_DEFAULT_MIN * 60
    claims: list[str] = []
    for path in sorted(glob.glob(os.path.join(root, ".claude", "active_work", "*.json"))):
        try:
            mtime = os.path.getmtime(path)
            if now - mtime > ttl_s:
                continue
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("session_id") == session:
            continue
        plans = data.get("plan_paths") or []
        plan = os.path.basename(plans[0]) if plans else "(no plan)"
        scope = str(data.get("scope_note") or "").strip()
        age_m = int((now - mtime) / 60)
        label = f"{plan} — {scope}" if scope else plan
        claims.append(f"{label} (pid {data.get('pid', '?')}, {age_m}m ago)")
    if not claims:
        return ""
    return "LIVE WORK-CLAIMS (coordinate/partition, do not duplicate): " + "; ".join(claims)


def _project_claude_md(root: str) -> str:
    root_path = Path(root)
    parts: list[str] = []
    claude_md = root_path / "CLAUDE.md"
    has_native = (root_path / "AGENTS.md").exists() or (root_path / "GEMINI.md").exists()
    if claude_md.is_file() and not has_native:
        parts.append(
            f"PROJECT CLAUDE.md (not auto-loaded by agy — read before editing): {claude_md}"
        )
    rules_dir = root_path / ".claude" / "rules"
    if rules_dir.is_dir():
        rule_files = sorted(str(p) for p in rules_dir.glob("*.md") if p.is_file())
        if rule_files:
            parts.append("PROJECT .claude/rules (read relevant files): " + ", ".join(rule_files[:10]))
    return "\n".join(parts)


def _checkpoint_context(root: str, session: str, now: float) -> str:
    claude_dir = Path(root) / ".claude"
    own_name = (
        _ckpt.handwritten_checkpoint_name(session)
        if (_ckpt is not None and hasattr(_ckpt, "handwritten_checkpoint_name"))
        else (f"checkpoint-{session[:8]}.md" if session else "checkpoint-<sid8>.md")
    )
    own_path = claude_dir / (own_name or "checkpoint-<sid8>.md")

    lines: list[str] = []
    if claude_dir.is_dir():
        listed_paths: set[str] = set()
        if _ckpt is not None:
            try:
                msg = _ckpt.resume_message(str(claude_dir), session, now=now).strip()
                if msg:
                    lines.append(f"CHECKPOINT: {msg}")
                sel = _ckpt.select_for_read(str(claude_dir), session, now=now)
                if isinstance(sel, dict):
                    listed_paths.add(os.path.abspath(sel["path"]))
                    for sib in sel.get("siblings") or []:
                        listed_paths.add(os.path.abspath(sib["path"]))
            except (OSError, ValueError, KeyError, TypeError):
                listed_paths.clear()

        # Also surface recent hand-written peer checkpoints (`checkpoint-<other>.md`) that
        # `select_for_read` skips (it only checks auto-* + own brief + curated checkpoint.md).
        peer_briefs: list[str] = []
        max_age_s = _HANDWRITTEN_MAX_AGE_DAYS * 86400
        for p in sorted(claude_dir.glob("checkpoint-*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.name.startswith("checkpoint-auto-"):
                continue
            abs_p = os.path.abspath(str(p))
            if abs_p in listed_paths:
                continue
            try:
                age_s = now - p.stat().st_mtime
            except OSError:
                continue
            if age_s > max_age_s:
                continue
            stamp = _ckpt.read_session_stamp(abs_p) if _ckpt is not None else None
            prov = f"stamped {stamp}" if stamp else "no session stamp"
            peer_briefs.append(f"`{abs_p}` ({prov}, {age_s / 3600:.1f}h old)")
            if len(peer_briefs) >= 2:
                break
        if peer_briefs:
            lines.append("RECENT HAND-WRITTEN CHECKPOINTS: " + "; ".join(peer_briefs))

    if lines:
        lines.append(
            f"Verify claimed commits against `git log` before trusting any checkpoint. "
            f"Write your own continuation/handoff brief to `{own_path}` stamped "
            f"`<!-- session: {session} -->`, and delete ONLY `{own_path}` once its tasks finish "
            f"(never delete peer checkpoints or curated `.claude/checkpoint.md`)."
        )
    elif claude_dir.is_dir():
        lines.append(
            f"CHECKPOINT TARGET (no pre-existing checkpoint): if pausing mid-task or handing off "
            f"to Claude, write `{own_path}` stamped `<!-- session: {session} -->` and remove only "
            f"that file when done."
        )
    return "\n".join(lines)


def _incomplete_plans(root: str) -> str:
    plans_dir = Path(root) / ".claude" / "plans"
    if not plans_dir.is_dir():
        return ""
    found: list[str] = []
    for f in sorted(plans_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
        if not m:
            continue
        status = ""
        completed = 0
        for line in m.group(1).splitlines():
            if line.startswith("status:"):
                status = line.split(":", 1)[1].strip()
            elif line.startswith("completed_phases:"):
                val = line.split(":", 1)[1].strip()
                if val.startswith("[") and val.endswith("]"):
                    completed = len([v.strip() for v in val[1:-1].split(",") if v.strip()])
        if status in ("partial", "running"):
            total = len(re.findall(r"^### Phase", text, re.MULTILINE))
            found.append(f"`{f}` ({status}, {completed}/{total} phases)")
            if len(found) >= 2:
                break
    if not found:
        return ""
    return "INCOMPLETE PLANS: " + "; ".join(found)


def _overview_paths(root: str) -> str:
    ov_dir = Path(root) / ".claude" / "overviews"
    if not ov_dir.is_dir():
        return ""
    files = sorted(str(p) for p in ov_dir.glob("*-overview.md") if p.is_file())
    if not files:
        return ""
    return "CODEBASE OVERVIEWS: " + ", ".join(files[:6])


def _recent_commits(root: str) -> str:
    if not (Path(root) / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", root, "log", "--oneline", "-5", "--no-decorate"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        return ""
    return "RECENT COMMITS:\n" + out


def build_context(payload: dict[str, Any], *, now: float | None = None) -> str:
    now_ts = time.time() if now is None else now
    session = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()
    if not cwd or not os.path.isdir(cwd):
        return ""
    root = _project_root(cwd)
    if not root or not os.path.isdir(root):
        return ""

    _register_active_agent(session, root, _resolve_pid(), now_ts)

    sections = [
        _project_claude_md(root),
        _checkpoint_context(root, session, now_ts),
        _live_work_claims(root, session, now_ts),
        _incomplete_plans(root),
        _overview_paths(root),
        _recent_commits(root),
    ]
    return "\n\n".join(s for s in sections if s.strip())


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}

    try:
        ctx = build_context(payload)
    except Exception:  # noqa: BLE001 — fail-open boundary
        ctx = ""

    if ctx:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": ctx,
                    }
                }
            )
        )
    else:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
