#!/usr/bin/env python3
"""Autoresearch — evolutionary code search with LLM-as-mutator.

Adapted from karpathy/autoresearch. Runs an autonomous loop:
  1. LLM edits code in a sandboxed worktree
  2. Deterministic eval runs
  3. Keep (metric improved) or discard (git reset)
  4. Repeat

Usage:
    autoresearch.py run --config experiments/foo/config.json [--tag mar8] [--max-experiments 50]
    autoresearch.py results --config experiments/foo/config.json [--last 20] [--status keep]
    autoresearch.py progress --config experiments/foo/config.json  # ASCII progress chart
"""

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DEFAULT_MAX_EXPERIMENTS = 200
DEFAULT_STALL_THRESHOLD = 3  # consecutive discards with similar diffs
LEARNINGS_UPDATE_INTERVAL = 10  # summarize every N experiments
MAX_RESULTS_IN_PROMPT = 30  # last N results shown to agent
MAX_KEPT_DIFFS_IN_PROMPT = 3  # last N kept diffs shown to agent
DEFAULT_NODE_TYPES = ["mutation", "debug", "ablation", "replication", "red_team"]
NODE_TYPE_GUIDANCE = {
    "mutation": "Try one new mechanism that could improve the primary metric.",
    "debug": "Fix a concrete failure mode visible in recent crashes or discards.",
    "ablation": "Remove or simplify one piece of complexity and keep it only if eval agrees.",
    "replication": "Strengthen reproducibility, seeds, fixtures, or evaluation stability.",
    "red_team": "Add or improve adversarial checks that expose reward hacking or overfit.",
}
MAX_ARCHIVE_DIFF_CHARS = 4000


def load_config(path: str) -> dict:
    """Load and validate experiment config."""
    with open(path) as f:
        cfg = json.load(f)

    required = ["eval_command", "metric_name", "metric_direction", "editable_files"]
    for key in required:
        if key not in cfg:
            print(f"ERROR: config missing required key: {key}", file=sys.stderr)
            sys.exit(1)

    cfg.setdefault("type", "autoresearch")
    cfg.setdefault("time_budget_seconds", 300)
    cfg.setdefault("readonly_context", [])
    cfg.setdefault("program_md", None)
    if "holdout_every_k_keeps" in cfg:
        raise ValueError("replace scheduled holdouts with a private holdout_path")
    cfg.setdefault("holdout_tolerance_ratio", 1.0)
    if not math.isfinite(cfg["holdout_tolerance_ratio"]) or cfg["holdout_tolerance_ratio"] < 1:
        raise ValueError("holdout_tolerance_ratio must be finite and >= 1")
    cfg.setdefault("stress_eval_command", None)
    cfg.setdefault("stress_every_k_keeps", 5)
    cfg.setdefault("model", "sonnet")
    # The mutator's effort is the experiment's, never the one an interactive session saved.
    cfg.setdefault("effort", "medium")
    cfg.setdefault("max_budget_usd", 2.0)
    cfg.setdefault("max_turns", 10)
    cfg.setdefault("seed_implementations", [])
    cfg.setdefault("node_types", list(DEFAULT_NODE_TYPES))
    cfg.setdefault("parent_sample_size", 5)
    cfg.setdefault("archive_patch_chars", MAX_ARCHIVE_DIFF_CHARS)
    return cfg


# ---------------------------------------------------------------------------
# Worktree management
# ---------------------------------------------------------------------------

def setup_worktree(repo_root: Path, tag: str) -> Path:
    """Create a disposable git worktree for the experiment run."""
    branch = f"autoresearch/{tag}"
    worktree_path = repo_root / ".autoresearch-worktrees" / tag

    # Clean up stale worktree if it exists
    if worktree_path.exists():
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree_path)],
            cwd=repo_root, capture_output=True,
        )

    # Create branch if it doesn't exist
    result = subprocess.run(
        ["git", "branch", "--list", branch],
        cwd=repo_root, capture_output=True, text=True,
    )
    if not result.stdout.strip():
        subprocess.run(
            ["git", "branch", branch],
            cwd=repo_root, capture_output=True, check=True,
        )

    # Create worktree
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), branch],
        cwd=repo_root, capture_output=True, check=True,
    )

    return worktree_path


def cleanup_worktree(repo_root: Path, worktree_path: Path):
    """Remove the worktree."""
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(worktree_path)],
        cwd=repo_root, capture_output=True,
    )


def resolve_experiment_cwd(config_path: Path, repo_root: Path, worktree: Path) -> Path:
    """Map a config file's directory in the source checkout to the worktree."""
    config_dir = config_path.parent.resolve()
    repo_root = repo_root.resolve()
    try:
        rel_config_dir = config_dir.relative_to(repo_root)
    except ValueError:
        return worktree
    return worktree / rel_config_dir


# ---------------------------------------------------------------------------
# Git operations
# ---------------------------------------------------------------------------

def git_diff(worktree: Path) -> str:
    """Get the current uncommitted diff."""
    result = subprocess.run(
        ["git", "diff", "HEAD"],
        cwd=worktree, capture_output=True, text=True,
    )
    return result.stdout


def git_commit(worktree: Path, message: str, files: list[str] | None = None) -> str:
    """Commit changes, return short hash. Stages specific files or all tracked."""
    if files:
        subprocess.run(["git", "add", "--"] + files, cwd=worktree, capture_output=True, check=True)
    else:
        # Stage tracked changes only (not untracked files)
        subprocess.run(["git", "add", "-u"], cwd=worktree, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", message, "--allow-empty"],
        cwd=worktree, capture_output=True, check=True,
    )
    result = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=worktree, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def git_amend_message(worktree: Path, message: str):
    """Amend the last commit's message (for adding eval results post-hoc)."""
    subprocess.run(
        ["git", "commit", "--amend", "-m", message],
        cwd=worktree, capture_output=True, check=True,
    )


def git_reset_hard(worktree: Path):
    """Reset to previous commit (discard last experiment)."""
    subprocess.run(
        ["git", "reset", "--hard", "HEAD~1"],
        cwd=worktree, capture_output=True, check=True,
    )


def git_has_changes(worktree: Path) -> bool:
    """Check if there are uncommitted changes."""
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=worktree, capture_output=True, text=True,
    )
    return bool(result.stdout.strip())


def git_discard_uncommitted(worktree: Path):
    """Discard uncommitted changes without moving HEAD."""
    subprocess.run(["git", "checkout", "."], cwd=worktree, capture_output=True, check=True)
    subprocess.run(["git", "clean", "-fd"], cwd=worktree, capture_output=True, check=True)


