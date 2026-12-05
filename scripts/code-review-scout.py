#!/usr/bin/env python3
"""Continuous code review scout — dispatches code chunks to local CLI reviewers.

Groups files by directory, keeps each batch under CLI context limits (~40KB),
dispatches to codex (GPT-6.2 Astra low, default) or gemini via llmx,
writes structured findings to artifacts/code-review/{project}/{date}.jsonl.

Transport probe (no LLM call): `llmx chat --dry-run --subscription -m gpt-6.2-astra`.
Composer 2.5 retired 2026-10-07 (operator: outdated); the cursor provider is gone.
See `decisions/2026-06-15-llmx-refactor-dispatch-layer.md` for subscription/API policy.

Usage:
  code-review-scout.py <project_path> [--focus refactoring]
  code-review-scout.py <project_path> --focus dead-code --provider openai
  code-review-scout.py <project_path> --focus optimization --dry-run
  code-review-scout.py <project_path> --list-modules
  code-review-scout.py <project_path> --module tools/downloaders
  code-review-scout.py <project_path> --file scripts/a.py --file scripts/b.py
  code-review-scout.py <project_path> --all-providers

Focus areas (rotate these):
  refactoring    — simplification, duplication, clarity
  dead-code      — unused functions/imports/variables, unreachable code
  optimization   — performance, unnecessary allocations, O(n²) patterns
  patterns       — inconsistent conventions, anti-patterns
  silent-failure — swallowed errors, unchecked returncodes, unmarked fallbacks
  security       — injection, path traversal, unsafe deserialization

Coverage: every run that dispatches prints `Coverage: reviewed N of M selected files`
to stdout. Exit 2 = a selected path cannot be reviewed (missing, not source, oversized;
nothing dispatched). Exit 3 = a batch failed or timed out; its files are listed.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

# CLI context budget: tested up to 100KB via gemini-cli/codex-cli (stdin piping).
# Model context is 1M tokens but CLI calls are free — keep batches moderate for
# focused review quality (not a hard transport limit).
MAX_BATCH_BYTES = 100_000  # exact-file transport is verified through 100KB
MAX_FILE_BYTES = 75_000  # fail loud above this until line-aware chunking exists
EXTENSIONS = {
    ".py",
    ".js",
    ".cjs",
    ".mjs",
    ".jsx",
    ".ts",
    ".tsx",
    ".svelte",
    ".vue",
    ".sh",
    ".sql",
    ".rs",
    ".go",
    ".swift",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".m",
    ".mm",
    ".java",
    ".kt",
    ".rb",
    ".lua",
    ".zig",
    ".cs",
}
SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "node_modules",
    ".tox",
    ".mypy_cache",
    "dist",
    "build",
    ".context",
    ".model-review",
    "data",
    "databases",
    "artifacts",
    ".claude",
}

ARTIFACTS_BASE = Path(__file__).parent.parent / "artifacts" / "code-review"


class CoverageError(RuntimeError):
    """The scout cannot prove complete coverage of the selected source set."""


class DispatchError(RuntimeError):
    """A selected review batch did not produce a reviewer verdict."""


def checked_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError as exc:
        raise CoverageError(f"cannot stat selected source file {path}: {exc}") from exc


FOCUS_PROMPTS = {
    "refactoring": (
        "Review for refactoring opportunities: duplicated logic, overly complex functions, "
        "functions doing too many things, unclear naming, code that could be simplified. "
        "Ignore style-only issues (formatting, docstrings). Focus on structural improvements."
    ),
    "dead-code": (
        "Find dead code: functions never called (check imports and call sites within the batch), "
        "unused imports, unreachable branches, commented-out code blocks, variables assigned but "
        "never read. Be conservative — if a function might be called externally (CLI entry point, "
        "MCP handler, test fixture), don't flag it."
    ),
    "optimization": (
        "Find performance issues: O(n²) or worse patterns in loops, repeated file/DB reads that "
        "could be cached, unnecessary copies of large data, blocking I/O in async contexts, "
        "repeated subprocess calls that could be batched. Ignore micro-optimizations."
    ),
    "patterns": (
        "Find inconsistent patterns: same problem solved differently across files, inconsistent "
        "return types, mixed conventions (some files use X, others use Y for the same thing). "
        "Reference the specific inconsistency. Swallowed errors belong to the silent-failure focus."
    ),
    # Lens ported from Anthropic's pr-review-toolkit silent-failure-hunter, retargeted from
    # web apps (Sentry, user-facing messages) to research/agent infra, where the cost of a
    # silent failure is a wrong number or a stage reported done that never ran.
    "silent-failure": (
        "Find silent failures: places where an error happens but the program continues as if it "
        "succeeded. Flag: (1) except blocks that pass, only log, or return None/[]/{}/0/'' so the "
        "caller cannot tell failure from an empty result; (2) bare `except:` or `except Exception` "
        "around code that can fail in more than one way, naming which unrelated errors it would "
        "hide; (3) subprocess calls whose returncode is unchecked (no check=True, no rc test), and "
        "shell `|| true` or `2>/dev/null` on commands whose failure matters; (4) fallbacks that "
        "substitute a different source, proxy, cached value or default without marking the "
        "result as degraded; (5) retry loops that exhaust and then continue with no error "
        "raised; (6) `.get(key, default)` or `or default` on fields whose absence means the "
        "input is malformed; (7) functions that report success (exit 0, 'done', status=ok) on a "
        "path where the work was skipped; (8) handlers that collapse different failures (missing "
        "dependency, parse error, network error) into one None/False, so the caller reports the "
        "wrong cause, e.g. 'could not download' when the download succeeded and a later step "
        "failed. A logger.warning in library or server code is NOT visible to the caller and "
        "does not excuse a swallow. Do not flag handlers that re-raise, return an error object "
        "that keeps the original cause and that the caller checks, or degrade with a warning the "
        "caller or user actually receives. For each finding name the hidden failure and what "
        "the caller would wrongly believe."
    ),
    "security": (
        "Find security issues: command injection (unsanitized input in subprocess/os.system), "
        "path traversal, SQL injection, unsafe deserialization (pickle/yaml.load), hardcoded "
        "secrets, overly permissive file permissions. Only flag real risks, not theoretical."
    ),
}

PROVIDERS = {
    "google": {
        "model_flag": "-p google -m gemini-3.1-pro-preview",
        # Gemini routes to the paid API since 2026-05-31 (free gemini-cli retired).
        "extra": "--timeout 180",
        "name": "gemini",
    },
    "openai": {
        # --subscription = codex-cli ($0); bare -p openai billed the metered API.
        # --lean: the code is inlined, so the reviewer needs none of Codex's tools or context.
        "model_flag": "--subscription --lean -m gpt-6.2-astra",
        # Astra low: operator-chosen scout tier when Composer retired (2026-10-07).
        "extra": "--reasoning-effort low --timeout 180",
        "name": "gpt",
    },
    "sol": {
        # Fallback when Astra's Codex plan limit binds (llmx exit 6); not in --both/--all-providers.
        "model_flag": "--subscription --lean -m gpt-6.2-sol",
        "extra": "--reasoning-effort high --timeout 300",
        "name": "sol",
    },
    "sol-api": {
        # Metered OpenAI API (gpt-6.2-sol, $2/$10 per M tokens): the fallback when both
        # Codex models return llmx exit 6 (plan exhausted). Not in --both/--all-providers.
        "model_flag": "--auth api -m gpt-6.2-sol",
        "extra": "--reasoning-effort high --timeout 300",
        "name": "sol-api",
    },
}


def walk_files(root: Path) -> list[Path]:
    """Every file under root outside SKIP_DIRS."""
    return [
        path
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and not any(part in SKIP_DIRS for part in path.relative_to(root).parts[:-1])
    ]


def is_source(path: Path) -> bool:
    """A reviewable suffix, or an extensionless script that starts with a shebang."""
    if path.suffix:
        return path.suffix in EXTENSIONS
    with path.open("rb") as handle:
        return handle.read(2) == b"#!"


def gather_files(root: Path, every: list[Path] | None = None) -> list[Path]:
    """Collect reviewable source files; files under 50 bytes are too small to review."""
    every = walk_files(root) if every is None else every
    return [path for path in every if is_source(path) and checked_size(path) >= 50]


def select_explicit_files(root: Path, names: list[str]) -> tuple[list[Path], list[str]]:
    """Resolve every `--file` name; return the deduplicated files and one problem per bad path.

    An explicit name skips the whole-repo walk heuristics (SKIP_DIRS, the 50-byte floor) but
    must exist inside the root, be source by the suffix/shebang rule and fit one batch.
    """
    selected: list[Path] = []
    problems: list[str] = []
    for name in names:
        candidate = (root / name).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            problems.append(f"{name}: outside the project root {root}")
            continue
        if not candidate.exists():
            problems.append(f"{name}: does not exist")
            continue
        if not candidate.is_file():
            problems.append(f"{name}: not a regular file")
            continue
        try:
            source = is_source(candidate)
        except OSError as exc:
            problems.append(f"{name}: cannot read: {exc}")
            continue
        if not source:
            problems.append(f"{name}: not source by suffix or shebang")
            continue
        size = checked_size(candidate)
        if size > MAX_BATCH_BYTES:
            problems.append(f"{name}: {size} bytes exceeds the per-file limit={MAX_BATCH_BYTES}")
            continue
        if candidate not in selected:
            selected.append(candidate)
    return selected, problems


def review_all(
    batches: list[list[Path]],
    providers: list[dict],
    review_batch,
    workers: int,
) -> tuple[list[dict], list[tuple[str, list[Path], str]]]:
    """Run every batch through every provider; collect findings and each failed dispatch."""
    findings: list[dict] = []
    failures: list[tuple[str, list[Path], str]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        for index, batch in enumerate(batches):
            for provider in providers:
                future = pool.submit(review_batch, index, batch, provider)
                futures[future] = (f"{provider['name']}:batch-{index + 1}", batch)
        for future in as_completed(futures):
            label, batch = futures[future]
            try:
                findings.extend(future.result())
            except (DispatchError, CoverageError) as exc:
                print(f"  {label} FAILED: {exc}", file=sys.stderr)
                failures.append((label, batch, str(exc)))
    return findings, failures


def unreviewed_by_kind(
    every: list[Path], reviewed: list[Path], root: Path, modules: list[str]
) -> str:
    """Count the selected modules' files the review leaves out, by suffix (or name)."""
    grouped = group_by_module(every, root)
    kept = set(reviewed)
    counts: dict[str, int] = defaultdict(int)
    for module in modules:
        for path in grouped.get(module, []):
            if path not in kept:
                counts[path.suffix or path.name] += 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{kind} {count}" for kind, count in ranked)


