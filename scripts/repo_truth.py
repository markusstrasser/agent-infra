#!/usr/bin/env python3
# Gov-ID: tool:repo-truth
# goal: deterministic $0 repo truth receipt (net LOC, unwired modules, suite lag, worktree footprint) in <2s.
# verifier: scripts/tests/test_repo_truth.py
# blast_radius: local
"""repo_truth.py — deterministic $0 repository truth receipt.

Answers four structural questions about a git repo in <2s with stdlib Python only:
  1. Net LOC by top-level directory over --since (48h, 7d, ISO date, or commit ref).
  2. Shadow / unwired new modules: newly added .py/.rs/.ts/.tsx files outside
     tests/docs/scratch with zero non-test code/config references in the repo.
  3. Suite lag: commits on HEAD since the latest green test run in
     ~/.claude/test-health.jsonl for this repo.
  4. Worktree footprint: count + total disk size of .claude/worktrees/* and
     matching ~/.gemini/antigravity-cli/worktrees entries.

Usage:
    uv run python3 scripts/repo_truth.py [--repo PATH] [--since 48h] [--json] [--short]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_TEST_HEALTH = Path.home() / ".claude" / "test-health.jsonl"
DEFAULT_AGY_WORKTREES = Path.home() / ".gemini" / "antigravity-cli" / "worktrees"

SOURCE_EXTS = frozenset({".py", ".rs", ".ts", ".tsx"})
SCAN_EXTS = frozenset({
    ".py", ".rs", ".ts", ".tsx", ".js", ".jsx",
    ".sh", ".bash", ".zsh",
    ".toml", ".json", ".yaml", ".yml", ".cfg", ".ini",
})
SCAN_BASENAMES = frozenset({
    "justfile", "Justfile", "Makefile", "GNUmakefile", "Dockerfile", "BUILD", "BUILD.bazel",
})
EXCLUDED_DIR_PARTS = frozenset({
    "tests", "test", "__tests__", "docs", "scratch", ".scratch",
})
EXCLUDED_TEST_SUFFIXES = (
    "_test.py", "_test.rs", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx",
)
CONTAINER_ENTRY_NAMES = frozenset({"__init__.py", "mod.rs", "index.ts", "index.tsx"})
CRATE_ROOT_NAMES = frozenset({"lib.rs", "main.rs"})

_DURATION_RE = re.compile(r"^(\d+)\s*([mhdw])$", re.IGNORECASE)
_RENAME_BRACE_RE = re.compile(r"(.*)\{([^{}]*?)\s*=>\s*([^{}]*?)\}(.*)")


def _run_git(repo: Path, args: list[str], *, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _resolve_repo_root(repo: str | Path) -> Path | None:
    p = Path(repo).expanduser()
    if not p.exists():
        return None
    target = p if p.is_dir() else p.parent
    try:
        proc = _run_git(target, ["rev-parse", "--show-toplevel"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    top = proc.stdout.strip()
    return Path(top).resolve() if top else None


def _build_since_args(repo: Path, since: str) -> tuple[list[str], str]:
    """Translate --since into git log arguments plus a normalized descriptor."""
    raw = (since or "48h").strip()
    m = _DURATION_RE.match(raw)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        delta = {
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }[unit]
        cutoff = (datetime.now(UTC) - delta).replace(microsecond=0)
        iso = cutoff.isoformat().replace("+00:00", "Z")
        return [f"--since={iso}"], raw

    # Check if `since` is a valid commit ref (e.g. HEAD~10, main~5, SHA).
    try:
        rev = _run_git(repo, ["rev-parse", "--verify", "--quiet", f"{raw}^{{commit}}"], timeout=3.0)
        if rev.returncode == 0 and rev.stdout.strip():
            return [f"{raw}..HEAD"], raw
    except (OSError, subprocess.TimeoutExpired):
        pass

    return [f"--since={raw}"], raw


def _normalize_numstat_path(raw_path: str) -> str:
    """Resolve git numstat rename syntax to the destination path."""
    path = raw_path.strip()
    m = _RENAME_BRACE_RE.match(path)
    if m:
        prefix, _old, new, suffix = m.groups()
        joined = f"{prefix}{new}{suffix}"
        return re.sub(r"//+", "/", joined).lstrip("/")
    if " => " in path:
        return path.split(" => ", 1)[1].strip()
    return path


def collect_net_loc(repo: Path, since_args: list[str]) -> dict[str, Any]:
    """Net LOC by top-level directory over the --since window."""
    proc = _run_git(
        repo,
        ["log", *since_args, "--numstat", "--no-merges", "--format=COMMIT:%H"],
        timeout=10.0,
    )
    if proc.returncode != 0:
        return {
            "commits": 0,
            "total_ins": 0,
            "total_del": 0,
            "total_net": 0,
            "by_dir": [],
            "error": (proc.stderr or "").strip()[:200],
        }

    commits = 0
    dirs: dict[str, dict[str, int]] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("COMMIT:"):
            commits += 1
            continue
        if not line or "\t" not in line:
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        ins_s, del_s, raw_path = parts
        if ins_s == "-" or del_s == "-":
            continue
        try:
            ins = int(ins_s)
            dels = int(del_s)
        except ValueError:
            continue
        norm_path = _normalize_numstat_path(raw_path)
        top = norm_path.split("/", 1)[0] if "/" in norm_path else "."
        bucket = dirs.setdefault(top, {"ins": 0, "del": 0, "files": 0})
        bucket["ins"] += ins
        bucket["del"] += dels
        bucket["files"] += 1

    rows = [
        {
            "dir": d,
            "ins": v["ins"],
            "del": v["del"],
            "net": v["ins"] - v["del"],
            "files": v["files"],
        }
        for d, v in dirs.items()
    ]
    rows.sort(key=lambda r: (-abs(r["net"]), -(r["ins"] + r["del"]), r["dir"]))
    total_ins = sum(r["ins"] for r in rows)
    total_del = sum(r["del"] for r in rows)
    return {
        "commits": commits,
        "total_ins": total_ins,
        "total_del": total_del,
        "total_net": total_ins - total_del,
        "by_dir": rows,
    }


def _is_excluded_path(rel_path: str) -> bool:
    p = Path(rel_path)
    parts_low = [part.lower() for part in p.parts[:-1]]
    if any(part in EXCLUDED_DIR_PARTS for part in parts_low):
        return True
    name_low = p.name.lower()
    if name_low == "conftest.py" or name_low.startswith("test_"):
        return True
    return name_low.endswith(EXCLUDED_TEST_SUFFIXES)


def _is_scan_code_file(rel_path: str) -> bool:
    if _is_excluded_path(rel_path):
        return False
    p = Path(rel_path)
    if p.suffix.lower() in SCAN_EXTS:
        return True
    return p.name in SCAN_BASENAMES


def _reference_tokens(rel_path: str) -> list[str]:
    """Candidate tokens that a non-test importer or build config would use."""
    p = Path(rel_path)
    name = p.name
    tokens: list[str] = []
    if name in CONTAINER_ENTRY_NAMES:
        if p.parent.name and p.parent.name != ".":
            tokens.append(p.parent.name)
    elif name in CRATE_ROOT_NAMES:
        if p.parent.name == "src" and len(p.parents) >= 2 and p.parents[1].name:
            tokens.append(p.parents[1].name)
        elif p.parent.name and p.parent.name != ".":
            tokens.append(p.parent.name)
        tokens.append(p.stem)
    else:
        tokens.append(p.stem)
    return [t for t in dict.fromkeys(tokens) if len(t) >= 2]


def _count_loc(path: Path) -> int:
    try:
        with path.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _find_referenced_tokens(
    repo: Path,
    token_to_sources: dict[str, set[str]],
    scan_files: set[str],
) -> set[str]:
    """Find which candidate tokens appear in at least one tracked non-test file other than themselves."""
    if not token_to_sources or not scan_files:
        return set()

    tokens = sorted(token_to_sources.keys())
    referenced: set[str] = set()
    rg_bin = shutil.which("rg")

    # Small repos (including unit-test tmp repos) are instant in pure Python with zero ignore pitfalls.
    if rg_bin and len(scan_files) > 200:
        pattern = "|".join(re.escape(t) for t in tokens)
        cmd = [
            rg_bin,
            "--no-config",
            "--no-ignore-parent",
            "--hidden",
            "--no-heading",
            "--with-filename",
            "--only-matching",
            "--word-regexp",
            "--glob", "!.git/**",
            "--glob", "!.claude/worktrees/**",
            "--glob", "!**/tests/**",
            "--glob", "!**/test/**",
            "--glob", "!**/__tests__/**",
            "--glob", "!**/docs/**",
            "--glob", "!**/scratch/**",
            "--glob", "!**/.scratch/**",
            "--glob", "!**/test_*.py",
            "--glob", "!**/*_test.py",
            "--glob", "!**/*_test.rs",
            "--glob", "!**/*.test.ts",
            "--glob", "!**/*.test.tsx",
            "--glob", "!**/*.spec.ts",
            "--glob", "!**/*.spec.tsx",
            "-e", f"(?:{pattern})",
            ".",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            if proc.returncode in (0, 1):
                for line in proc.stdout.splitlines():
                    if ":" not in line:
                        continue
                    rel, tok = line.rsplit(":", 1)
                    rel = rel.removeprefix("./")
                    if rel not in scan_files:
                        continue
                    owners = token_to_sources.get(tok)
                    if owners and rel not in owners:
                        referenced.add(tok)
                return referenced
        except (OSError, subprocess.TimeoutExpired):
            pass

    regex = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(t) for t in tokens) + r")(?![A-Za-z0-9_])")
    remaining = set(tokens)
    for rel in sorted(scan_files):
        if not remaining:
            break
        full = repo / rel
        try:
            if full.stat().st_size > 2_000_000:
                continue
            text = full.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in regex.finditer(text):
            tok = match.group(0)
            if tok not in remaining:
                continue
            owners = token_to_sources.get(tok)
            if owners and rel not in owners:
                referenced.add(tok)
                remaining.discard(tok)
    return referenced


def collect_shadow_modules(repo: Path, since_args: list[str]) -> dict[str, Any]:
    """Detect newly added non-test source modules with zero non-test references in the repo."""
    added_proc = _run_git(
        repo,
        ["log", *since_args, "--diff-filter=A", "--no-merges", "--name-only", "--format="],
        timeout=10.0,
    )
    tracked_proc = _run_git(repo, ["ls-files"], timeout=5.0)
    if added_proc.returncode != 0 or tracked_proc.returncode != 0:
        return {
            "count": 0,
            "total_loc": 0,
            "new_source_files_scanned": 0,
            "top_files": [],
            "files": [],
        }

    tracked = {line.strip() for line in tracked_proc.stdout.splitlines() if line.strip()}
    candidates: list[str] = []
    seen: set[str] = set()
    for raw in added_proc.stdout.splitlines():
        rel = raw.strip()
        if not rel or rel in seen:
            continue
        seen.add(rel)
        if rel not in tracked:
            continue
        if Path(rel).suffix.lower() not in SOURCE_EXTS:
            continue
        if _is_excluded_path(rel):
            continue
        if not (repo / rel).is_file():
            continue
        candidates.append(rel)

    if not candidates:
        return {
            "count": 0,
            "total_loc": 0,
            "new_source_files_scanned": 0,
            "top_files": [],
            "files": [],
        }

    token_to_sources: dict[str, set[str]] = {}
    cand_tokens: dict[str, list[str]] = {}
    for rel in candidates:
        toks = _reference_tokens(rel)
        cand_tokens[rel] = toks
        for tok in toks:
            token_to_sources.setdefault(tok, set()).add(rel)

    scan_files = {rel for rel in tracked if _is_scan_code_file(rel)}
    referenced_tokens = _find_referenced_tokens(repo, token_to_sources, scan_files)

    unwired: list[dict[str, Any]] = []
    for rel in candidates:
        toks = cand_tokens.get(rel, [])
        if any(t in referenced_tokens for t in toks):
            continue
        loc = _count_loc(repo / rel)
        unwired.append({"path": rel, "loc": loc})

    unwired.sort(key=lambda item: (-item["loc"], item["path"]))
    total_loc = sum(item["loc"] for item in unwired)
    return {
        "count": len(unwired),
        "total_loc": total_loc,
        "new_source_files_scanned": len(candidates),
        "top_files": unwired[:5],
        "files": unwired,
    }


def _parse_iso_dt(ts: str | None) -> datetime | None:
    if not ts:
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_green_entry(entry: dict[str, Any]) -> bool:
    outcome = str(entry.get("outcome") or "").lower()
    if outcome == "passed":
        return True
    if outcome in ("failed", "error", "no_repo", "timeout", "interrupted"):
        return False
    return entry.get("exit_code") == 0 and entry.get("completed", True) is not False


def _commits_after_ts(repo: Path, ts: str) -> int | None:
    cutoff = _parse_iso_dt(ts)
    if cutoff is None:
        return None
    # Query git with a 1-second safety buffer, then compare exact parsed timestamps.
    query_since = (cutoff - timedelta(seconds=2)).isoformat().replace("+00:00", "Z")
    proc = _run_git(repo, ["log", f"--since={query_since}", "--format=%cI", "HEAD"], timeout=5.0)
    if proc.returncode != 0:
        return None
    count = 0
    for line in proc.stdout.splitlines():
        cdt = _parse_iso_dt(line)
        if cdt is not None and cdt > cutoff:
            count += 1
    return count


def collect_suite_lag(
    repo: Path,
    *,
    test_health_path: Path | None = None,
) -> dict[str, Any]:
    """Commits on HEAD since the latest green run in test-health.jsonl."""
    path = test_health_path if test_health_path is not None else DEFAULT_TEST_HEALTH
    if not path.is_file():
        return {
            "status": "untracked",
            "commits_since_green": None,
            "last_green_ts": None,
            "latest_ts": None,
            "latest_outcome": None,
            "latest_failed_count": None,
        }

    repo_name = repo.name
    exact: list[dict[str, Any]] = []
    ci_matches: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rname = str(obj.get("repo") or "")
                if rname == repo_name:
                    exact.append(obj)
                elif rname.lower() == repo_name.lower():
                    ci_matches.append(obj)
    except OSError:
        return {
            "status": "untracked",
            "commits_since_green": None,
            "last_green_ts": None,
            "latest_ts": None,
            "latest_outcome": None,
            "latest_failed_count": None,
        }

    entries = exact or ci_matches
    if not entries:
        return {
            "status": "untracked",
            "commits_since_green": None,
            "last_green_ts": None,
            "latest_ts": None,
            "latest_outcome": None,
            "latest_failed_count": None,
        }

    entries.sort(key=lambda e: str(e.get("ts") or ""))
    latest = entries[-1]
    counts = latest.get("counts") if isinstance(latest.get("counts"), dict) else {}
    failed_nodeids = latest.get("failed_nodeids") if isinstance(latest.get("failed_nodeids"), list) else []
    failed_count = int(counts.get("failed", len(failed_nodeids)) or 0)
    latest_outcome = str(latest.get("outcome") or ("passed" if latest.get("exit_code") == 0 else "unknown"))

    greens = [e for e in entries if _is_green_entry(e)]
    if not greens:
        return {
            "status": "never_green",
            "commits_since_green": None,
            "last_green_ts": None,
            "latest_ts": latest.get("ts"),
            "latest_outcome": latest_outcome,
            "latest_failed_count": failed_count,
        }

    last_green = greens[-1]
    last_green_ts = str(last_green.get("ts") or "")
    commits_since = _commits_after_ts(repo, last_green_ts)
    return {
        "status": "tracked",
        "commits_since_green": commits_since,
        "last_green_ts": last_green_ts,
        "latest_ts": latest.get("ts"),
        "latest_outcome": latest_outcome,
        "latest_failed_count": failed_count,
    }


def _gitdir_matches_repo(wt_dir: Path, repo_resolved: Path, repo_name: str) -> bool:
    git_marker = wt_dir / ".git"
    if git_marker.is_file():
        try:
            text = git_marker.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return False
        if text.startswith("gitdir:"):
            raw = text.split(":", 1)[1].strip()
            gd = Path(raw)
            if not gd.is_absolute():
                gd = (wt_dir / gd).resolve()
            else:
                try:
                    gd = gd.resolve()
                except OSError:
                    pass
            expected_prefix = str(repo_resolved / ".git" / "worktrees")
            if str(gd).startswith(expected_prefix + os.sep) or str(gd) == expected_prefix:
                return True
            return f"/{repo_name}/.git/worktrees/" in str(gd)
    # Fallback for non-git / orphaned directories whose name explicitly matches the repo.
    name = wt_dir.name
    return name == repo_name or name.startswith((f"{repo_name}-", f"{repo_name}_"))


def _discover_worktree_dirs(
    repo: Path,
    *,
    agy_worktrees_dir: Path | None = None,
) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    seen: set[str] = set()
    repo_resolved = repo.resolve()
    repo_name = repo_resolved.name

    def _add(p: Path, source: str) -> None:
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key not in seen:
            seen.add(key)
            found.append((p, source))

    claude_wt = repo_resolved / ".claude" / "worktrees"
    if claude_wt.is_dir():
        try:
            for child in sorted(claude_wt.iterdir()):
                if child.is_dir():
                    _add(child, "claude")
        except OSError:
            pass

    agy_root = agy_worktrees_dir if agy_worktrees_dir is not None else DEFAULT_AGY_WORKTREES
    if agy_root.is_dir():
        try:
            for child in sorted(agy_root.iterdir()):
                if not child.is_dir():
                    continue
                # Layout is either <agy_root>/<session-uuid>/<wt-dir> or <agy_root>/<wt-dir>.
                if (child / ".git").exists():
                    if _gitdir_matches_repo(child, repo_resolved, repo_name):
                        _add(child, "agy")
                    continue
                try:
                    sub_dirs = [sub for sub in sorted(child.iterdir()) if sub.is_dir()]
                except OSError:
                    sub_dirs = []
                matched_sub = False
                for sub in sub_dirs:
                    if _gitdir_matches_repo(sub, repo_resolved, repo_name):
                        _add(sub, "agy")
                        matched_sub = True
                if not matched_sub and not sub_dirs and _gitdir_matches_repo(child, repo_resolved, repo_name):
                    _add(child, "agy")
        except OSError:
            pass

    return found


def _du_kb(path: Path, *, timeout: float = 4.0) -> int | None:
    try:
        proc = subprocess.run(
            ["du", "-sk", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            first = proc.stdout.strip().splitlines()[0].split("\t", 1)[0].strip()
            return int(first)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def collect_worktree_footprint(
    repo: Path,
    *,
    agy_worktrees_dir: Path | None = None,
    executor: ThreadPoolExecutor | None = None,
) -> dict[str, Any]:
    """Count and total disk footprint of .claude/worktrees/* and matching agy worktrees."""
    targets = _discover_worktree_dirs(repo, agy_worktrees_dir=agy_worktrees_dir)
    if not targets:
        return {
            "count": 0,
            "claude_count": 0,
            "agy_count": 0,
            "total_kb": 0,
            "total_mb": 0.0,
            "unsized_count": 0,
            "entries": [],
        }

    entries: list[dict[str, Any]] = []
    if executor is not None:
        futs = [(p, src, executor.submit(_du_kb, p)) for p, src in targets]
        for p, src, fut in futs:
            kb = fut.result()
            entries.append({"path": str(p), "name": p.name, "source": src, "size_kb": kb})
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            futs = [(p, src, pool.submit(_du_kb, p)) for p, src in targets]
            for p, src, fut in futs:
                kb = fut.result()
                entries.append({"path": str(p), "name": p.name, "source": src, "size_kb": kb})

    entries.sort(key=lambda e: (-(e["size_kb"] if e["size_kb"] is not None else -1), e["path"]))
    total_kb = sum(e["size_kb"] for e in entries if isinstance(e["size_kb"], int))
    unsized_count = sum(1 for e in entries if e["size_kb"] is None)
    return {
        "count": len(entries),
        "claude_count": sum(1 for e in entries if e["source"] == "claude"),
        "agy_count": sum(1 for e in entries if e["source"] == "agy"),
        "total_kb": total_kb,
        "total_mb": round(total_kb / 1024.0, 1),
        "unsized_count": unsized_count,
        "entries": entries,
    }


def collect_repo_truth(
    repo: str | Path = ".",
    since: str = "48h",
    *,
    test_health_path: Path | None = None,
    agy_worktrees_dir: Path | None = None,
) -> dict[str, Any]:
    """Collect all four deterministic truth metrics for a git repository."""
    root = _resolve_repo_root(repo)
    if root is None:
        raise ValueError(f"Not a git repository: {repo}")

    since_args, since_label = _build_since_args(root, since)
    wt_targets = _discover_worktree_dirs(root, agy_worktrees_dir=agy_worktrees_dir)

    with ThreadPoolExecutor(max_workers=max(4, min(10, 3 + len(wt_targets)))) as pool:
        f_loc = pool.submit(collect_net_loc, root, since_args)
        f_shadow = pool.submit(collect_shadow_modules, root, since_args)
        f_suite = pool.submit(collect_suite_lag, root, test_health_path=test_health_path)
        f_wt_sizes = [(p, src, pool.submit(_du_kb, p)) for p, src in wt_targets]

        net_loc = f_loc.result()
        shadow = f_shadow.result()
        suite = f_suite.result()
        wt_entries = [
            {"path": str(p), "name": p.name, "source": src, "size_kb": fut.result()}
            for p, src, fut in f_wt_sizes
        ]

    wt_entries.sort(key=lambda e: (-(e["size_kb"] if e["size_kb"] is not None else -1), e["path"]))
    total_kb = sum(e["size_kb"] for e in wt_entries if isinstance(e["size_kb"], int))
    unsized_count = sum(1 for e in wt_entries if e["size_kb"] is None)
    worktrees = {
        "count": len(wt_entries),
        "claude_count": sum(1 for e in wt_entries if e["source"] == "claude"),
        "agy_count": sum(1 for e in wt_entries if e["source"] == "agy"),
        "total_kb": total_kb,
        "total_mb": round(total_kb / 1024.0, 1),
        "unsized_count": unsized_count,
        "entries": wt_entries,
    }

    return {
        "schema": "repo.truth.v1",
        "repo": root.name,
        "repo_path": str(root),
        "since": since_label,
        "net_loc": net_loc,
        "shadow_modules": shadow,
        "suite_lag": suite,
        "worktrees": worktrees,
    }


def _fmt_size(kb: int) -> str:
    if kb >= 1024 * 1024:
        return f"{kb / (1024 * 1024):.1f}GB"
    if kb >= 1024:
        return f"{kb / 1024:.1f}MB"
    return f"{kb}KB"


def _fmt_wt_total(wt: dict[str, Any]) -> str:
    base = _fmt_size(int(wt.get("total_kb") or 0))
    unsized = int(wt.get("unsized_count") or 0)
    if unsized > 0:
        return f"≥{base} ({unsized} unsized)"
    return base


def format_short_digest(data: dict[str, Any]) -> str:
    """Render a compact <=6-line summary suitable for side-watch / CLI --short."""
    loc = data["net_loc"]
    shadow = data["shadow_modules"]
    suite = data["suite_lag"]
    wt = data["worktrees"]

    top_dirs = ", ".join(
        f"{d['dir']}({d['net']:+d}: +{d['ins']}/-{d['del']})"
        for d in loc.get("by_dir", [])[:4]
    ) or "none"

    if shadow["count"]:
        top_sh = ", ".join(f"{f['path']}({f['loc']}L)" for f in shadow["top_files"][:5])
        shadow_line = f"unwired: {shadow['count']} files ({shadow['total_loc']} LOC) — {top_sh}"
    else:
        shadow_line = f"unwired: 0/{shadow['new_source_files_scanned']} new source files"

    if suite["status"] == "untracked":
        suite_line = "suite: untracked (no test-health.jsonl entries)"
    elif suite["status"] == "never_green":
        suite_line = (
            f"suite: never_green · latest={suite['latest_outcome']} "
            f"(failed={suite['latest_failed_count']})"
        )
    else:
        dt = _parse_iso_dt(suite["last_green_ts"])
        lg = dt.strftime("%Y-%m-%d %H:%MZ") if dt else (suite["last_green_ts"] or "")[:16]
        suite_line = (
            f"suite: {suite['commits_since_green']} commits since green ({lg}) · "
            f"latest={suite['latest_outcome']} (failed={suite['latest_failed_count']})"
        )

    wt_line = (
        f"worktrees: {wt['count']} ({_fmt_wt_total(wt)}; "
        f"claude={wt['claude_count']}, agy={wt['agy_count']})"
    )

    lines = [
        f"repo-truth [{data['repo']} | since={data['since']} | {loc['commits']} commits | net {loc['total_net']:+d} (+{loc['total_ins']}/-{loc['total_del']})]",
        f"dirs: {top_dirs}",
        shadow_line,
        suite_line,
        wt_line,
    ]
    return "\n".join(lines)


def format_report(data: dict[str, Any]) -> str:
    """Render a readable deterministic receipt."""
    loc = data["net_loc"]
    shadow = data["shadow_modules"]
    suite = data["suite_lag"]
    wt = data["worktrees"]

    lines = [
        f"REPO TRUTH: {data['repo']} ({data['repo_path']}) [since={data['since']}]",
        f"Net LOC ({loc['commits']} commits, no merges): net {loc['total_net']:+d} (+{loc['total_ins']} / -{loc['total_del']})",
    ]
    if loc["by_dir"]:
        for row in loc["by_dir"][:8]:
            lines.append(f"  {row['dir']:<24s} {row['net']:+7d}  (+{row['ins']}/-{row['del']}, {row['files']} touches)")
    else:
        lines.append("  (no non-merge changes in window)")

    lines.append(
        f"Shadow / unwired new modules: {shadow['count']} of {shadow['new_source_files_scanned']} new source files "
        f"({shadow['total_loc']} LOC)"
    )
    for item in shadow["top_files"]:
        lines.append(f"  - {item['path']} ({item['loc']} LOC)")

    if suite["status"] == "untracked":
        lines.append("Suite lag: untracked (no matching entries in test-health.jsonl)")
    elif suite["status"] == "never_green":
        lines.append(
            f"Suite lag: never_green · latest={suite['latest_outcome']} "
            f"(failed={suite['latest_failed_count']}, ts={suite['latest_ts']})"
        )
    else:
        lines.append(
            f"Suite lag: {suite['commits_since_green']} commits since green "
            f"(last_green={suite['last_green_ts']}, latest={suite['latest_outcome']}, "
            f"failed={suite['latest_failed_count']})"
        )

    lines.append(
        f"Worktrees: {wt['count']} total ({_fmt_wt_total(wt)}; "
        f"claude={wt['claude_count']}, agy={wt['agy_count']})"
    )
    for entry in wt["entries"][:8]:
        sz = _fmt_size(entry["size_kb"]) if isinstance(entry["size_kb"], int) else "?"
        lines.append(f"  - [{entry['source']}] {entry['name']} ({sz})")

    return "\n".join(lines)


def short_digest(
    repo: str | Path,
    since: str = "48h",
    *,
    test_health_path: Path | None = None,
    agy_worktrees_dir: Path | None = None,
) -> str:
    """Fail-open <=6-line summary string for side-watch / hooks; returns '' on error."""
    try:
        data = collect_repo_truth(
            repo,
            since,
            test_health_path=test_health_path,
            agy_worktrees_dir=agy_worktrees_dir,
        )
        return format_short_digest(data)
    except Exception:  # noqa: BLE001 - intentional fail-open for hook callers
        return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic $0 repository truth receipt")
    ap.add_argument("--repo", default=".", help="Path to git repository (default: .)")
    ap.add_argument("--since", default="48h", help="Window: 48h, 7d, ISO date, or commit ref")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON")
    ap.add_argument("--short", action="store_true", help="Emit compact <=6-line digest")
    args = ap.parse_args(argv)

    try:
        data = collect_repo_truth(args.repo, args.since)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(data, indent=2))
    elif args.short:
        print(format_short_digest(data))
    else:
        print(format_report(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
