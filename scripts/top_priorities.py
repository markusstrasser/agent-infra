#!/usr/bin/env python3
"""top_priorities.py — the loop's end-of-run answer to "what should we PLAN next?"

The outer loop kept reporting "verified noop / all green" while real work sat
undone — because it watched proxies (hooks/launchd/indexer), never surfaced a
ranked list, and the one aggregator that existed (propose-work.py) drowned real
items under transient noise (stale-agent jsonl, other-repos' uncommitted edits).
(2026-06-14, user: "it should mention after each run the top 10 priorities that
should be planned.")

This pulls ONLY high-signal, actionable, plannable sources, ranks by leverage,
and emits a tight Top-N. It deliberately EXCLUDES the transient proxy noise that
made the morning-brief unreadable. Deterministic, read-only, ~$0.

Sources (highest-leverage first):
  - broken tools actively failing in real use  (observe/scan_tool_failures.py)
  - decisions-pending/  (value blocked on a human yes/no, already drafted)
  - improvement-log.md  [ ] genuinely-open actionable items (NOT [obs]/[x]/...)
  - doctor.py REAL fails/warns  (excludes stale-agent / uncommitted / mcp / memory)
  - stale .claude/plans/  (started, not finished)
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from common.improvement_log import closed_headers

import shell_env_loop_gate

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home()
IMPROVEMENT_LOG = REPO / "improvement-log.md"
DECISIONS_PENDING = REPO / "decisions-pending"
FAILURES_SCRIPT = HOME / "Projects" / "skills" / "observe" / "scripts" / "scan_tool_failures.py"
PLANS_DIR = REPO / ".claude" / "plans"

# doctor warnings that are transient/by-design noise, NOT plannable priorities
DOCTOR_NOISE = ("stale-agent", "git:uncommitted", "mcp", "memory:", "CLAUDE.md")

# class -> base leverage score
SCORE = {
    "broken-tool": 100,
    "pending-decision": 80,
    "open-finding": 60,
    "doctor": 50,
    "stale-plan": 40,
    "invocation-noise": 35,  # installed-dep-under-bare-python / wrong-cwd — agent hygiene, NOT a broken tool
}


# A tool-failure cluster whose LAST occurrence is older than this (no re-failure
# since) is presumed resolved — most often a guard/fix landed and the 14d scan
# window is just trailing pre-fix failures. Applied uniformly to every failure
# branch (broken-cli, missing-module, import-error) so the digest never surfaces
# a solved problem as a top priority. Conservative: a tool failing in active use
# re-fails within days; one idle this long isn't currently blocking anyone.
FAILURE_STALE_DAYS = 3


def _age_days(last_seen: str) -> int | None:
    """Whole days since a 'YYYY-MM-DDTHH:MM' last_seen stamp; None if unparseable."""
    if not last_seen:
        return None
    try:
        ts = datetime.fromisoformat(last_seen[:16]).replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).days
    except (ValueError, TypeError):
        return None


def _run_json(cmd: list[str], timeout: int = 45) -> list | dict | None:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
        return json.loads(out) if out.strip() else None
    except Exception:
        return None


def _module_importable(name: str) -> bool:
    """True if the top-level module resolves in THIS (repo) env — meaning a
    `No module named X` failure was an INVOCATION error (bare python / wrong
    cwd), not a missing dependency. find_spec locates without executing the
    target; we only probe the top-level package and swallow every error."""
    try:
        return importlib.util.find_spec(name.split(".", 1)[0]) is not None
    except (ImportError, ValueError, ModuleNotFoundError, AttributeError):
        return False


def broken_tools() -> list[dict]:
    if not FAILURES_SCRIPT.exists():
        return []
    rows = _run_json(["python3", str(FAILURES_SCRIPT), "--days", "14", "--json"]) or []
    out: list[dict] = []
    dep_mods, dep_fails, dep_days, dep_fresh = [], 0, 0, None
    shell_gate = shell_env_loop_gate.assess(days=14, failures=rows)
    shell_env_actionable = bool(shell_gate.get("promote_actionable"))
    for r in rows:
        cluster = str(r.get("cluster", ""))
        days, fails = r.get("distinct_days", 0), r.get("fails", 0)
        age = _age_days(r.get("last_seen", ""))
        # Uniform recency gate: a cluster that hasn't re-failed in FAILURE_STALE_DAYS
        # is presumed resolved (see constant). Skip it on every branch below.
        if age is not None and age > FAILURE_STALE_DAYS:
            continue
        # broken-cli (a specific CLI can't start) stays its OWN priority — distinct, high
        if cluster.startswith("broken-cli"):
            age_str = f", last {age}d ago" if age is not None else ""
            out.append({
                "klass": "broken-tool",
                "score": SCORE["broken-tool"] + min(days, 20),
                "title": f"Broken CLI: {cluster}",
                "why": f"{fails} fails / {days}d{age_str} — {r.get('sample','')[:70]}",
                "action": "fix the editable/entry-point; verify with a live run",
            })
        # missing-module:* are largely ONE root cause (bare-python/uvx invocation
        # or absent env deps) — collapse into a single priority, don't spam 8 rows
        elif cluster.startswith("missing-module:") and days >= 2:
            dep_mods.append(cluster.split(":", 1)[1])
            dep_fails += fails
            dep_days = max(dep_days, days)
            if age is not None:
                dep_fresh = age if dep_fresh is None else min(dep_fresh, age)
        elif cluster.startswith("import-error") and days >= 2:
            out.append({
                "klass": "broken-tool",
                "score": SCORE["broken-tool"] + min(days, 20) - 5,
                "title": "Recurring ImportError (code/refactor break)",
                "why": f"{fails} fails / {days}d — {r.get('sample','')[:70]}",
                "action": "find the stale import vs moved symbol; fix the caller",
            })
        elif cluster.startswith("zsh-env:") and days >= 2 and shell_env_actionable:
            kind = cluster.split(":", 1)[1]
            age_str = f", last {age}d ago" if age is not None else ""
            out.append({
                "klass": "broken-tool",
                "score": SCORE["broken-tool"] + min(days, 15),
                "title": f"Shell env: zsh {kind} ({cluster})",
                "why": f"{fails} fails / {days}d{age_str} — {r.get('sample','')[:60]}",
                "action": "run `doctor.py` shell-env checks; fix agent-zsh-safe + Cursor hooks",
            })
    if dep_mods:
        # Truth-in-headline: a module that imports fine in THIS env was a
        # bare-python/wrong-cwd INVOCATION error, not a missing dep. Splitting
        # them stops this cluster from false-claiming "broken-tool #1" every tick
        # (verified 2026-06-24: the whole cluster — incl. duckdb 18 fails — is
        # invocation noise; `uv run python3 -c 'import duckdb'` succeeds).
        installed = sorted({m for m in dep_mods if _module_importable(m)})
        unresolved = sorted({m for m in dep_mods if m not in installed})
        # Only genuinely-unresolved modules carry any broken-ish weight — and even
        # then framed as "verify", since most are wrong-cwd local modules of other
        # projects, not a dep this repo can add.
        klass = "invocation-noise"
        score = SCORE["invocation-noise"] + min(dep_days, 10) + (5 if unresolved else 0)
        inst_s = f"{len(installed)} import fine under `uv run` (installed, run under bare python: {', '.join(installed[:5])})" if installed else ""
        unres_s = f"{len(unresolved)} unresolved (likely wrong-cwd local modules: {', '.join(unresolved[:5])})" if unresolved else ""
        out.append({
            "klass": klass,
            "score": score,
            "title": f"Bare-python / wrong-cwd invocation noise — {len(dep_mods)} modules ({len(installed)} installed, {len(unresolved)} unresolved)",
            "why": f"{dep_fails} fails / {dep_days}d (freshest {dep_fresh}d ago). " + " · ".join(s for s in (inst_s, unres_s) if s) + ". NOT missing deps for the installed ones.",
            "action": "guard the invocation site (bare-python → `uv run`; fix cwd) — do NOT add deps for installed modules. Verify only an unresolved module that a real project DECLARES yet lacks.",
        })
    return out


def pending_decisions() -> list[dict]:
    if not DECISIONS_PENDING.is_dir():
        return []
    out = []
    for f in sorted(DECISIONS_PENDING.glob("*.md")):
        if f.name == "README.md":
            continue
        title = ""
        for line in f.read_text().splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        out.append({
            "klass": "pending-decision",
            "score": SCORE["pending-decision"],
            "title": f"Decide: {title or f.stem}",
            "why": f"drafted, awaiting your yes/no — {f.name}",
            "action": f"review decisions-pending/{f.name}",
        })
    return out


def open_findings() -> list[dict]:
    """Genuinely-open actionable items only.

    Two shapes in improvement-log.md:
      ### [date] [ ] TITLE …     ← actionable section (header carries the box)
      - [ ] **TITLE** …          ← top-level bullet (no ###)

    Do NOT treat a nested `- **Status:** [ ] proposed` under a behavioral/retro
    header (no `[ ]` in the ### title) as open work — that was the April noise
    class (51 false positives vs 3 real dated HOOKs; harvest 2026-07-09).
    """
    if not IMPROVEMENT_LOG.exists():
        return []
    out, seen = [], set()
    text = IMPROVEMENT_LOG.read_text()
    closed = closed_headers(text)  # entries closed by an appended line (the log is append-only)
    for line in text.splitlines():
        if line.startswith("### ") and re.search(r"\[\s\]", line) and line.strip() not in closed:
            header = line[4:].strip()
            if header not in seen:
                seen.add(header)
                out.append({
                    "klass": "open-finding",
                    "score": SCORE["open-finding"],
                    "title": header[:90],
                    "why": "dated [ ] section in improvement-log",
                    "action": "scope + plan, or fix if cheap/local",
                })
        elif re.match(r"^- \[\s\] \*\*", line):
            title = re.sub(r"^- \[\s\] \*\*(.+?)\*\*.*$", r"\1", line).strip()
            if title and title not in seen:
                seen.add(title)
                out.append({
                    "klass": "open-finding",
                    "score": SCORE["open-finding"],
                    "title": title[:90],
                    "why": "top-level [ ] bullet in improvement-log",
                    "action": "scope + plan, or fix if cheap/local",
                })
    return out


def doctor_real() -> list[dict]:
    rows = _run_json(["uv", "run", "python3", str(REPO / "scripts" / "doctor.py"), "--json"]) or []
    out = []
    for r in rows:
        if r.get("status") not in ("fail", "warn"):
            continue
        name = r.get("name", "")
        if any(name.startswith(n) or n in name for n in DOCTOR_NOISE):
            continue
        out.append({
            "klass": "doctor",
            "score": SCORE["doctor"] + (15 if r["status"] == "fail" else 0),
            "title": f"Health: {name}",
            "why": r.get("message", "")[:90],
            "action": "diagnose + fix the mechanical issue",
        })
    return out


def stale_plans(days: int = 7) -> list[dict]:
    if not PLANS_DIR.is_dir():
        return []
    now = datetime.now(timezone.utc).timestamp()
    out = []
    for f in PLANS_DIR.glob("*.md"):
        age_d = (now - f.stat().st_mtime) / 86400
        if age_d > days:
            out.append({
                "klass": "stale-plan",
                "score": SCORE["stale-plan"],
                "title": f"Stale plan: {f.stem[:80]}",
                "why": f"untouched {age_d:.0f}d — finish or drop",
                "action": "resume, or archive if abandoned",
            })
    return out


def gather() -> list[dict]:
    items: list[dict] = []
    sources = (broken_tools, pending_decisions, open_findings, doctor_real, stale_plans)
    # broken_tools and doctor_real are I/O-bound subprocesses; serial they pushed
    # `pulse status` past the surface phase's 120s timeout.
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futures = [(src, pool.submit(src)) for src in sources]
    for src, fut in futures:
        try:
            items.extend(fut.result())
        except Exception as e:  # one bad source never sinks the digest
            items.append({"klass": "doctor", "score": 1,
                          "title": f"(priorities source {src.__name__} errored)",
                          "why": str(e)[:80], "action": "fix the priorities scanner"})
    items.sort(key=lambda x: x["score"], reverse=True)
    return items


def render(items: list[dict], top: int) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    lines = [f"# Top priorities to plan — {stamp}", ""]
    if not items:
        lines.append("_Nothing actionable surfaced. If this persists, the scanner's coverage is wrong, not the system perfect._")
        return "\n".join(lines) + "\n"
    for i, x in enumerate(items[:top], 1):
        lines.append(f"{i}. **[{x['klass']}]** {x['title']}")
        lines.append(f"   - why: {x['why']}")
        lines.append(f"   - → {x['action']}")
    extra = len(items) - top
    if extra > 0:
        lines.append(f"\n_(+{extra} more below the cut)_")
    return "\n".join(lines) + "\n"


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Ranked Top-N plannable priorities across repos.")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--out", default=str(REPO / "PRIORITIES.md"), help="digest path (gitignored)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    items = gather()
    if args.json:
        print(json.dumps(items[: args.top], indent=2))
        return 0
    digest = render(items, args.top)
    try:
        Path(args.out).write_text(digest)
    except Exception:
        pass
    print(digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