def group_by_module(files: list[Path], root: Path) -> dict[str, list[Path]]:
    """Group files by their parent directory (1 level deep from root)."""
    groups: dict[str, list[Path]] = defaultdict(list)
    for f in files:
        rel = f.relative_to(root)
        # Use first directory component as module, or "root" for top-level files
        parts = rel.parts
        if len(parts) == 1:
            module = "."
        elif len(parts) == 2:
            module = parts[0]
        else:
            # Group by first two levels for deeper nesting
            module = str(Path(parts[0]) / parts[1])
        groups[module].append(f)
    return dict(sorted(groups.items()))


def make_batches(files: list[Path], root: Path) -> list[list[Path]]:
    """Split files into batches that fit within CLI context limit."""
    batches = []
    current_batch = []
    current_size = 0

    for f in files:
        size = checked_size(f)
        if current_size + size > MAX_BATCH_BYTES and current_batch:
            batches.append(current_batch)
            current_batch = []
            current_size = 0
        current_batch.append(f)
        current_size += size

    if current_batch:
        batches.append(current_batch)
    return batches


def build_code_context(files: list[Path], root: Path) -> str:
    """Concatenate files into a single context string."""
    parts = []
    for f in files:
        rel = f.relative_to(root)
        try:
            content = f.read_text(errors="replace")
        except OSError as exc:
            raise CoverageError(f"cannot read selected source file {f}: {exc}") from exc
        parts.append(f"### {rel}\n```{f.suffix.lstrip('.')}\n{content}\n```\n")
    return "\n".join(parts)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def load_previous_findings(project_name: str) -> set[str]:
    """Load hashes of previously reported findings to deduplicate."""
    project_dir = ARTIFACTS_BASE / project_name
    if not project_dir.exists():
        return set()
    hashes = set()
    for f in sorted(project_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            try:
                entry = json.loads(line)
                # Hash on file + category + description core
                key = f"{entry.get('file', '')}:{entry.get('category', '')}:{entry.get('description', '')[:80]}"
                hashes.add(hashlib.sha256(key.encode()).hexdigest()[:12])
            except (json.JSONDecodeError, KeyError, AttributeError):
                continue
    return hashes


# Track which provider hit a hard rate limit so we skip remaining batches for it
_rate_limited_providers: set[str] = set()


def dispatch_review(code_context: str, focus: str, provider_cfg: dict, batch_label: str) -> str:
    """Send code to LLM CLI for review. Returns raw output.

    On rate limit: retries once after 30s. If still limited, marks the provider
    as exhausted for the rest of this run (no point waiting hours).
    """
    import time as _time

    provider_name = provider_cfg["name"]
    if provider_name in _rate_limited_providers:
        raise DispatchError(f"[{batch_label}] not reviewed because {provider_name} is rate limited")

    focus_prompt = FOCUS_PROMPTS[focus]

    # Fixed per focus, so it goes in -s: one cacheable prefix across a run's batches.
    system = f"""You are a code reviewer. Be concrete and specific. Use the exact file paths shown in ### headers.
Output ONLY findings, one per line, in this exact format:
FILEPATH:LINE SEVERITY CATEGORY description

Where FILEPATH is the exact relative path from the ### header (e.g., scripts/foo.py).
SEVERITY: HIGH, MEDIUM, or LOW
CATEGORY: {focus}

If no issues found, output exactly: NO_ISSUES

Do not output explanations, headers, or markdown formatting. Just the findings, one per line."""

    prompt = f"""Review the following code files. Focus: {focus_prompt}

{code_context}"""

    model_parts = provider_cfg["model_flag"].split()
    extra_parts = provider_cfg["extra"].split()
    cmd = ["llmx", "chat"] + model_parts + extra_parts + ["-s", system, prompt]
    review_env = os.environ.copy()

    for attempt in range(2):  # try once, retry once on rate limit
        try:
            result = subprocess.run(
                cmd,
                check=False,  # the returncode is classified below
                capture_output=True,
                text=True,
                timeout=300,  # 5 min max
                env=review_env,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
            if result.returncode == 3:  # rate limit
                if attempt == 0:
                    print(
                        f"  [{batch_label}] rate limited, retrying in 30s...",
                        file=sys.stderr,
                    )
                    _time.sleep(30)
                    continue
                else:
                    # Still limited after retry — give up on this provider
                    print(
                        f"  [{batch_label}] {provider_name} rate limited twice, "
                        f"skipping remaining batches for this provider",
                        file=sys.stderr,
                    )
                    _rate_limited_providers.add(provider_name)
                    raise DispatchError(
                        f"[{batch_label}] reviewer rate limited twice: {provider_name}"
                    )
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
                raise DispatchError(
                    f"[{batch_label}] reviewer exited {result.returncode}: {detail[:1000]}"
                )
            raise DispatchError(f"[{batch_label}] reviewer exited successfully without a verdict")
        except subprocess.TimeoutExpired:
            raise DispatchError(f"[{batch_label}] reviewer timed out after 300s")
        except FileNotFoundError:
            raise DispatchError("llmx not found — install it first")
    raise AssertionError("review dispatch retry loop exhausted without a verdict")


def parse_findings(
    raw: str, provider_name: str, _batch_files: list[Path], _root: Path
) -> list[dict]:
    """Parse raw LLM output into structured findings."""
    normalized = raw.strip()
    if normalized == "NO_ISSUES":
        return []
    if not normalized:
        raise DispatchError("reviewer returned an empty parsing payload")

    findings = []
    invalid_lines = []
    for line in normalized.splitlines():
        line = line.strip()
        if not line:
            continue

        # Try to parse FILE:LINE SEVERITY CATEGORY description
        parts = line.split(None, 3)
        if len(parts) < 4:
            invalid_lines.append(line)
            continue

        file_line = parts[0]
        severity = parts[1].upper().rstrip(":")
        category = parts[2].lower().rstrip(":")
        description = parts[3]

        if severity not in ("HIGH", "MEDIUM", "LOW"):
            invalid_lines.append(line)
            continue

        # Split file:line
        if ":" in file_line:
            file_part, line_part = file_line.rsplit(":", 1)
            try:
                line_num = int(line_part)
            except ValueError:
                file_part = file_line
                line_num = 0
        else:
            file_part = file_line
            line_num = 0

        findings.append(
            {
                "file": file_part,
                "line": line_num,
                "severity": severity,
                "category": category,
                "description": description,
                "source": provider_name,
            }
        )

    if invalid_lines:
        preview = " | ".join(invalid_lines[:3])
        raise DispatchError("reviewer violated the findings output contract: " + preview[:1000])
    if not findings:
        raise DispatchError("reviewer returned neither exact NO_ISSUES nor a parseable finding")
    return findings


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("project_path", type=Path)
    parser.add_argument("--focus", default="refactoring", choices=list(FOCUS_PROMPTS.keys()))
    parser.add_argument(
        "--provider",
        default="openai",
        choices=list(PROVIDERS.keys()),
        help="LLM provider (openai=gpt-6.2-astra low, sol=gpt-6.2-sol high fallback, google=gemini)",
    )
    parser.add_argument(
        "--both",
        action="store_true",
        help="Dispatch to google+openai in parallel (legacy)",
    )
    parser.add_argument(
        "--all-providers",
        action="store_true",
        help="Dispatch to google+openai in parallel",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--module", type=str, default=None, help="Review only this module/directory"
    )
    selection.add_argument(
        "--file",
        action="append",
        default=None,
        help=(
            "Review this exact repo-relative file; repeat once per file. Each named "
            "file may be up to the full batch budget instead of the module limit"
        ),
    )
    parser.add_argument(
        "--list-modules",
        action="store_true",
        help="List modules and their sizes, then exit",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show batches without dispatching")
    parser.add_argument("--workers", type=int, default=2, help="Parallel dispatch workers")
    parser.add_argument(
        "--delay",
        type=float,
        default=0,
        help="Seconds to wait between batch dispatches (rate limit throttle)",
    )
    args = parser.parse_args()

    root = args.project_path.resolve()
    if not root.is_dir():
        print(f"Not a directory: {root}", file=sys.stderr)
        sys.exit(1)

    project_name = root.name
    every = walk_files(root)
    files = gather_files(root, every)
    if not files:
        print(f"No source files found in {root}")
        sys.exit(1)

    modules = group_by_module(files, root)

    if args.list_modules:
        print(f"# {project_name}: {len(files)} files in {len(modules)} modules\n")
        for mod, mod_files in modules.items():
            total_kb = sum(checked_size(f) for f in mod_files) / 1024
            oversized = sum(checked_size(f) > MAX_FILE_BYTES for f in mod_files)
            reviewable = [f for f in mod_files if checked_size(f) <= MAX_FILE_BYTES]
            batches = make_batches(reviewable, root)
            print(
                f"  {mod:<40} {len(mod_files):>4} files  {total_kb:>7.1f}KB  "
                f"{len(batches)} batches  oversized={oversized}"
            )
        return

    # Filter to exact files or a specific module if requested.
    matches: list[str] = []
    if args.file:
        target_files, problems = select_explicit_files(root, args.file)
        if problems:
            print(
                f"Coverage error: {len(problems)} selected path(s) cannot be reviewed; "
                "no review was dispatched.",
                file=sys.stderr,
            )
            for problem in problems:
                print(f"  {problem}", file=sys.stderr)
            sys.exit(2)
    elif args.module:
        if args.module not in modules:
            # Try prefix match
            matches = [m for m in modules if m.startswith(args.module)]
            if not matches:
                print(
                    f"Module '{args.module}' not found. Use --list-modules.",
                    file=sys.stderr,
                )
                sys.exit(1)
            target_files = []
            for m in matches:
                target_files.extend(modules[m])
        else:
            matches = [args.module]
            target_files = modules[args.module]
    else:
        matches = list(modules)
        target_files = files
    if not args.file:
        # A module review covers only source suffixes; name what it leaves out, so a
        # language missing from EXTENSIONS shows instead of passing as zero findings.
        left_out = unreviewed_by_kind(every, target_files, root, matches)
        if left_out:
            print(f"Not reviewed (not source by suffix): {left_out}", file=sys.stderr)

    selected_file_limit = MAX_BATCH_BYTES if args.file else MAX_FILE_BYTES
    oversized = [f for f in target_files if checked_size(f) > selected_file_limit]
    if oversized:
        print(
            f"Coverage error: {len(oversized)} selected source file(s) exceed "
            f"the selected limit={selected_file_limit}; no review was dispatched.",
            file=sys.stderr,
        )
        for path in oversized:
            print(
                f"  {path.relative_to(root)}: {checked_size(path)} bytes",
                file=sys.stderr,
            )
        print("Implement line-aware chunking or narrow the selection.", file=sys.stderr)
        sys.exit(2)

    batches = make_batches(target_files, root)
    total_kb = sum(checked_size(f) for f in target_files) / 1024

    print(
        f"# {project_name}: {len(target_files)} files, {total_kb:.0f}KB, "
        f"{len(batches)} batches, focus={args.focus}",
        file=sys.stderr,
    )

    if args.dry_run:
        for i, batch in enumerate(batches):
            batch_kb = sum(checked_size(f) for f in batch) / 1024
            print(f"\n  Batch {i + 1} ({batch_kb:.1f}KB, {len(batch)} files):")
            for f in batch:
                print(f"    {f.relative_to(root)}")
        return

    # Determine providers to use
    if args.all_providers:
        providers = [PROVIDERS[k] for k in ("google", "openai")]
    elif args.both:
        providers = [PROVIDERS["google"], PROVIDERS["openai"]]
    else:
        providers = [PROVIDERS[args.provider]]

    # Load previous findings for dedup
    prev_hashes = load_previous_findings(project_name)

    # Dispatch reviews
    def review_batch(batch_idx: int, batch: list[Path], provider: dict):
        import time as _time

        # Throttle: wait before dispatching (helps with Gemini rate limits on large runs)
        if args.delay > 0 and batch_idx > 0:
            _time.sleep(args.delay)
        label = f"{provider['name']}:batch-{batch_idx + 1}"
        code_ctx = build_code_context(batch, root)
        print(
            f"  Dispatching {label} ({len(batch)} files, {len(code_ctx) // 1024}KB)...",
            file=sys.stderr,
        )
        raw = dispatch_review(code_ctx, args.focus, provider, label)
        findings = parse_findings(raw, provider["name"], batch, root)
        print(f"  {label}: {len(findings)} findings", file=sys.stderr)
        return findings

    all_findings, failures = review_all(batches, providers, review_batch, args.workers)
    # A file counts as reviewed only when every requested provider returned a verdict for it.
    failed_files = {path for _label, batch, _error in failures for path in batch}
    unreviewed = [path for path in target_files if path in failed_files]
    reviewed_count = len(target_files) - len(unreviewed)

    # Deduplicate against previous findings
    new_findings = []
    for f in all_findings:
        key = f"{f['file']}:{f['category']}:{f['description'][:80]}"
        h = hashlib.sha256(key.encode()).hexdigest()[:12]
        if h not in prev_hashes:
            f["hash"] = h
            f["date"] = str(date.today())
            f["project"] = project_name
            f["focus"] = args.focus
            new_findings.append(f)

    # Write output
    if new_findings:
        out_dir = ARTIFACTS_BASE / project_name
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{date.today()}.jsonl"

        with open(out_file, "a") as fh:
            for f in new_findings:
                fh.write(json.dumps(f) + "\n")

        print(f"\n# {len(new_findings)} new findings → {out_file}", file=sys.stderr)

        # Also print summary to stdout for orchestrator capture
        by_severity = defaultdict(list)
        for f in new_findings:
            by_severity[f["severity"]].append(f)

        print(f"\n## Code Review: {project_name} ({args.focus})")
        print(f"**Date:** {date.today()}")
        print(f"**Files reviewed:** {reviewed_count} of {len(target_files)}")
        print(
            f"**New findings:** {len(new_findings)} "
            f"(HIGH: {len(by_severity.get('HIGH', []))}, "
            f"MEDIUM: {len(by_severity.get('MEDIUM', []))}, "
            f"LOW: {len(by_severity.get('LOW', []))})\n"
        )

        for sev in ("HIGH", "MEDIUM", "LOW"):
            for f in by_severity.get(sev, []):
                print(
                    f"- **{sev}** `{f['file']}:{f['line']}` [{f['category']}] "
                    f"{f['description']} ({f['source']})"
                )
    elif unreviewed:
        print(
            f"\n# No new findings in the reviewed files for {project_name}/{args.focus}; "
            "coverage is incomplete",
            file=sys.stderr,
        )
    else:
        print(f"\n# No new findings for {project_name}/{args.focus}", file=sys.stderr)

    # Report rate-limited providers
    if _rate_limited_providers:
        skipped = ", ".join(sorted(_rate_limited_providers))
        print(
            f"\n**Rate limited:** {skipped} — re-run later or use the other provider.",
            file=sys.stderr,
        )

    print(f"Coverage: reviewed {reviewed_count} of {len(target_files)} selected files")
    if unreviewed:
        print("Unreviewed (no reviewer verdict):")
        for path in unreviewed:
            print(f"  {path.relative_to(root)}")
        sys.exit(3)


if __name__ == "__main__":
    main()