def patch_signature(diff_text: str) -> str:
    """Hash a normalized diff to catch repeated whitespace-only patch variants."""
    normalized = []
    for line in diff_text.splitlines():
        if line.startswith(("diff --git ", "index ", "--- ", "+++ ", "@@")):
            continue
        if not line or line[0] not in "+-":
            continue
        body = re.sub(r"\s+", " ", line[1:].strip())
        if body:
            normalized.append(f"{line[0]} {body}")
    payload = "\n".join(normalized)
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


def select_node_type(config: dict, experiment_id: int, consecutive_discards: int = 0) -> str:
    """Choose the next experiment node type using a deterministic cycle."""
    node_types = config.get("node_types") or DEFAULT_NODE_TYPES
    if consecutive_discards >= DEFAULT_STALL_THRESHOLD and "red_team" in node_types:
        return "red_team"
    return node_types[(experiment_id - 1) % len(node_types)]


# ---------------------------------------------------------------------------
# Experiment log (Phase 0: Telemetry)
# ---------------------------------------------------------------------------

class ExperimentLog:
    """Append-only experiment ledger. JSONL + TSV views."""

    def __init__(self, log_dir: Path):
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = log_dir / "experiments.jsonl"
        self.tsv_path = log_dir / "results.tsv"
        self.patches_dir = log_dir / "patches"
        self.patches_dir.mkdir(exist_ok=True)

        # Initialize TSV with header if new
        if not self.tsv_path.exists():
            self.tsv_path.write_text(
                "experiment\tcommit\tmetric\tmemory\tstatus\tdescription\n"
            )

    def log_experiment(self, entry: dict):
        """Log a single experiment result."""
        # JSONL (full detail)
        with open(self.jsonl_path, "a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

        # TSV (human-readable summary)
        with open(self.tsv_path, "a") as f:
            f.write(
                f"{entry['experiment_id']}\t"
                f"{entry.get('commit', 'n/a')}\t"
                f"{(entry.get('metric_value') or 0.0):.6f}\t"
                f"{entry.get('cost_usd', 0.0):.4f}\t"
                f"{entry['status']}\t"
                f"{entry.get('description', '')}\n"
            )

    def save_patch(self, experiment_id: int, diff_text: str, rationale: str = ""):
        """Archive a patch before potential git reset."""
        patch_path = self.patches_dir / f"{experiment_id:04d}.patch"
        with open(patch_path, "w") as f:
            if rationale:
                f.write(f"# Rationale: {rationale}\n")
            f.write(diff_text)

    def load_recent(self, n: int = 30) -> list[dict]:
        """Load last N experiment entries."""
        return self.load_all()[-n:]

    def load_all(self) -> list[dict]:
        """Load all experiment entries."""
        if not self.jsonl_path.exists():
            return []
        entries = []
        with open(self.jsonl_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    entries.append(json.loads(line))
        return entries

    def load_kept_diffs(self, n: int = 3) -> list[str]:
        """Load the last N patches from kept experiments."""
        entries = self.load_recent(100)
        kept = [e for e in entries if e["status"] == "keep"][-n:]
        diffs = []
        for e in kept:
            patch_path = self.patches_dir / f"{e['experiment_id']:04d}.patch"
            if patch_path.exists():
                diffs.append(patch_path.read_text())
        return diffs

    def load_patch(self, experiment_id: int) -> str | None:
        """Load an archived patch by experiment id."""
        patch_path = self.patches_dir / f"{experiment_id:04d}.patch"
        if not patch_path.exists():
            return None
        return patch_path.read_text()

    def select_archive_parents(self, direction: str, k: int = 5) -> list[dict]:
        """Pick diverse parent experiments for the next prompt."""
        if k <= 0:
            return []

        entries = self.load_all()
        selected: list[dict] = []
        seen: set[int] = set()

        def add(entry: dict | None):
            if not entry:
                return
            experiment_id = entry.get("experiment_id")
            if experiment_id is None or experiment_id in seen:
                return
            selected.append(entry)
            seen.add(experiment_id)

        scored = [
            e for e in entries
            if e.get("status") in {"keep", "seed"} and e.get("metric_value") is not None
        ]
        scored.sort(
            key=lambda e: e["metric_value"],
            reverse=(direction != "lower"),
        )
        for entry in scored[:2]:
            add(entry)

        for status in ("holdout_discard", "stress_discard", "crash", "skipped_duplicate", "discard"):
            for entry in reversed(entries):
                if entry.get("status") == status:
                    add(entry)
                    break

        for entry in reversed(entries):
            add(entry)
            if len(selected) >= k:
                break

        return selected[:k]

    def count(self) -> int:
        if not self.jsonl_path.exists():
            return 0
        with open(self.jsonl_path) as f:
            return sum(1 for line in f if line.strip())

    def best_metric(self, direction: str) -> float | None:
        entries = self.load_recent(9999)
        kept = [e for e in entries if e["status"] == "keep" and e.get("metric_value") is not None]
        if not kept:
            return None
        values = [e["metric_value"] for e in kept]
        return min(values) if direction == "lower" else max(values)

    def has_patch_hash(self, patch_hash: str) -> bool:
        """Check if a patch hash already exists in the log (duplicate detection)."""
        entries = self.load_recent(9999)
        return any(e.get("status") != "pending" and e.get("patch_hash") == patch_hash for e in entries)

    def has_patch_signature(self, signature: str) -> bool:
        """Check if a normalized patch signature already exists in the log."""
        entries = self.load_recent(9999)
        return any(e.get("status") != "pending" and e.get("patch_signature") == signature for e in entries)

    def total_cost(self) -> float:
        entries = self.load_recent(9999)
        return sum(e.get("cost_usd", 0.0) for e in entries)


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def isolated_command(command: list[str], config: dict, *, grading: bool = False) -> list[str]:
    """Conceal the private fixture directory from the mutator and its children."""
    if not config.get("holdout_path"):
        return command
    directory = Path(config["holdout_path"]).expanduser().resolve().parent
    if sys.platform == "darwin":
        profile = '(version 1)(allow default)(deny file-read* file-write* (subpath (param "PRIVATE")))'
        if grading:
            # Candidate code runs during scoring. Only the pipes back to the
            # parent may carry private case data out of the grader.
            profile += '(deny network*)(deny file-write*)(allow file-write* (literal "/dev/null"))'
        return ["/usr/bin/sandbox-exec", "-D", f"PRIVATE={directory}", "-p", profile, *command]
    if sys.platform.startswith("linux"):
        mount = "--ro-bind" if grading else "--bind"
        args = ["bwrap", mount, "/", "/", "--unshare-pid", "--proc", "/proc"]
        if grading:
            args += ["--unshare-net", "--dev", "/dev"]
        if directory.is_dir():
            args += ["--tmpfs", str(directory)]
        return [*args, "--", *command]
    raise RuntimeError("private holdouts require macOS sandbox-exec or Linux bubblewrap")


def read_private_cases(config: dict, repo_root: Path) -> str | None:
    configured = config.get("holdout_path")
    if not configured:
        return None
    path = Path(configured).expanduser()
    if not path.is_absolute() or path.resolve().is_relative_to(repo_root.resolve()):
        raise ValueError("holdout_path must be absolute and outside the checkout")
    try:
        return path.read_text()
    except (OSError, UnicodeError):
        return None


def private_score(config: dict, cwd: Path, cases: str | None) -> float | None:
    if not cases or not config.get("holdout_eval_command"):
        return None
    score, _ = run_eval(cwd, config["holdout_eval_command"], config["metric_name"],
                        timeout=config["time_budget_seconds"] * 2, stdin=cases, config=config)
    return score


def holdout_decision(config: dict, incumbent: float | None, candidate: float | None) -> str:
    if incumbent is None or candidate is None:
        return "pending"
    ratio = config.get("holdout_tolerance_ratio", 1.0)
    # Relative degradation allowance also works for zero and negative scores.
    if config["metric_direction"] == "higher":
        worse = candidate < incumbent - abs(incumbent) * (1 - 1 / ratio)
    else:
        worse = candidate > incumbent + abs(incumbent) * (ratio - 1)
    return "holdout_discard" if worse else "keep"


def run_eval(worktree: Path, eval_command: str, metric_name: str,
             timeout: int = 600, *, stdin: str | None = None,
             config: dict | None = None) -> tuple[float | None, str]:
    """Run eval command, extract metric. Returns (metric_value, raw_output)."""
    try:
        result = subprocess.run(
            isolated_command(["/bin/sh", "-c", eval_command], config or {}, grading=stdin is not None),
            input=stdin,
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = result.stdout + result.stderr

        if result.returncode != 0:
            return None, f"CRASH (exit {result.returncode}):\n{output[-2000:]}"

        # Parse metric: look for "metric_name: value" or "metric_name=value"
        pattern = rf"^{re.escape(metric_name)}[:\s=]+([0-9.eE+-]+)"
        for line in output.split("\n"):
            m = re.fullmatch(pattern, line.strip())
            if m:
                value = float(m.group(1))
                return (value if math.isfinite(value) else None), output

        return None, f"METRIC NOT FOUND in output:\n{output[-2000:]}"

    except (ValueError, OSError):
        return None, "invalid metric or evaluator unavailable"
    except subprocess.TimeoutExpired:
        return None, f"TIMEOUT after {timeout}s"


def generalization_worse(
    main_value: float | None,
    check_value: float | None,
    direction: str,
    tolerance_ratio: float = 1.5,
) -> bool:
    """Return True when a holdout/stress metric diverges enough to reject."""
    if main_value is None or check_value is None:
        return False
    if main_value == 0:
        return check_value != 0
    if direction == "lower":
        return check_value > main_value * tolerance_ratio
    return check_value < main_value / tolerance_ratio


def write_generalization_discard(
    log: ExperimentLog,
    experiment_id: int,
    check_name: str,
    main_value: float | None,
    check_value: float | None,
    direction: str,
    description: str,
):
    """Write an explanatory artifact for a retroactive generalization discard.

    In practice both metrics are float here — the only caller reaches this via
    generalization_worse(), which short-circuits to False when either is None.
    The signature accepts None (matching generalization_worse) so a future caller
    can't crash on the format; None renders as "n/a".
    """
    def _fmt(v: float | None) -> str:
        return f"{v:.6f}" if v is not None else "n/a"
    reason_path = log.log_dir / f"{experiment_id:04d}_{check_name}_discard.md"
    reason_path.write_text(
        f"# {check_name.title()} Discard — Experiment #{experiment_id}\n\n"
        f"**Date:** {datetime.now(timezone.utc).isoformat()}\n"
        f"**Main metric:** {_fmt(main_value)}\n"
        f"**{check_name.title()} metric:** {_fmt(check_value)}\n"
        f"**Direction:** {direction}\n"
        f"**Description:** {description}\n\n"
        f"Retroactively discarded because {check_name} performance diverged "
        f"significantly from main eval, indicating possible overfitting.\n"
    )


# ---------------------------------------------------------------------------
# Mutator (LLM agent)
# ---------------------------------------------------------------------------

def _table_cell(value: object, limit: int = 80) -> str:
    text = str(value or "").replace("|", "/").replace("\n", " ")
    return text[:limit]


def build_prompt(
    config: dict,
    worktree: Path,
    log: ExperimentLog,
    node_type: str = "mutation",
    parent_entries: list[dict] | None = None,
) -> str:
    """Construct the prompt for the LLM mutator."""
    parts = []

    private = config.get("holdout_path")
    private_dir = Path(private).expanduser().resolve().parent if private else None

    def prompt_file(path: Path) -> bool:
        return path.is_file() and not (private_dir and path.resolve().is_relative_to(private_dir))

    # Program instructions
    program_md = config.get("program_md")
    if program_md:
        program_path = worktree / program_md
        if prompt_file(program_path):
            parts.append(f"# Instructions\n\n{program_path.read_text()}")

    # Current state
    parts.append("# Current State")
    parts.append(f"Metric: {config['metric_name']} (goal: {config['metric_direction']})")
    best = log.best_metric(config["metric_direction"])
    if best is not None:
        parts.append(f"Current best: {best:.6f}")
    parts.append(f"Experiments so far: {log.count()}")
    parts.append(f"Current node type: {node_type}")
    guidance = NODE_TYPE_GUIDANCE.get(node_type, NODE_TYPE_GUIDANCE["mutation"])
    parts.append(f"Node guidance: {guidance}")

    # Editable files — show current content
    parts.append("\n# Editable Files (you may ONLY modify these)")
    for f in config["editable_files"]:
        fpath = worktree / f
        if prompt_file(fpath):
            parts.append(f"\n## {f}\n```\n{fpath.read_text()}\n```")

    # Read-only context files
    if config["readonly_context"]:
        parts.append("\n# Read-Only Context (do NOT modify)")
        for f in config["readonly_context"]:
            fpath = worktree / f
            if prompt_file(fpath):
                content = fpath.read_text()
                if len(content) > 10000:
                    content = content[:10000] + "\n... (truncated)"
                parts.append(f"\n## {f}\n```\n{content}\n```")

    # LEARNINGS.md
    learnings_path = worktree / "LEARNINGS.md"
    if prompt_file(learnings_path):
        parts.append(f"\n# What Has Been Tried (avoid repeating)\n\n{learnings_path.read_text()}")

    # Recent results
    recent = log.load_recent(MAX_RESULTS_IN_PROMPT)
    if recent:
        parts.append("\n# Recent Experiment Results")
        parts.append("| # | node | metric | status | description |")
        parts.append("|---|------|--------|--------|-------------|")
        for e in recent:
            mv = f"{e.get('metric_value', 0):.6f}" if e.get("metric_value") is not None else "crash"
            parts.append(
                f"| {e['experiment_id']} | {_table_cell(e.get('node_type'), 16)} | "
                f"{mv} | {e['status']} | {_table_cell(e.get('description'))} |"
            )

    # Archive parents selected from successful and failed lineage.
    if parent_entries:
        parts.append("\n# Archive Parents")
        parts.append("Use these as recombination material and as warnings against repeated dead ends.")
        parts.append("| # | node | metric | status | description |")
        parts.append("|---|------|--------|--------|-------------|")
        for e in parent_entries:
            mv = f"{e.get('metric_value', 0):.6f}" if e.get("metric_value") is not None else "crash"
            parts.append(
                f"| {e['experiment_id']} | {_table_cell(e.get('node_type'), 16)} | "
                f"{mv} | {e['status']} | {_table_cell(e.get('description'))} |"
            )

        patch_limit = int(config.get("archive_patch_chars", MAX_ARCHIVE_DIFF_CHARS))
        for e in parent_entries:
            patch = log.load_patch(e["experiment_id"])
            if not patch:
                continue
            if len(patch) > patch_limit:
                patch = patch[:patch_limit] + "\n... (truncated)"
            parts.append(f"\n## Parent #{e['experiment_id']} patch\n```diff\n{patch}\n```")

    # Last N kept diffs
    kept_diffs = log.load_kept_diffs(MAX_KEPT_DIFFS_IN_PROMPT)
    if kept_diffs:
        parts.append("\n# Recent Successful Changes (diffs that improved the metric)")
        for i, d in enumerate(kept_diffs, 1):
            parts.append(f"\n## Kept diff #{i}\n```diff\n{d}\n```")

    # Task — instruction varies by engine type
    engine = config.get("engine", "claude")
    if engine == "llmx":
        # Non-agentic: model must output the complete file
        edit_instruction = (
            "Output the COMPLETE new version of each editable file in a fenced code block.\n"
            "Use the format:\n"
            "```python filename.py\n"
            "... complete file content ...\n"
            "```\n"
            "Before the code block, write a ONE LINE summary of what you changed and why."
        )
    else:
        edit_instruction = "Edit the file(s) now."

    parts.append(textwrap.dedent(f"""
    # Your Task

    Propose ONE change to improve {config['metric_name']} ({config['metric_direction']} is better).
    Current node type: {node_type}

    Rules:
    - Only modify files listed under "Editable Files"
    - Make a single focused change — not multiple unrelated changes
    - Follow the current node guidance; do not optimize the wrong objective
    - Explain your reasoning briefly in a comment or commit message
    - If recent experiments show a pattern of failures, try something radically different
    - Simpler is better: removing code for equal results is a win
    - Do NOT modify any read-only files
    - You have at most {config.get('max_turns', 10)} turns and {config.get('mutator_timeout', 300)} seconds for this change
    - If the task or environment looks broken (missing file, failing command, bad credential), write one line naming what is broken to .autoresearch-problem.txt in the worktree, with no secret values or file contents, then stop

    {edit_instruction}
    """))

    return "\n".join(parts)


def _report_mutator_problem(worktree: Path) -> None:
    """Post a mutator-written .autoresearch-problem.txt to the peer inbox, then delete it (fail-open)."""
    problem = worktree / ".autoresearch-problem.txt"
    if not problem.exists():
        return
    try:
        text = problem.read_text(encoding="utf-8", errors="replace").strip()
        subprocess.run(
            ["python3", str(Path(__file__).resolve().parent / "hooks" / "session-state-refresh.py"),
             "--post", f"autoresearch problem ({worktree.name}): {text[:300]}",
             "--from", "autoresearch",
             "--cwd", str(Path(__file__).resolve().parents[1])],
            timeout=10, check=False, capture_output=True,
        )
    except Exception:
        pass
    try:
        problem.unlink()
    except OSError:
        pass


def _run_mutator_claude(config: dict, worktree: Path, prompt: str) -> tuple[str, float]:
    """Run claude to edit files. Returns (description, cost_usd)."""
    try:
        return _run_mutator_claude_once(config, worktree, prompt)
    finally:
        _report_mutator_problem(worktree)


def _run_mutator_claude_once(config: dict, worktree: Path, prompt: str) -> tuple[str, float]:
    cmd = [
        "claude", "-p", prompt,
        "--dangerously-skip-permissions",
        "--model", config.get("model", "sonnet"),
        "--effort", config.get("effort", "medium"),
        "--max-turns", str(config.get("max_turns", 10)),
        "--output-format", "json",
    ]

    # Unset CLAUDECODE to avoid nested-session detection, AND strip the Anthropic
    # API keys so the nested `claude -p` runs on the OAuth subscription, not the
    # (exhaustible) API account — mirrors reflect.py and 2026-06-15 llmx policy
    # (never route Claude through anthropic-direct / API-key billing unless asked).
    # Keys stay in the parent env for llmx API paths that explicitly need them.
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDECODE", "CLAUDE_SESSION_ID",
                        "ANTHROPIC_API_KEY", "CLAUDE_API_KEY",
                        # same tool set whatever the caller's shell exports
                        "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE")}

    try:
        result = subprocess.run(
            isolated_command(cmd, config),
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=config.get("mutator_timeout", 300),
            env=env,
        )

        # Parse JSON output — claude -p --output-format json returns an array:
        # [{type: "system", ...}, {type: "assistant", ...}, {type: "result", ...}]
        description = ""
        cost = 0.0

        if result.stdout.strip():
            try:
                output = json.loads(result.stdout)

                # Handle array format (claude CLI JSON output)
                if isinstance(output, list):
                    for entry in output:
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("type") == "result":
                            cost = entry.get("total_cost_usd", 0.0)
                            text = entry.get("result", "")
                            is_error = entry.get("is_error", False)
                            if entry.get("subtype") == "error_max_turns":
                                return f"CAPPED: hit --max-turns {config.get('max_turns', 10)}", cost
                            if is_error:
                                return f"ERROR: {text[:100]}", cost
                            if text:
                                description = text.split("\n")[0][:120]
                        elif entry.get("type") == "assistant":
                            msg = entry.get("message", {})
                            err = entry.get("error")
                            if err:
                                content = msg.get("content", [])
                                err_text = ""
                                for block in content:
                                    if isinstance(block, dict) and block.get("text"):
                                        err_text = block["text"]
                                return f"ERROR: {err}: {err_text[:80]}", 0.0

                # Handle dict format (older or different output)
                elif isinstance(output, dict):
                    cost = output.get("cost_usd", output.get("total_cost_usd", 0.0))
                    text = output.get("result", "")
                    if text:
                        description = text.split("\n")[0][:120]

            except json.JSONDecodeError:
                description = result.stdout.split("\n")[0][:120]

        if not description:
            description = "LLM edit (no description captured)"

        return description, cost

    except subprocess.TimeoutExpired:
        return f"TIMEOUT: mutator took >{config.get('mutator_timeout', 300)}s", 0.0


# The Codex mutator's model when the experiment names none. Always sent, so ~/.codex/config.toml never picks it.
CODEX_MUTATOR_MODEL = "gpt-6.2-astra"


def _run_mutator_codex(config: dict, worktree: Path, prompt: str) -> tuple[str, float]:
    """Run codex exec to edit files. Returns (description, cost_usd=0.0).

    Codex CLI uses subscription pricing (free). Output is plain text on stdout.
    Edits are applied directly to the worktree by Codex's agentic loop.
    """
    # "codex" names the engine and "sonnet" is the Claude mutator's default: neither is a Codex model.
    model = config.get("model")
    if not model or model in ("codex", "codex-cli", "sonnet"):
        model = CODEX_MUTATOR_MODEL
    cmd = [
        "codex", "exec",
        "-s", "workspace-write",
        "-m", model,
        "-c", f'model_reasoning_effort="{config.get("effort", "medium")}"',
        prompt,
    ]

    # Clean env to avoid nested session detection
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDECODE", "CLAUDE_SESSION_ID")}

    try:
        result = subprocess.run(
            isolated_command(cmd, config),
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=config.get("mutator_timeout", 300),
            env=env,
        )

        if result.returncode != 0:
            stderr = result.stderr.strip()[:200] if result.stderr else ""
            return f"ERROR: codex exit {result.returncode}: {stderr}", 0.0

        # Codex plain text output — take last line as description (agent's final summary)
        description = ""
        if result.stdout.strip():
            description = result.stdout.strip().split("\n")[-1][:120]

        return description or "Codex edit (no description)", 0.0

    except subprocess.TimeoutExpired:
        return "TIMEOUT: codex took >5min", 0.0


def _run_mutator_llmx(config: dict, worktree: Path, prompt: str) -> tuple[str, float]:
    """Run llmx to generate edited file content. Returns (description, cost_usd).

    Non-agentic: sends prompt (which includes file contents), model returns
    the complete new file in a code block, we parse and write it back.
    """
    import re

    model = config.get("model", "gemini-3.1-pro-preview")
    provider = config.get("provider", "google")
    timeout = config.get("mutator_timeout", 300)

    cmd = ["llmx", "-p", provider, "-m", model, prompt]

    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDECODE", "CLAUDE_SESSION_ID")}

    try:
        result = subprocess.run(
            isolated_command(cmd, config), cwd=worktree, capture_output=True, text=True,
            timeout=timeout, env=env,
        )

        if result.returncode != 0:
            stderr = result.stderr.strip()[:200] if result.stderr else ""
            return f"ERROR: llmx exit {result.returncode}: {stderr}", 0.0

        output = result.stdout.strip()
        if not output:
            return "ERROR: llmx returned empty output", 0.0

        # Extract code blocks: ```python [filename]\n...\n```
        # Pattern matches ```python optionally followed by a filename
        blocks = re.findall(
            r'```python(?:\s+(\S+))?\s*\n(.*?)```',
            output, re.DOTALL,
        )

        if not blocks:
            return "ERROR: no code block in llmx output", 0.0

        editable = config["editable_files"]

        for block_filename, block_content in blocks:
            # Match block to editable file
            target = None
            if block_filename:
                # Try exact match or basename match
                for ef in editable:
                    if block_filename == ef or block_filename == Path(ef).name:
                        target = ef
                        break
            if target is None and len(editable) == 1:
                target = editable[0]
            if target is None:
                continue

            target_path = worktree / target
            target_path.write_text(block_content)

        # Description: first non-empty line before the code block
        description = ""
        for line in output.split("\n"):
            line = line.strip()
            if line and not line.startswith("```") and not line.startswith("#"):
                description = line[:120]
                break

        return description or "llmx edit (no description)", 0.0

    except subprocess.TimeoutExpired:
        return f"TIMEOUT: llmx took >{timeout}s", 0.0


def run_mutator(config: dict, worktree: Path, prompt: str) -> tuple[str, float]:
    """Dispatch to the configured mutator engine."""
    engine = config.get("engine", "claude")
    if engine in ("codex", "codex-cli"):
        return _run_mutator_codex(config, worktree, prompt)
    if engine == "llmx":
        return _run_mutator_llmx(config, worktree, prompt)
    return _run_mutator_claude(config, worktree, prompt)


# ---------------------------------------------------------------------------
# LEARNINGS.md management
# ---------------------------------------------------------------------------

def update_learnings(worktree: Path, log: ExperimentLog):
    """Summarize recent failures into LEARNINGS.md."""
    recent = log.load_recent(50)
    discards = [
        e for e in recent
        if e["status"] in {"discard", "crash", "holdout_discard", "stress_discard", "skipped_duplicate"}
    ]

    if not discards:
        return

    learnings_path = worktree / "LEARNINGS.md"

    lines = ["# What Has Been Tried\n"]
    lines.append(f"_Auto-generated from {len(discards)} discarded/crashed experiments._\n")

    # Group by rough category (first few words of description)
    categories: dict[str, list] = {}
    for e in discards:
        desc = e.get("description", "unknown")
        # Use first 3 words as category key
        node = e.get("node_type", "unknown")
        key = f"{node}: {' '.join(desc.split()[:3]).lower()}"
        categories.setdefault(key, []).append(e)

    for key, entries in sorted(categories.items(), key=lambda x: -len(x[1])):
        lines.append(f"\n## {key} ({len(entries)} attempts)")
        for e in entries[-3:]:  # show last 3 per category
            mv = f"{e.get('metric_value', 0):.6f}" if e.get("metric_value") is not None else "crash"
            lines.append(f"- Exp #{e['experiment_id']}: {mv} — {e.get('description', '')}")

    learnings_path.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Progress visualization
# ---------------------------------------------------------------------------

def print_progress(log: ExperimentLog, direction: str):
    """Print ASCII progress chart."""
    entries = log.load_recent(9999)
    if not entries:
        print("No experiments yet.")
        return

    kept = [e for e in entries if e["status"] == "keep" and e.get("metric_value") is not None]
    if not kept:
        print(f"Total experiments: {len(entries)}, no improvements yet.")
        return

    values = [e["metric_value"] for e in kept]
    best_val = min(values) if direction == "lower" else max(values)
    baseline = values[0] if values else 0

    print(f"\n{'='*60}")
    print(f"  Autoresearch Progress")
    print(f"{'='*60}")
    print(f"  Total experiments: {len(entries)}")
    print(f"  Kept:    {len(kept)}")
    print(f"  Discard: {sum(1 for e in entries if e['status'] == 'discard')}")
    print(f"  Crash:   {sum(1 for e in entries if e['status'] == 'crash')}")
    print(f"  Baseline: {baseline:.6f}")
    print(f"  Best:     {best_val:.6f}")
    if baseline != 0:
        improvement = abs(best_val - baseline) / abs(baseline) * 100
        print(f"  Improvement: {improvement:.2f}%")
    print(f"  Total cost: ${log.total_cost():.2f}")
    print(f"{'='*60}")

    # Running best chart
    print(f"\n  Running best ({direction} is better):")
    running_best = []
    current_best = baseline
    for e in entries:
        if e["status"] == "keep" and e.get("metric_value") is not None:
            if direction == "lower":
                current_best = min(current_best, e["metric_value"])
            else:
                current_best = max(current_best, e["metric_value"])
        running_best.append(current_best)

    # Simple ASCII chart (last 50 experiments)
    display = running_best[-50:]
    if len(display) > 1:
        lo, hi = min(display), max(display)
        spread = hi - lo if hi != lo else 1
        width = 40
        for i, v in enumerate(display):
            bar_pos = int((v - lo) / spread * width)
            marker = "█" * bar_pos
            exp_num = len(entries) - len(display) + i
            print(f"  {exp_num:4d} |{marker:<{width}}| {v:.6f}")

    print()

    # Top improvements
    print("  Top improvements:")
    for e in kept[-5:]:
        print(f"    #{e['experiment_id']:4d}: {e['metric_value']:.6f} — {e.get('description', '')[:60]}")
    print()


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run_experiment_loop(config: dict, config_path: Path, tag: str,
                        max_experiments: int = DEFAULT_MAX_EXPERIMENTS):
    """Run the autoresearch loop."""
    # Resolve paths relative to config file
    config_dir = config_path.parent.resolve()
    repo_root = config_dir

    # Find actual git root
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=config_dir, capture_output=True, text=True,
    )
    if result.returncode == 0:
        repo_root = Path(result.stdout.strip())

    log_dir = config_dir / "runs" / tag
    log = ExperimentLog(log_dir)

    print(f"[autoresearch] Config: {config_path}")
    print(f"[autoresearch] Tag: {tag}")
    print(f"[autoresearch] Log dir: {log_dir}")
    print(f"[autoresearch] Metric: {config['metric_name']} ({config['metric_direction']})")
    print(f"[autoresearch] Editable: {config['editable_files']}")
    print(f"[autoresearch] Max experiments: {max_experiments}")
    print()

    # Setup worktree
    print("[autoresearch] Setting up worktree...")
    worktree = setup_worktree(repo_root, tag)
    experiment_cwd = resolve_experiment_cwd(config_path, repo_root, worktree)
    print(f"[autoresearch] Worktree: {worktree}")
    print(f"[autoresearch] Experiment cwd: {experiment_cwd}")

    experiment_id = log.count()
    consecutive_discards = 0
    checked_out_config = experiment_cwd / config_path.name
    if checked_out_config.is_file() and "holdout_every_k_keeps" in json.loads(checked_out_config.read_text()):
        raise ValueError("legacy holdout worktree: use a fresh run tag")
    private_cases = read_private_cases(config, repo_root)
    incumbent = private_score(config, experiment_cwd, private_cases)
    keeps_since_stress = 0

    # Seed implementations: evaluate known baselines before mutation begins
    seeds = config.get("seed_implementations", [])
    if seeds and experiment_id == 0:
        print(f"[autoresearch] Evaluating {len(seeds)} seed implementations...")
        import shutil as _shutil
        for i, seed_path in enumerate(seeds):
            seed_src = Path(seed_path)
            if not seed_src.is_absolute():
                seed_src = config_dir / seed_src
            if not seed_src.exists():
                print(f"[autoresearch] WARN: seed {seed_path} not found, skipping")
                continue
            # Copy seed files into worktree editable locations
            for editable in config["editable_files"]:
                src = seed_src / editable
                dst = experiment_cwd / editable
                if src.exists():
                    _shutil.copy2(str(src), str(dst))
            commit_hash = git_commit(worktree, f"seed #{i}: {seed_src.name}")
            metric_value, eval_output = run_eval(
                experiment_cwd, config["eval_command"], config["metric_name"],
                timeout=config["time_budget_seconds"] + 60, config=config,
            )
            seed_score = private_score(config, experiment_cwd, private_cases)
            seed_status = holdout_decision(config, incumbent, seed_score)
            if metric_value is None:
                seed_status = "crash"
            if seed_status == "keep":
                incumbent = seed_score
                seed_status = "seed"
            log.log_experiment({
                "experiment_id": experiment_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "commit": commit_hash if seed_status == "seed" else None,
                "metric_value": metric_value,
                "status": seed_status,
                "description": f"seed: {seed_src.name}",
                "cost_usd": 0.0,
                "elapsed_seconds": 0.0,
                "eval_output_tail": (eval_output or "")[-500:],
                "patch_hash": f"seed-{i}",
                "patch_signature": f"seed-{i}",
                "node_type": "seed",
                "parent_experiment_ids": [],
            })
            if seed_status == "seed":
                print(f"[autoresearch] Seed {seed_src.name}: {config['metric_name']}={metric_value:.6f}")
            else:
                print(f"[autoresearch] Seed {seed_src.name}: {seed_status}")
                git_reset_hard(worktree)
            experiment_id += 1

    # Timing probe: run 1 experiment to measure mutator latency, auto-adjust timeout
    if experiment_id == 0 or (seeds and experiment_id == len(seeds)):
        configured_timeout = config.get("mutator_timeout", 300)
        probe_prompt = build_prompt(config, experiment_cwd, log, node_type="mutation", parent_entries=[])
        print(f"[autoresearch] Timing probe (configured timeout: {configured_timeout}s)...")
        probe_t0 = time.time()
        probe_desc, _ = run_mutator(config, experiment_cwd, probe_prompt)
        probe_elapsed = time.time() - probe_t0
        timed_out = "TIMEOUT" in probe_desc

        if timed_out:
            print(f"[autoresearch] ⚠ Probe timed out at {configured_timeout}s — "
                  f"consider increasing mutator_timeout")
        else:
            print(f"[autoresearch] Probe completed in {probe_elapsed:.0f}s")
            # Auto-adjust: set timeout to 2x observed latency (min: configured value)
            suggested = max(configured_timeout, int(probe_elapsed * 2))
            if suggested > configured_timeout:
                print(f"[autoresearch] Auto-adjusting timeout: {configured_timeout}s → {suggested}s")
                config["mutator_timeout"] = suggested

        # Reset worktree from probe (don't count it)
        if git_has_changes(worktree):
            git_discard_uncommitted(worktree)
        print()

    try:
        while experiment_id < max_experiments:
            experiment_id += 1
            t0 = time.time()
            print(f"\n{'='*60}")
            print(f"[autoresearch] Experiment #{experiment_id}")
            print(f"{'='*60}")

            # 1. Build prompt
            node_type = select_node_type(config, experiment_id, consecutive_discards)
            parent_entries = log.select_archive_parents(
                config["metric_direction"],
                k=int(config.get("parent_sample_size", 5)),
            )
            parent_ids = [e["experiment_id"] for e in parent_entries]
            print(f"[autoresearch] Node: {node_type} | parents: {parent_ids or 'none'}")
            prompt = build_prompt(
                config,
                experiment_cwd,
                log,
                node_type=node_type,
                parent_entries=parent_entries,
            )

            # 2. Run mutator (LLM edits code)
            print("[autoresearch] Running mutator...")
            description, cost = run_mutator(config, experiment_cwd, prompt)
            print(f"[autoresearch] Mutator done: {description[:80]}")

            # 2b. Check for mutator errors (billing, model errors, etc.)
            if description.startswith(("ERROR:", "CAPPED:")):
                print(f"[autoresearch] MUTATOR ERROR: {description}")
                log.log_experiment({
                    "experiment_id": experiment_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "status": "capped" if description.startswith("CAPPED:") else "error",
                    "description": description,
                    "cost_usd": cost,
                    "node_type": node_type,
                    "parent_experiment_ids": parent_ids,
                })
                # Fatal errors — don't keep looping
                if "billing" in description.lower() or "credit" in description.lower():
                    print("[autoresearch] FATAL: billing error, stopping loop")
                    break
                consecutive_discards += 1
                continue

            # 3. Check if anything changed
            if not git_has_changes(worktree):
                print("[autoresearch] No changes made, skipping eval")
                log.log_experiment({
                    "experiment_id": experiment_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "status": "no_change",
                    "description": description,
                    "cost_usd": cost,
                    "node_type": node_type,
                    "parent_experiment_ids": parent_ids,
                })
                consecutive_discards += 1
                continue

            # 4. Archive and reject repeated patches before spending eval time.
            diff = git_diff(worktree)
            patch_hash = hashlib.sha256(diff.encode()).hexdigest()[:12]
            signature = patch_signature(diff)
            log.save_patch(experiment_id, diff, rationale=description)

            novelty_status = "novel"
            if log.has_patch_hash(patch_hash):
                novelty_status = "duplicate_patch_hash"
            elif log.has_patch_signature(signature):
                novelty_status = "duplicate_patch_signature"

            if novelty_status != "novel":
                print(f"[autoresearch] SKIP: {novelty_status} (hash={patch_hash}, sig={signature})")
                log.log_experiment({
                    "experiment_id": experiment_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "commit": None,
                    "metric_value": None,
                    "status": "skipped_duplicate",
                    "description": description,
                    "cost_usd": cost,
                    "elapsed_seconds": round(time.time() - t0, 1),
                    "eval_output_tail": None,
                    "patch_hash": patch_hash,
                    "patch_signature": signature,
                    "novelty_status": novelty_status,
                    "node_type": node_type,
                    "parent_experiment_ids": parent_ids,
                })
                git_discard_uncommitted(worktree)
                consecutive_discards += 1
                continue

            # 5. Commit
            commit_msg = f"experiment #{experiment_id}: {description[:72]}"
            commit_hash = git_commit(worktree, commit_msg)
            print(f"[autoresearch] Committed: {commit_hash}")

            # 6. Run eval
            print(f"[autoresearch] Running eval: {config['eval_command']}")
            metric_value, eval_output = run_eval(
                experiment_cwd, config["eval_command"], config["metric_name"],
                timeout=config["time_budget_seconds"] + 60, config=config,  # budget + startup margin
            )

            elapsed = time.time() - t0

            # 7. Decide keep/discard
            if metric_value is None:
                status = "crash"
                print(f"[autoresearch] CRASH: {eval_output[:200]}")
                git_reset_hard(worktree)
                consecutive_discards += 1
            else:
                best = log.best_metric(config["metric_direction"])
                improved = False
                if best is None:
                    improved = True  # first successful experiment
                elif config["metric_direction"] == "lower":
                    improved = metric_value < best
                else:
                    improved = metric_value > best

                if improved:
                    candidate = private_score(config, experiment_cwd, private_cases)
                    status = holdout_decision(config, incumbent, candidate)
                else:
                    status = "discard"

                if status == "keep":
                    keeps_since_stress += 1
                    consecutive_discards = 0
                    # Amend commit with reproducibility receipt
                    receipt_msg = (
                        f"experiment #{experiment_id}: {description[:72]}\n\n"
                        f"{config['metric_name']}: {metric_value:.6f} (prev best: {best})\n"
                        f"cost: ${cost:.4f} | elapsed: {elapsed:.1f}s\n"
                        f"config: {hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:12]}"
                    )
                    try:
                        git_amend_message(worktree, receipt_msg)
                    except Exception:
                        pass  # non-critical — original commit stands
                    print(f"[autoresearch] ✓ KEEP: {config['metric_name']}={metric_value:.6f} "
                          f"(prev best: {best})")
                else:
                    consecutive_discards += 1
                    print(f"[autoresearch] ✗ {status.upper()}: {config['metric_name']}={metric_value:.6f} "
                          f"(best: {best})")
                    git_reset_hard(worktree)

            # 8. Log
            entry = {
                "experiment_id": experiment_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "commit": commit_hash if status == "keep" else None,
                "metric_value": metric_value,
                "status": status,
                "description": description,
                "cost_usd": cost,
                "elapsed_seconds": round(elapsed, 1),
                "eval_output_tail": eval_output[-500:] if eval_output else None,
                "patch_hash": patch_hash,
                "patch_signature": signature,
                "novelty_status": novelty_status,
                "node_type": node_type,
                "parent_experiment_ids": parent_ids,
            }

            # 12. Stress eval (optional distribution-shift probe, also enforced)
            if (status == "keep"
                and config.get("stress_eval_command")
                and keeps_since_stress >= config.get("stress_every_k_keeps", 5)):
                print("[autoresearch] Running stress evaluation...")
                stress_val, stress_out = run_eval(
                    experiment_cwd, config["stress_eval_command"], config["metric_name"], config=config,
                    timeout=config["time_budget_seconds"] * 2,
                )
                keeps_since_stress = 0
                entry["stress_metric_value"] = stress_val
                entry["stress_output_tail"] = stress_out[-500:] if stress_out else None
                if stress_val is not None:
                    print(f"[autoresearch] Stress {config['metric_name']}={stress_val:.6f}")
                    if generalization_worse(metric_value, stress_val, config["metric_direction"]):
                        reason = (
                            f"Stress mismatch: main={metric_value:.6f}, "
                            f"stress={stress_val:.6f} (direction={config['metric_direction']})"
                        )
                        print(f"[autoresearch] STRESS DISCARD: {reason}")
                        write_generalization_discard(
                            log, experiment_id, "stress", metric_value, stress_val,
                            config["metric_direction"], description,
                        )
                        git_reset_hard(worktree)
                        status = "stress_discard"
                        entry["status"] = status
                        entry["commit"] = None
                        consecutive_discards += 1
                else:
                    entry["stress_status"] = "crash"

            if status == "keep":
                incumbent = candidate
            log.log_experiment(entry)

            # 9. Update LEARNINGS.md periodically
            if experiment_id % LEARNINGS_UPDATE_INTERVAL == 0:
                print("[autoresearch] Updating LEARNINGS.md...")
                update_learnings(experiment_cwd, log)

            # 10. Stall detection
            if consecutive_discards >= DEFAULT_STALL_THRESHOLD:
                print(f"[autoresearch] STALL: {consecutive_discards} consecutive discards")
                # Will naturally inject "try something radically different" via the prompt
                # (recent results table shows the streak)

            # Progress summary every 10 experiments
            if experiment_id % 10 == 0:
                print_progress(log, config["metric_direction"])

    except KeyboardInterrupt:
        print("\n[autoresearch] Interrupted by user")
    finally:
        print(f"\n[autoresearch] Final results after {experiment_id} experiments:")
        print_progress(log, config["metric_direction"])
        print(f"[autoresearch] Worktree preserved at: {worktree}")
        print(f"[autoresearch] Results: {log.tsv_path}")
        print(f"[autoresearch] To merge best to main:")
        print(f"  cd {repo_root} && git merge autoresearch/{tag}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_run(args):
    config = load_config(args.config)
    tag = args.tag or datetime.now().strftime("%b%d").lower()
    run_experiment_loop(
        config,
        Path(args.config),
        tag,
        max_experiments=args.max_experiments,
    )


def cmd_results(args):
    config_dir = Path(args.config).parent.resolve()

    # Find most recent run
    runs_dir = config_dir / "runs"
    if not runs_dir.exists():
        print("No runs found.")
        return

    tag = args.tag
    if not tag:
        # Use most recent
        tags = sorted(runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        if not tags:
            print("No runs found.")
            return
        tag = tags[0].name

    log = ExperimentLog(runs_dir / tag)
    entries = log.load_recent(args.last)

    if args.status:
        entries = [e for e in entries if e["status"] == args.status]

    print(f"Results for {tag} (last {args.last}, filter={args.status or 'all'}):\n")
    print(f"{'#':>4}  {'metric':>10}  {'cost':>7}  {'status':<8}  description")
    print("-" * 80)
    for e in entries:
        mv = f"{e.get('metric_value', 0):.6f}" if e.get("metric_value") is not None else "  crash"
        cost = f"${e.get('cost_usd', 0):.3f}"
        print(f"{e['experiment_id']:4d}  {mv}  {cost:>7}  {e['status']:<8}  {e.get('description', '')[:40]}")


def cmd_progress(args):
    config = load_config(args.config)
    config_dir = Path(args.config).parent.resolve()
    runs_dir = config_dir / "runs"
    if not runs_dir.exists():
        print("No runs found.")
        return

    tag = args.tag
    if not tag:
        tags = sorted(runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        if not tags:
            print("No runs found.")
            return
        tag = tags[0].name

    log = ExperimentLog(runs_dir / tag)
    print_progress(log, config["metric_direction"])


def main():
    parser = argparse.ArgumentParser(
        description="Autoresearch — evolutionary code search with LLM-as-mutator"
    )
    sub = parser.add_subparsers(dest="command")

    # run
    p_run = sub.add_parser("run", help="Run the experiment loop")
    p_run.add_argument("--config", required=True, help="Path to config JSON")
    p_run.add_argument("--tag", help="Run tag (default: date-based)")
    p_run.add_argument("--max-experiments", type=int, default=DEFAULT_MAX_EXPERIMENTS)
    p_run.set_defaults(func=cmd_run)

    # results
    p_res = sub.add_parser("results", help="Show experiment results")
    p_res.add_argument("--config", required=True)
    p_res.add_argument("--tag", help="Run tag")
    p_res.add_argument("--last", type=int, default=30)
    p_res.add_argument("--status", help="Filter by status (keep/discard/crash)")
    p_res.set_defaults(func=cmd_results)

    # progress
    p_prog = sub.add_parser("progress", help="Show progress chart")
    p_prog.add_argument("--config", required=True)
    p_prog.add_argument("--tag", help="Run tag")
    p_prog.set_defaults(func=cmd_progress)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)
    args.func(args)


if __name__ == "__main__":
    main()
