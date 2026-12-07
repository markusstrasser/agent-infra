"""ml_diag_gate.py — Pre-Spend ML Diagnostic Gate (`ml-diag-receipt/2`) & Canonical-Tool Neglect Detector.

Stdlib-only, zero-LLM, zero-subprocess, Python 3.9+ compatible.
Imported lazily by `pretool-circuit-breaker.py` so both Claude Code (`--dialect claude`)
and Antigravity (`--dialect agy`) enforce both gates with zero extra process spawn.

1. Pre-Spend ML Diagnostic Gate (`ml-diag-receipt/2`, Fable #105):
   Intercepts live paid Modal ML training launches (`modal run` targeting a training
   script/module such as `modal_ppo.py` or `train*.py` without `--dry-run`, `--eval-only`,
   `--allow-unverified-smoke`/`--smoke`, or `0 < --max-dollars <= 0.50`) and requires a fresh
   (<48h) machine-written JSON receipt keyed by `(git_sha, config_hash)`
   (`diag-receipt-<sha>-<cfg>.json`, scanning `diag-receipt-*.json` in `~/.cache/<project>/`
   or repo-local cache) with cryptographically verified evidence:
     - `schema_version == "ml-diag-receipt/2"` (v1 self-attested booleans rejected)
     - `git_sha` (7-40 hex chars, matching repo `.git/HEAD` prefix when HEAD is resolvable)
     - `config_hash` (4-64 hex/slug chars; must match `--run-id`/`--config-hash` when passed)
     - `created_utc` (ISO-8601 UTC, <48h old, not >5m in the future)
     - `evidence.diagnose_report` & `evidence.eval_report`: distinct real non-empty JSON
       objects on disk matching 64-hex SHA-256 digests (max 8 entries, 16 MiB/file, 32 MiB total)
     - `prereg`: `{hypothesis, min_delta, kill_threshold}` — all non-empty, non-placeholder
     - `frontier_refs`: non-empty list of verified arXiv/DOI/URL/memo/existing-file refs
     - zero `NaN`/`±Inf` floats anywhere and zero `null` values in `metrics`
   Corrupt, non-dict, oversized, or deeply-nested receipts are DENIED (never treated as pass).
   Also hard-denies live paid training launches if any `required_before_paid: true` tool in
   the repo's optional `tools/canonical_tools.json` (or `.claude/canonical-tools.json`) is stale.

2. Canonical-Tool Neglect & Scratch-Bypass Detector:
   Reads optional repo-local `tools/canonical_tools.json` or `.claude/canonical-tools.json`.
   On repos without a manifest: zero-cost no-op. Fails open on malformed manifest JSON/regex.
   On `write_file`/`edit_file` to `scratch/*.py` (including brain scratch dirs) or
   `run_command`/`Bash` inline `python -c` / heredoc / scratch redirection matching
   `scratch_bypass_patterns` while a canonical tool is stale/unused: emits a loud
   `TOOL-NEGLECT ALARM` advisory naming the tool, its age, and its exact CLI command
   (advisory-only so legitimate $0 exploratory probes are never deadlocked).
"""
# Gov-ID: lib:ml-diag-gate
# goal: gate live paid ML launches on sha256-verified ml-diag-receipt/2 + required canonical tools and warn on scratch bypasses of stale canonical tools
# verifier: scripts/hooks/test_pretool_circuit_breaker.py
# blast_radius: shared
from __future__ import annotations

import glob
import hashlib
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cli_breaker_lib import (
    _parse_segment_cli,
    _split_segments,
    _unwrap_prefixes,
    resolve_git_head_sha,
    resolve_project_slug,
    unquote_json_str,
)
from data_audit_lib import (
    VALID_REGIME_TAGS,
    audit_data_confounders_split,
)

SCHEMA_VERSION = "ml-diag-receipt/2"
LEGACY_SCHEMA_VERSION = "ml-diag-receipt/1"
RECEIPT_PREFIX = "diag-receipt-"
RECEIPT_SUFFIX = ".json"
CANONICAL_MANIFEST_RELPATHS: tuple[str, ...] = (
    "tools/canonical_tools.json",
    ".claude/canonical-tools.json",
)
MAX_RECEIPT_AGE_S = 48 * 3600
MAX_FUTURE_SKEW_S = 300
MAX_CHEAP_SMOKE_DOLLARS = 0.50
DATA_AUDIT_REQUIRED_DOLLARS = 2.00
MAX_RECEIPT_BYTES = 4 * 1024 * 1024
MAX_RECEIPT_CANDIDATES = 20
MAX_EVIDENCE_ENTRIES = 8
MAX_EVIDENCE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_EVIDENCE_BYTES = 32 * 1024 * 1024
MAX_FRONTIER_REFS = 64
MAX_FORMATTED_ERRORS = 12
MAX_MANIFEST_PATTERNS = 32
MAX_PATTERN_LEN = 256
MAX_SNIPPET_CHARS = 65_536
DEFAULT_TOOL_MAX_AGE_HOURS = 48.0
MIN_HYPOTHESIS_LEN = 8

REQUIRED_EVIDENCE_KEYS: tuple[str, ...] = ("diagnose_report", "eval_report")
REQUIRED_PREREG_KEYS: tuple[str, ...] = ("hypothesis", "min_delta", "kill_threshold")

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_CONFIG_HASH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+")
_PLACEHOLDER_RE = re.compile(
    r"^(?:none|n/?a|tbd|todo|null|nil|skip|unknown|yes|true|false|ok|done|checked|-+|\.+)$",
    re.IGNORECASE,
)
_ARXIV_REF_RE = re.compile(
    r"^(?:arXiv:)?(?:\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)$",
    re.IGNORECASE,
)
_DOI_REF_RE = re.compile(r"^doi:10\.\d{4,9}/\S+$", re.IGNORECASE)
_URL_REF_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
_NAMED_MEMO_REF_RE = re.compile(
    r"^(?:memo|frontier|finding|findings|paper|ref):[A-Za-z0-9][A-Za-z0-9._:/-]{2,}$",
    re.IGNORECASE,
)
_EXPLICIT_PATH_PREFIXES = ("/", "~/", "./", "../")
_REL_MEMO_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+\.(?:md|json|txt|pdf)$", re.IGNORECASE)

_PY_VALUE_FLAGS = frozenset({"-W", "-X"})
_PY_HEREDOC_RE = re.compile(r"\bpython(?:\d+(?:\.\d+)*)?\b[^\n;|&]*<<", re.IGNORECASE)
_SCRATCH_REDIR_RE = re.compile(
    r"(?:>>?|\btee\b(?:\s+-a)?)\s*['\"]?[^\s'\"]*scratch[^\s'\"]*\.py\b",
    re.IGNORECASE,
)

# Verified empirically against `modal run --help` (Modal 1.6.4).
_MODAL_GLOBAL_VALUE_FLAGS = frozenset({"-e", "--env", "--profile"})
_MODAL_RUN_VALUE_FLAGS = frozenset({"-n", "--name", "-w", "--write-result", "-e", "--env", "--profile"})
_MODAL_RUN_BOOL_FLAGS = frozenset({"-q", "--quiet", "-d", "--detach", "-i", "--interactive", "--timestamps"})

_NON_TRAIN_TOKENS = frozenset(
    {
        "eval",
        "evaluate",
        "evaluator",
        "diagnose",
        "diagnostic",
        "diagnostics",
        "diag",
        "referee",
        "grade",
        "grader",
        "grading",
        "bench",
        "benchmark",
        "probe",
        "probes",
        "autopsy",
        "inspect",
        "audit",
        "smoke",
        "rehearse",
        "export",
        "download",
        "upload",
        "sync",
        "verify",
        "check",
        "test",
        "tests",
        "lint",
        "report",
        "reports",
        "summary",
        "analyze",
        "analysis",
        "plot",
        "viewer",
        "replay",
        "convert",
    }
)

_TRAIN_TOKENS = frozenset(
    {
        "train",
        "trainer",
        "training",
        "ppo",
        "sft",
        "grpo",
        "dpo",
        "rlhf",
        "finetune",
        "pretrain",
        "selfplay",
        "dagger",
        "distill",
    }
)

_TRAIN_PAIRS: tuple[frozenset[str], ...] = (
    frozenset({"fine", "tune"}),
    frozenset({"self", "play"}),
    frozenset({"bc", "founder"}),
    frozenset({"bc", "train"}),
    frozenset({"modal", "bc"}),
    frozenset({"modal", "rl"}),
    frozenset({"rl", "train"}),
)

_ALWAYS_FREE_FLAGS = frozenset({"--dry-run", "--dry_run", "--eval-only", "--eval_only"})
_SMOKE_BYPASS_FLAGS = frozenset(
    {
        "--smoke",
        "--smoke-test",
        "--smoke_test",
        "--allow-unverified-smoke",
        "--allow_unverified_smoke",
    }
)
_DOLLAR_CAP_FLAGS = frozenset(
    {"--max-dollars", "--max_dollars", "--max-cost", "--max_cost", "--max-budget", "--max_budget"}
)
_CONFIG_SELECTOR_FLAGS = frozenset({"--config-hash", "--config_hash", "--run-id", "--run_id"})
_RECEIPT_SELECTOR_FLAGS = frozenset({"--diag-receipt", "--diag_receipt"})
_TRUTHY_FLAG_VALS = frozenset({"1", "true", "yes", "on"})


# ── Helpers: hashing, paths, target classification ────────────────────────────


def sha256_file(path: Path) -> str:
    """Return lowercase 64-char hex SHA-256 digest of `path`."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def receipt_filename(git_sha: str, config_hash: str) -> str:
    """Return canonical collision-free receipt filename `diag-receipt-<sha>-<cfg>.json`."""
    sha_clean = re.sub(r"[^0-9a-fA-F]", "", git_sha)[:12] or "unknown"
    cfg_clean = re.sub(r"[^A-Za-z0-9._-]", "", config_hash)[:64] or "default"
    return f"{RECEIPT_PREFIX}{sha_clean}-{cfg_clean}{RECEIPT_SUFFIX}"


def receipt_path_for(project: str, git_sha: str, config_hash: str, *, cache_dir: Path | None = None) -> Path:
    """Return canonical keyed receipt path `~/.cache/<project>/diag-receipt-<sha>-<cfg>.json`."""
    base = (
        cache_dir
        if cache_dir is not None
        else Path(os.environ.get("ML_DIAG_CACHE_DIR", str(Path.home() / ".cache"))).expanduser()
    )
    return base / project / receipt_filename(git_sha, config_hash)


def _ident_tokens(text: str) -> list[str]:
    """Split an identifier/stem into lowercase alphanumeric tokens."""
    toks: list[str] = []
    for part in re.split(r"[^A-Za-z0-9]+", text):
        if not part:
            continue
        sub = _CAMEL_RE.findall(part)
        toks.extend(s.lower() for s in (sub or [part]))
    return toks


def _matches_train(toks: list[str]) -> bool:
    tok_set = set(toks)
    if tok_set & _TRAIN_TOKENS:
        return True
    return any(pair <= tok_set for pair in _TRAIN_PAIRS)


def is_training_modal_target(func_ref: str, *, is_module: bool = False) -> bool:
    """Return True iff `modal run` target `func_ref` names an ML training script/entrypoint."""
    if not func_ref or func_ref == "-":
        return False
    if "::" in func_ref:
        target_raw, entrypoint = func_ref.split("::", 1)
    else:
        target_raw, entrypoint = func_ref, ""

    if is_module or (not target_raw.endswith(".py") and "/" not in target_raw and "." in target_raw):
        leaf = target_raw.rsplit(".", 1)[-1]
    else:
        leaf = Path(target_raw).stem

    ep_leaf = entrypoint.rsplit(".", 1)[-1] if entrypoint else ""
    ep_toks = _ident_tokens(ep_leaf) if ep_leaf else []
    leaf_toks = _ident_tokens(leaf)

    # Explicit non-training entrypoint (e.g. `modal_ppo.py::eval_panel`) always allowed.
    if ep_toks:
        if (ep_toks[0] in _NON_TRAIN_TOKENS or (set(ep_toks) & _NON_TRAIN_TOKENS)) and not _matches_train(ep_toks):
            return False
        if _matches_train(ep_toks):
            return True

    if not leaf_toks:
        return False
    # Leading or trailing non-training verb/noun (`eval_ppo.py`, `ppo_eval.py`, `distill_report.py`) always allowed.
    if leaf_toks[0] in _NON_TRAIN_TOKENS or leaf_toks[-1] in _NON_TRAIN_TOKENS:
        return False
    return _matches_train(leaf_toks)


def _has_help_flag(args: list[str]) -> bool:
    for tok in args:
        if tok == "--":
            break
        if tok in ("-h", "--help"):
            return True
    return False


def _parse_modal_run_segment(seg: list[str]) -> tuple[str, bool, list[str]] | None:
    """If `seg` executes `modal run <func_ref> [args...]`, return `(func_ref, is_module, script_args)`."""
    parsed = _parse_segment_cli(seg)
    if parsed is None or parsed[0] != "modal":
        return None
    args = parsed[1]

    i = 0
    n = len(args)
    while i < n and args[i].startswith("-"):
        tok = args[i]
        if tok in ("-h", "--help"):
            return None
        if "=" in tok:
            i += 1
        elif tok in _MODAL_GLOBAL_VALUE_FLAGS and i + 1 < n:
            i += 2
        else:
            i += 1

    if i >= n or args[i] != "run":
        return None

    run_args = args[i + 1 :]
    if _has_help_flag(run_args):
        return None

    is_module = False
    j = 0
    rn = len(run_args)
    while j < rn:
        tok = run_args[j]
        if tok == "--":
            j += 1
            break
        if tok == "-m":
            is_module = True
            j += 1
            continue
        if tok in _MODAL_RUN_BOOL_FLAGS:
            j += 1
            continue
        if tok in _MODAL_RUN_VALUE_FLAGS:
            j += 2
            continue
        if tok.startswith("-") and tok != "-":
            j += 1
            continue
        break

    if j >= rn:
        return None
    func_ref = run_args[j]
    if not func_ref or func_ref == "-":
        return None
    script_args = run_args[j + 1 :]
    if _has_help_flag(script_args):
        return None
    return func_ref, is_module, script_args


def _parse_dollar_float(raw: str) -> float | None:
    # Reject shell variables/expansions (`$1`, `$CAP`, `${CAP}`) instead of stripping `$` into a literal float.
    s = raw.strip()
    if not s or "$" in s:
        return None
    try:
        val = float(s)
    except (ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def extract_dollar_cap_state(script_args: list[str]) -> tuple[float | None, str]:
    """Inspect `--max-dollars`/`--max-cost`/`--max-budget` flags (last flag wins).

    Returns `(cap, status)` where `status` is:
      - `"absent"`: no dollar-cap flag appeared
      - `"parsed"`: last cap flag parsed to a finite float
      - `"unparseable"`: last cap flag was non-numeric/non-finite/shell-var (e.g. `$CAP`, `inf`)
    """
    cap: float | None = None
    status = "absent"
    i = 0
    n = len(script_args)
    while i < n:
        tok = script_args[i]
        low = tok.lower()
        if "=" in low:
            flag, rhs = tok.split("=", 1)
            if flag.lower() in _DOLLAR_CAP_FLAGS:
                parsed = _parse_dollar_float(rhs)
                if parsed is not None:
                    cap = parsed
                    status = "parsed"
                else:
                    cap = None
                    status = "unparseable"
            i += 1
            continue
        if low in _DOLLAR_CAP_FLAGS:
            if i + 1 < n:
                parsed = _parse_dollar_float(script_args[i + 1])
                if parsed is not None:
                    cap = parsed
                    status = "parsed"
                else:
                    cap = None
                    status = "unparseable"
                i += 2
            else:
                cap = None
                status = "unparseable"
                i += 1
            continue
        i += 1
    return cap, status


def extract_dollar_cap(script_args: list[str]) -> float | None:
    """Return the last finite dollar cap when parsed cleanly, else None."""
    cap, status = extract_dollar_cap_state(script_args)
    return cap if status == "parsed" else None


def _exceeds_dollar_threshold(cap: float | None, cap_status: str, threshold: float) -> bool:
    """True when cap is > threshold, omitted, zero/default, or an unparseable shell var (fail-closed)."""
    if cap_status != "parsed":
        return True
    if cap is None or cap <= 0.0:
        return True
    return cap > threshold


def has_cheap_or_dry_bypass(script_args: list[str]) -> bool:
    """Return True if `script_args` is `--dry-run`, `--eval-only`, `0 < --max-dollars <= 0.50`,
    or `--allow-unverified-smoke` / `--smoke` (unless an explicit `--max-dollars` outside `(0, 0.50]`
    or an unparseable cap like `$CAP`/`inf` is also passed).

    Strictly requires `0.0 < cap` because trainers like `modal_ppo.py` treat `0` as falsy (`max_dollars or 1.50`).
    """
    has_smoke = False
    for tok in script_args:
        low = tok.lower()
        if low in _ALWAYS_FREE_FLAGS:
            return True
        if low in _SMOKE_BYPASS_FLAGS:
            has_smoke = True
            continue
        if "=" in low:
            flag, val = low.split("=", 1)
            if flag in _ALWAYS_FREE_FLAGS and val in _TRUTHY_FLAG_VALS:
                return True
            if flag in _SMOKE_BYPASS_FLAGS and val in _TRUTHY_FLAG_VALS:
                has_smoke = True

    last_dollar_cap, cap_status = extract_dollar_cap_state(script_args)
    if cap_status == "unparseable":
        return False
    if cap_status == "parsed" and last_dollar_cap is not None:
        return 0.0 < last_dollar_cap <= MAX_CHEAP_SMOKE_DOLLARS
    return has_smoke


def _extract_script_flag_value(script_args: list[str], flags: frozenset[str]) -> str:
    val = ""
    i = 0
    n = len(script_args)
    while i < n:
        tok = script_args[i]
        low = tok.lower()
        if "=" in low:
            flag, rhs = tok.split("=", 1)
            if flag.lower() in flags:
                val = rhs.strip()
            i += 1
            continue
        if low in flags and i + 1 < n:
            val = script_args[i + 1].strip()
            i += 2
            continue
        i += 1
    return val


def _apply_cd(seg: list[str], cwd: str) -> str:
    """Track simple `cd <dir>` prefixes in shell chains so receipt/manifest lookup sees the target repo."""
    if not seg or seg[0] != "cd":
        return cwd
    idx = 1
    while idx < len(seg) and seg[idx] in ("-L", "-P", "--"):
        idx += 1
    if idx >= len(seg):
        return cwd
    target = seg[idx]
    if not target or target == "-" or any(ch in target for ch in ("$", "`", "*", "?")):
        return cwd
    try:
        p = Path(target).expanduser()
    except RuntimeError:
        return cwd
    if p.is_absolute():
        return str(p)
    return str((Path(cwd) / p).resolve()) if cwd else str(p)


def _find_repo_root(path_str: str) -> Path | None:
    if not path_str:
        return None
    try:
        cur = Path(path_str).expanduser()
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        cur = cur.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if cur.is_file():
        cur = cur.parent
    for cand in (cur, *cur.parents):
        if (cand / ".git").exists():
            return cand
    return None


def _resolve_effective_repo_cwd(cwd: str, *, func_ref: str = "", workspace_cwd: str = "") -> str:
    """Resolve the best repo directory even when invoked from a non-repo brain scratch dir."""
    if cwd and _find_repo_root(cwd) is not None:
        return cwd
    if func_ref:
        raw_target = func_ref.split("::", 1)[0]
        if raw_target.startswith(("/", "~/")):
            ref_root = _find_repo_root(raw_target)
            if ref_root is not None:
                return str(ref_root)
    if workspace_cwd:
        ws_root = _find_repo_root(workspace_cwd)
        if ws_root is not None:
            return str(ws_root)
        if not cwd:
            return workspace_cwd
    return cwd


def _candidate_receipt_dirs(cwd: str) -> tuple[str, list[Path]]:
    proj = resolve_project_slug(cwd)
    cache_root = Path(os.environ.get("ML_DIAG_CACHE_DIR", str(Path.home() / ".cache"))).expanduser()
    dirs: list[Path] = [cache_root / proj]

    roots: list[Path] = []
    repo_root = _find_repo_root(cwd)
    if repo_root is not None:
        roots.append(repo_root)
    if cwd:
        try:
            cwd_p = Path(cwd).resolve()
            if cwd_p not in roots:
                roots.append(cwd_p)
        except OSError:
            pass
    for root in roots:
        for rel in (Path(".claude") / "cache", Path(".cache")):
            d = root / rel
            if d not in dirs:
                dirs.append(d)
    return proj, dirs


def _selector_matches(selector: str, *, filename: str = "", parsed: dict[str, Any] | None = None) -> bool:
    """True when receipt `filename` or JSON `config_hash`/`run_id` matches `selector`."""
    sel_clean = re.sub(r"[^A-Za-z0-9._-]", "", selector).lower()
    if not sel_clean:
        return True
    if isinstance(parsed, dict):
        for key in ("config_hash", "run_id"):
            val = parsed.get(key)
            if isinstance(val, str):
                v_clean = re.sub(r"[^A-Za-z0-9._-]", "", val).lower()
                if v_clean and v_clean == sel_clean:
                    return True
        # When JSON explicitly specifies config_hash (or run_id) and neither equals selector, do not accept mismatch.
        if isinstance(parsed.get("config_hash"), str) and parsed["config_hash"].strip():
            return False
    if filename:
        stem = filename.lower().removeprefix(RECEIPT_PREFIX).removesuffix(RECEIPT_SUFFIX)
        # Match `<sha>-<cfg>` suffix cleanly.
        if "-" in stem and stem.split("-", 1)[1] == sel_clean:
            return True
    return False


def candidate_receipt_files(
    cwd: str,
    *,
    preferred_config: str = "",
    explicit_path: str = "",
) -> tuple[str, list[Path]]:
    """Return `(project_slug, existing_receipt_files)` ordered best-match / newest first."""
    proj = resolve_project_slug(cwd)
    direct = explicit_path.strip() or os.environ.get("ML_DIAG_RECEIPT_PATH", "").strip()
    if direct:
        p = Path(direct).expanduser()
        try:
            return proj, ([p] if p.is_file() else [])
        except OSError:
            return proj, []

    _, dirs = _candidate_receipt_dirs(cwd)
    found: list[tuple[int, float, Path]] = []
    seen: set[Path] = set()
    cfg_clean = re.sub(r"[^A-Za-z0-9._-]", "", preferred_config).lower()

    for d in dirs:
        try:
            if not d.is_dir():
                continue
            with os.scandir(d) as it:
                for entry in it:
                    name = entry.name
                    if not (name.startswith(RECEIPT_PREFIX) and name.endswith(RECEIPT_SUFFIX)):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        p = Path(entry.path)
                        if p in seen:
                            continue
                        seen.add(p)
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    bonus = 1 if (cfg_clean and _selector_matches(cfg_clean, filename=name)) else 0
                    found.append((bonus, mtime, p))
        except OSError:
            continue

    found.sort(key=lambda item: (item[0], item[1], str(item[2])), reverse=True)
    return proj, [item[2] for item in found]


# ── Part 1: `ml-diag-receipt/2` cryptographic validation ──────────────────────


def _scan_non_finite(obj: Any, path: str, errors: list[str], *, _depth: int = 0) -> None:
    if _depth > 64:
        errors.append(f"JSON exceeds max nesting depth at '{path}'")
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            errors.append(f"non-finite numeric value ({obj}) at '{path}'")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _scan_non_finite(v, f"{path}.{k}" if path else str(k), errors, _depth=_depth + 1)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_non_finite(item, f"{path}[{idx}]", errors, _depth=_depth + 1)


def _scan_null_metrics(obj: Any, path: str, errors: list[str], *, _depth: int = 0) -> None:
    if _depth > 64:
        errors.append(f"metrics exceeds max nesting depth at '{path}'")
        return
    if obj is None:
        errors.append(f"null machine metric at '{path}'")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _scan_null_metrics(v, f"{path}.{k}", errors, _depth=_depth + 1)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_null_metrics(item, f"{path}[{idx}]", errors, _depth=_depth + 1)


def _resolve_existing_file(raw_path: str, *, base_dir: Path | None, receipt_path: Path | None) -> Path | None:
    try:
        p = Path(raw_path).expanduser()
    except RuntimeError:
        return None
    candidates: list[Path] = []
    if p.is_absolute():
        candidates.append(p)
    else:
        if base_dir is not None:
            candidates.append(base_dir / p)
        if receipt_path is not None:
            rp = receipt_path.parent / p
            if rp not in candidates:
                candidates.append(rp)
        candidates.append(p)
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _validate_evidence_entry(
    key: str,
    entry: Any,
    *,
    require_json_dict: bool,
    base_dir: Path | None,
    receipt_path: Path | None,
    budget_state: list[int],
    errors: list[str],
) -> str | None:
    """Validate one evidence entry; return its canonical realpath if valid, else None."""
    if not isinstance(entry, dict):
        errors.append(f"evidence.{key} must be a JSON object with {{'path', 'sha256'}}")
        return None

    raw_path = entry.get("path")
    claimed = entry.get("sha256")

    path_ok = isinstance(raw_path, str) and bool(raw_path.strip())
    sha_ok = isinstance(claimed, str) and bool(_SHA256_RE.match(claimed.strip()))
    if not path_ok:
        errors.append(f"evidence.{key}.path must be a non-empty file path")
    if not sha_ok:
        errors.append(f"evidence.{key}.sha256 must be a 64-char hex SHA-256 digest")
    if not (path_ok and sha_ok):
        return None

    assert isinstance(raw_path, str) and isinstance(claimed, str)
    resolved = _resolve_existing_file(raw_path.strip(), base_dir=base_dir, receipt_path=receipt_path)
    if resolved is None:
        errors.append(f"evidence.{key}.path does not exist on disk ({raw_path.strip()})")
        return None

    try:
        size = resolved.stat().st_size
    except OSError as exc:
        errors.append(f"evidence.{key}.path unreadable ({raw_path.strip()}: {exc})")
        return None

    if size <= 0:
        errors.append(f"evidence.{key}.path is empty ({raw_path.strip()})")
        return None
    if size > MAX_EVIDENCE_BYTES:
        errors.append(f"evidence.{key}.path exceeds {MAX_EVIDENCE_BYTES // (1024 * 1024)} MiB size limit")
        return None
    if budget_state[0] + size > MAX_TOTAL_EVIDENCE_BYTES:
        errors.append(
            f"evidence total size exceeds {MAX_TOTAL_EVIDENCE_BYTES // (1024 * 1024)} MiB verification budget"
        )
        return None
    budget_state[0] += size

    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        errors.append(f"evidence.{key}.path read failed ({raw_path.strip()}: {exc})")
        return None

    actual = hashlib.sha256(raw_bytes).hexdigest()
    if actual.lower() != claimed.strip().lower():
        errors.append(
            f"evidence.{key}.sha256 mismatch for {raw_path.strip()} "
            f"(claimed {claimed.strip()[:12]}..., actual {actual[:12]}...)"
        )
        return None

    if require_json_dict:
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            errors.append(
                f"evidence.{key}.path must be a structured JSON report object, not arbitrary text ({raw_path.strip()})"
            )
            return None
        if not isinstance(parsed, dict) or not parsed:
            errors.append(f"evidence.{key}.path must parse to a non-empty JSON object ({raw_path.strip()})")
            return None

    return os.path.realpath(str(resolved))


def _validate_prereg_value(field: str, val: Any, *, min_str_len: int, errors: list[str]) -> None:
    if isinstance(val, bool) or val is None:
        errors.append(f"prereg.{field} must be a non-empty value (got {val!r})")
        return
    if isinstance(val, (int, float)):
        if not math.isfinite(val):
            errors.append(f"prereg.{field} must be finite")
        if min_str_len >= MIN_HYPOTHESIS_LEN:
            errors.append(f"prereg.{field} must be a descriptive string (>={min_str_len} chars)")
        return
    if isinstance(val, str):
        s = val.strip()
        if len(s) < min_str_len or _PLACEHOLDER_RE.match(s):
            errors.append(f"prereg.{field} must be non-empty and non-placeholder (got {val!r})")
        return
    errors.append(f"prereg.{field} must be a non-empty string or number")


def _validate_frontier_ref(
    raw: Any,
    idx: int,
    *,
    base_dir: Path | None,
    receipt_path: Path | None,
    errors: list[str],
) -> bool:
    if raw is None or not isinstance(raw, str):
        errors.append(f"frontier_refs[{idx}] must be a non-empty string")
        return False
    ref = raw.strip()
    if not ref or _PLACEHOLDER_RE.match(ref):
        errors.append(f"frontier_refs[{idx}] is empty or placeholder ({raw!r})")
        return False

    if (
        _ARXIV_REF_RE.match(ref)
        or _DOI_REF_RE.match(ref)
        or _URL_REF_RE.match(ref)
        or _NAMED_MEMO_REF_RE.match(ref)
    ):
        return True

    if ref.startswith(_EXPLICIT_PATH_PREFIXES) or _REL_MEMO_PATH_RE.match(ref):
        resolved = _resolve_existing_file(ref, base_dir=base_dir, receipt_path=receipt_path)
        if resolved is None:
            errors.append(f"frontier_refs[{idx}] memo path does not exist ({ref})")
            return False
        try:
            if resolved.stat().st_size <= 0:
                errors.append(f"frontier_refs[{idx}] memo file is empty ({ref})")
                return False
        except OSError:
            errors.append(f"frontier_refs[{idx}] memo file unreadable ({ref})")
            return False
        return True

    errors.append(
        f"frontier_refs[{idx}] must be an arXiv ID, DOI, URL, memo:/frontier: ref, or existing memo path (got {raw!r})"
    )
    return False


def validate_receipt(
    data: dict[str, Any],
    *,
    now: float | None = None,
    base_dir: Path | None = None,
    receipt_path: Path | None = None,
    expected_git_sha: str | None = None,
    expected_config: str | None = None,
    require_data_audit: bool = False,
) -> list[str]:
    """Validate a parsed `ml-diag-receipt/2` dict; return list of failure reasons (empty = valid)."""
    now_ts = time.time() if now is None else now
    errors: list[str] = []

    # Reject any NaN / ±Inf anywhere in the machine receipt.
    _scan_non_finite(data, "", errors)

    # 1. schema_version (strict v2 — self-attested v1 booleans retired per Fable #105)
    sv = data.get("schema_version")
    if sv == LEGACY_SCHEMA_VERSION:
        errors.append(
            f"schema_version '{LEGACY_SCHEMA_VERSION}' (self-attested booleans) is retired; "
            f"upgrade to '{SCHEMA_VERSION}' with verified evidence sha256 digests + prereg + frontier_refs"
        )
    elif sv != SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCHEMA_VERSION}' (got {sv!r})")

    # 2. git_sha (+ HEAD match when repo HEAD is resolvable) + config_hash (+ selector match)
    git_sha = data.get("git_sha")
    if not isinstance(git_sha, str) or not _GIT_SHA_RE.match(git_sha.strip()):
        errors.append("git_sha must be a 7-40 char hex string")
    elif expected_git_sha:
        sha_low = git_sha.strip().lower()
        head_low = expected_git_sha.strip().lower()
        if not head_low.startswith(sha_low):
            errors.append(f"git_sha ({git_sha.strip()}) does not match repo HEAD ({head_low[:12]})")

    config_hash = data.get("config_hash")
    if not isinstance(config_hash, str) or not _CONFIG_HASH_RE.match(config_hash.strip()):
        errors.append("config_hash must be a 4-64 char hex/slug identifier")
    elif expected_config and not _selector_matches(
        expected_config,
        filename=receipt_path.name if receipt_path is not None else "",
        parsed=data,
    ):
        errors.append(
            f"config_hash ({config_hash.strip()}) does not match launch selector '{expected_config}'"
        )

    # 3. created_utc (<48h fresh, UTC/tz-aware, not future-dated)
    created_raw = data.get("created_utc")
    if not isinstance(created_raw, str) or not created_raw.strip():
        errors.append("created_utc must be an ISO-8601 UTC timestamp string")
    else:
        iso = created_raw.strip()
        if iso.endswith(("Z", "z")):
            iso = iso[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                errors.append("created_utc must include UTC timezone ('Z' or '+00:00')")
            else:
                age_s = now_ts - dt.astimezone(timezone.utc).timestamp()  # noqa: UP017 — Python 3.9 compat
                if age_s > MAX_RECEIPT_AGE_S:
                    errors.append(f"stale receipt: created_utc is {age_s / 3600:.1f}h old (limit 48h)")
                elif age_s < -MAX_FUTURE_SKEW_S:
                    errors.append(f"created_utc is {-age_s:.0f}s in the future")
        except ValueError:
            errors.append(f"created_utc is not valid ISO-8601 ({created_raw!r})")

    # 4. Cryptographically verified distinct structured artifact evidence
    evidence = data.get("evidence")
    if not isinstance(evidence, dict):
        errors.append("evidence must be a JSON object containing 'diagnose_report' and 'eval_report'")
    else:
        if len(evidence) > MAX_EVIDENCE_ENTRIES:
            errors.append(f"evidence has {len(evidence)} entries (limit {MAX_EVIDENCE_ENTRIES})")
        else:
            budget_state = [0]
            realpaths: dict[str, str] = {}
            checked_keys: set[str] = set()
            for req_key in REQUIRED_EVIDENCE_KEYS:
                checked_keys.add(req_key)
                if req_key not in evidence:
                    errors.append(f"evidence.{req_key} is required ({{'path', 'sha256'}})")
                else:
                    rp = _validate_evidence_entry(
                        req_key,
                        evidence[req_key],
                        require_json_dict=True,
                        base_dir=base_dir,
                        receipt_path=receipt_path,
                        budget_state=budget_state,
                        errors=errors,
                    )
                    if rp is not None:
                        realpaths[req_key] = rp

            if (
                "diagnose_report" in realpaths
                and "eval_report" in realpaths
                and realpaths["diagnose_report"] == realpaths["eval_report"]
            ):
                errors.append("evidence.diagnose_report and evidence.eval_report must be distinct files")

            # Also verify any additional file-digest entries placed under evidence (e.g. tactical_mri_report).
            for extra_key, extra_val in evidence.items():
                if extra_key in checked_keys or extra_key == "prereg":
                    continue
                if isinstance(extra_val, dict) and ("path" in extra_val or "sha256" in extra_val):
                    _validate_evidence_entry(
                        extra_key,
                        extra_val,
                        require_json_dict=False,
                        base_dir=base_dir,
                        receipt_path=receipt_path,
                        budget_state=budget_state,
                        errors=errors,
                    )

    # 5. Preregistration (hypothesis, min_delta, kill_threshold)
    prereg = data.get("prereg")
    if prereg is None and isinstance(evidence, dict) and isinstance(evidence.get("prereg"), dict):
        prereg = evidence["prereg"]
    if not isinstance(prereg, dict):
        errors.append("prereg must be a JSON object with 'hypothesis', 'min_delta', and 'kill_threshold'")
    else:
        _validate_prereg_value("hypothesis", prereg.get("hypothesis"), min_str_len=MIN_HYPOTHESIS_LEN, errors=errors)
        _validate_prereg_value("min_delta", prereg.get("min_delta"), min_str_len=1, errors=errors)
        _validate_prereg_value("kill_threshold", prereg.get("kill_threshold"), min_str_len=1, errors=errors)

    # 6. Verified non-empty frontier_refs (arXiv IDs, DOIs, URLs, named refs, or existing memo files)
    refs = data.get("frontier_refs")
    if not isinstance(refs, list) or not refs:
        errors.append("frontier_refs must be a non-empty list of verified arXiv/memo refs")
    elif len(refs) > MAX_FRONTIER_REFS:
        errors.append(f"frontier_refs has {len(refs)} entries (limit {MAX_FRONTIER_REFS})")
    else:
        for idx, item in enumerate(refs):
            _validate_frontier_ref(item, idx, base_dir=base_dir, receipt_path=receipt_path, errors=errors)

    # 7. Optional structured fields (when present, must be valid and non-null)
    if "eval_roots_valid" in data and data["eval_roots_valid"] is not True:
        errors.append(f"eval_roots_valid must be true when present (got {data['eval_roots_valid']!r})")

    if "metrics" in data:
        metrics = data["metrics"]
        if not isinstance(metrics, dict):
            errors.append("metrics must be a JSON object")
        else:
            _scan_null_metrics(metrics, "metrics", errors)

    if "artifacts" in data and not isinstance(data["artifacts"], list):
        errors.append("artifacts must be a JSON list")

    # 8. Data-vs-compute confounder audit: strictly validated whenever present (require_complete=True);
    # required outright when repo manifest opts into `require_data_audit_above_dollars`.
    if "data_audit" in data:
        if data["data_audit"] is None:
            errors.append("data_audit: DATA_AUDIT_EMPTY: data_audit cannot be null")
        else:
            da_errors, _ = audit_data_confounders_split(data["data_audit"], require_complete=True)
            errors.extend(f"data_audit: {msg}" for msg in da_errors)
    elif require_data_audit:
        errors.append(
            f"data_audit is required for paid runs > ${DATA_AUDIT_REQUIRED_DOLLARS:.2f} "
            "(run ml-ladder/scripts/preflight_check.py --check-data-confounders <audit.json> --require-complete "
            "and embed clean data_audit in receipt)"
        )

    return errors


# ── Part 2: Canonical-Tool Neglect & Scratch-Bypass Detector ──────────────────


def find_canonical_tools_manifest(
    cwd: str, *, file_path: str = "", workspace_cwd: str = ""
) -> tuple[Path, Path] | None:
    """Return `(manifest_path, base_root)` if the repo declares canonical tools, else None."""
    roots: list[Path] = []
    for raw in (file_path, cwd, workspace_cwd):
        if not raw:
            continue
        rr = _find_repo_root(raw)
        if rr is not None and rr not in roots:
            roots.append(rr)
    for raw in (cwd, workspace_cwd):
        if not raw:
            continue
        try:
            cp = Path(raw).expanduser().resolve()
            if cp.is_file():
                cp = cp.parent
            if cp not in roots:
                roots.append(cp)
        except OSError:
            continue

    for root in roots:
        for rel in CANONICAL_MANIFEST_RELPATHS:
            cand = root / rel
            try:
                if cand.is_file():
                    return cand, root
            except OSError:
                continue
    return None


def _load_canonical_manifest(manifest_path: Path) -> dict[str, Any] | None:
    """Parse canonical-tools manifest JSON; fail-open (return None) on any IO/JSON/shape error."""
    try:
        if manifest_path.stat().st_size > MAX_RECEIPT_BYTES:
            return None
        raw = manifest_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _format_age(age_s: float | None) -> str:
    if age_s is None:
        return "never (no proof artifact found)"
    if age_s < 3600:
        return f"{age_s / 60:.0f}m"
    if age_s < 48 * 3600:
        return f"{age_s / 3600:.1f}h"
    return f"{age_s / 86400:.1f}d"


def _parse_max_age_hours(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return DEFAULT_TOOL_MAX_AGE_HOURS
    try:
        val = float(raw)
    except (ValueError, OverflowError):
        return DEFAULT_TOOL_MAX_AGE_HOURS
    return val if (math.isfinite(val) and val > 0.0) else DEFAULT_TOOL_MAX_AGE_HOURS


def _has_nested_quantifier(pattern: str) -> bool:
    """Static ReDoS guard: True if `pattern` repeats a group that itself contains a quantifier."""
    stack: list[bool] = []
    in_class = False
    i = 0
    n = len(pattern)
    last_group_had_quant = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            last_group_had_quant = False
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            last_group_had_quant = False
            i += 1
            continue
        if ch == "(":
            stack.append(False)
            last_group_had_quant = False
            i += 1
            continue
        if ch == ")":
            last_group_had_quant = stack.pop() if stack else False
            if last_group_had_quant and stack:
                stack[-1] = True
            i += 1
            continue
        is_quant = ch in ("*", "+") or (ch == "{" and re.match(r"\{\d+(?:,\d*)?\}", pattern[i:]) is not None)
        if is_quant:
            if last_group_had_quant:
                return True
            if stack:
                stack[-1] = True
            last_group_had_quant = False
            if ch == "{":
                m = re.match(r"\{\d+(?:,\d*)?\}", pattern[i:])
                i += len(m.group(0)) if m else 1
            else:
                i += 1
            continue
        last_group_had_quant = False
        i += 1
    return False


def _check_proof_globs_freshness(
    proof_globs: list[str],
    *,
    max_age_hours: float,
    base_root: Path,
    now_ts: float,
) -> tuple[bool, float | None]:
    """Return `(is_fresh, newest_age_s)` across `proof_globs`; `newest_age_s is None` if never run."""
    max_age_s = max_age_hours * 3600.0
    newest_mtime: float | None = None

    for raw_glob in proof_globs:
        if not isinstance(raw_glob, str) or not raw_glob.strip():
            continue
        expanded = os.path.expanduser(raw_glob.strip())
        if not os.path.isabs(expanded):
            expanded = str(base_root / expanded)

        has_meta = any(ch in expanded for ch in ("*", "?", "["))
        if not has_meta:
            p = Path(expanded)
            try:
                if p.is_file():
                    mt = p.stat().st_mtime
                    if newest_mtime is None or mt > newest_mtime:
                        newest_mtime = mt
                    if now_ts - mt <= max_age_s:
                        return True, max(0.0, now_ts - mt)
                elif p.is_dir():
                    with os.scandir(p) as it:
                        for entry in it:
                            if entry.name.startswith("."):
                                continue
                            try:
                                mt = entry.stat().st_mtime
                            except OSError:
                                continue
                            if newest_mtime is None or mt > newest_mtime:
                                newest_mtime = mt
                            if now_ts - mt <= max_age_s:
                                return True, max(0.0, now_ts - mt)
            except OSError:
                continue
            continue

        # Fast path for `<dir>/*` (avoids sorting/regex overhead over 1k+ files in ~/.cache/frontier/text/*).
        if expanded.endswith("/*") and not any(ch in expanded[:-2] for ch in ("*", "?", "[")):
            parent = Path(expanded[:-2])
            try:
                if parent.is_dir():
                    with os.scandir(parent) as it:
                        for entry in it:
                            if entry.name.startswith("."):
                                continue
                            try:
                                mt = entry.stat().st_mtime
                            except OSError:
                                continue
                            if newest_mtime is None or mt > newest_mtime:
                                newest_mtime = mt
                            if now_ts - mt <= max_age_s:
                                return True, max(0.0, now_ts - mt)
            except OSError:
                continue
            continue

        try:
            for match in glob.iglob(expanded, recursive="**" in expanded):
                if os.path.basename(match).startswith("."):
                    continue
                try:
                    mt = os.stat(match).st_mtime
                except OSError:
                    continue
                if newest_mtime is None or mt > newest_mtime:
                    newest_mtime = mt
                if now_ts - mt <= max_age_s:
                    return True, max(0.0, now_ts - mt)
        except OSError:
            continue

    if newest_mtime is None:
        return False, None
    age_s = max(0.0, now_ts - newest_mtime)
    return age_s <= max_age_s, age_s


def _parse_manifest_tools(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    raw_tools = manifest.get("tools")
    if not isinstance(raw_tools, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        cmd = str(item.get("cmd") or "").strip()
        globs_raw = item.get("proof_globs")
        if isinstance(globs_raw, str):
            globs = [globs_raw]
        elif isinstance(globs_raw, list):
            globs = [g for g in globs_raw if isinstance(g, str) and g.strip()]
        else:
            globs = []
        if not name or not cmd or not globs:
            continue
        out.append(
            {
                "name": name,
                "cmd": cmd,
                "proof_globs": globs,
                "max_age_hours": _parse_max_age_hours(item.get("max_age_hours")),
                "required_before_paid": item.get("required_before_paid") is True,
            }
        )
    return out


def _check_required_before_paid(cwd: str, *, now_ts: float, workspace_cwd: str = "") -> list[str]:
    """Check `required_before_paid: true` canonical tools in repo manifest; fail-open if absent/corrupt."""
    found = find_canonical_tools_manifest(cwd, workspace_cwd=workspace_cwd)
    if found is None:
        return []
    manifest_path, base_root = found
    manifest = _load_canonical_manifest(manifest_path)
    if manifest is None:
        return []
    problems: list[str] = []
    for tool in _parse_manifest_tools(manifest):
        if not tool["required_before_paid"]:
            continue
        fresh, age_s = _check_proof_globs_freshness(
            tool["proof_globs"],
            max_age_hours=tool["max_age_hours"],
            base_root=base_root,
            now_ts=now_ts,
        )
        if not fresh:
            problems.append(
                f"required canonical tool `{tool['name']}` is stale "
                f"(last run: {_format_age(age_s)}, limit {tool['max_age_hours']:g}h) — run `{tool['cmd']}`"
            )
    return problems


def is_scratch_py_path(file_path: str) -> bool:
    """True when `file_path` targets a scratch Python script (`scratch/*.py` or `scratch*.py`)."""
    if not file_path:
        return False
    p = Path(file_path)
    if p.suffix.lower() != ".py":
        return False
    parent_parts = [part.lower() for part in p.parts[:-1]]
    return "scratch" in parent_parts or p.name.lower().startswith("scratch")


def _extract_python_c_code(tokens: list[str]) -> str | None:
    """If shell segment runs `python ... -c <code>`, return `<code>`, else None."""
    i = _unwrap_prefixes(tokens)
    n = len(tokens)
    if i >= n:
        return None
    base = os.path.basename(tokens[i])
    if not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", base):
        return None
    j = i + 1
    while j < n and tokens[j].startswith("-"):
        opt = tokens[j]
        if opt == "-c":
            return tokens[j + 1] if j + 1 < n else ""
        if opt.startswith("-c") and len(opt) > 2:
            return opt[2:]
        if opt == "-m":
            return None
        j += 2 if (opt in _PY_VALUE_FLAGS and j + 1 < n) else 1
    return None


def _extract_shell_scratch_snippet(cmd: str, cwd: str) -> tuple[str, str] | None:
    """If `cmd` runs inline `python -c` / python heredoc / writes `scratch/*.py`, return `(eff_cwd, snippet)`."""
    if not cmd:
        return None
    eff_cwd = cwd
    snippets: list[str] = []
    for seg in _split_segments(cmd):
        if seg and seg[0] == "cd":
            eff_cwd = _apply_cd(seg, eff_cwd)
            continue
        code = _extract_python_c_code(seg)
        if code:
            snippets.append(code)
    if snippets:
        return eff_cwd, "\n".join(snippets)
    if _PY_HEREDOC_RE.search(cmd) or _SCRATCH_REDIR_RE.search(cmd):
        return eff_cwd, cmd
    return None


def _extract_edit_snippet(tool_name: str, tool_args: dict[str, Any]) -> str:
    if tool_name in ("write_file", "Write"):
        return unquote_json_str(tool_args.get("Content") or tool_args.get("content") or "")
    parts: list[str] = []
    for key in ("Replacement", "new_string"):
        val = tool_args.get(key)
        if isinstance(val, str) and val:
            parts.append(unquote_json_str(val))
    for list_key, item_key in (("Edits", "Replacement"), ("edits", "new_string")):
        items = tool_args.get(list_key)
        if isinstance(items, str) and items.strip():
            raw_str = unquote_json_str(items)
            try:
                decoded = json.loads(raw_str)
            except ValueError:
                parts.append(raw_str)
                continue
            items = decoded if isinstance(decoded, list) else None
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict):
                    txt = entry.get(item_key)
                    if isinstance(txt, str) and txt:
                        parts.append(unquote_json_str(txt))
    return "\n".join(parts)


def check_canonical_tool_neglect(
    tool_name: str,
    tool_args: dict[str, Any],
    *,
    cwd: str = "",
    workspace_cwd: str = "",
    now: float | None = None,
) -> str | None:
    """Return a loud `TOOL-NEGLECT ALARM` advisory when writing/running a scratch bypass of a stale canonical tool.

    Always advisory (never denies); returns None on repos without a manifest or on malformed JSON.
    """
    eff_cwd = cwd
    file_path = ""
    snippet = ""

    if tool_name in ("write_file", "edit_file", "Write", "Edit", "MultiEdit"):
        file_path = unquote_json_str(tool_args.get("Path") or tool_args.get("file_path") or "")
        if not is_scratch_py_path(file_path):
            return None
        snippet = _extract_edit_snippet(tool_name, tool_args)
    elif tool_name in ("run_command", "Bash"):
        cmd = str(tool_args.get("CommandLine") or tool_args.get("command") or "")
        extracted = _extract_shell_scratch_snippet(cmd, cwd)
        if extracted is None:
            return None
        eff_cwd, snippet = extracted
    else:
        return None

    if not snippet.strip():
        return None
    snippet = snippet[:MAX_SNIPPET_CHARS]

    found = find_canonical_tools_manifest(eff_cwd, file_path=file_path, workspace_cwd=workspace_cwd)
    if found is None:
        return None
    manifest_path, base_root = found
    manifest = _load_canonical_manifest(manifest_path)
    if manifest is None:
        return None

    tools = _parse_manifest_tools(manifest)
    if not tools:
        return None
    tools_by_name = {t["name"]: t for t in tools}

    raw_patterns = manifest.get("scratch_bypass_patterns")
    if not isinstance(raw_patterns, list) or not raw_patterns:
        return None

    matched_tool_names: list[str] = []
    matched_any = False
    for pat_item in raw_patterns[:MAX_MANIFEST_PATTERNS]:
        pat_str = ""
        target_names: list[str] = []
        if isinstance(pat_item, str):
            pat_str = pat_item
        elif isinstance(pat_item, dict):
            pat_str = str(pat_item.get("pattern") or pat_item.get("regex") or "")
            raw_targets = pat_item.get("tools")
            if isinstance(raw_targets, list):
                target_names = [str(x).strip() for x in raw_targets if isinstance(x, str) and x.strip()]
            elif isinstance(pat_item.get("tool"), str) and pat_item["tool"].strip():
                target_names = [pat_item["tool"].strip()]
        if not pat_str or len(pat_str) > MAX_PATTERN_LEN or _has_nested_quantifier(pat_str):
            continue
        try:
            rx = re.compile(pat_str)
        except re.error:
            continue
        if not rx.search(snippet):
            continue
        matched_any = True
        scoped = [n for n in target_names if n in tools_by_name]
        for name in scoped or list(tools_by_name.keys()):
            if name not in matched_tool_names:
                matched_tool_names.append(name)

    if not matched_any:
        return None

    now_ts = time.time() if now is None else now
    alarms: list[str] = []
    for name in matched_tool_names:
        tool = tools_by_name[name]
        fresh, age_s = _check_proof_globs_freshness(
            tool["proof_globs"],
            max_age_hours=tool["max_age_hours"],
            base_root=base_root,
            now_ts=now_ts,
        )
        if not fresh:
            alarms.append(
                f"TOOL-NEGLECT ALARM: Canonical tool {tool['name']} has not run in {_format_age(age_s)} "
                f"— use or fix `{tool['cmd']}` instead of writing a scratch wrapper!"
            )

    if not alarms:
        return None
    alarms.append(f"(Declared in {manifest_path}; advisory only so $0 exploratory probes are never deadlocked.)")
    return "\n".join(alarms)


# ── Part 3: Combined Pre-Spend ML Gate ────────────────────────────────────────


def _format_deny(
    project: str,
    func_ref: str,
    receipt_path: Path | None,
    receipt_problems: list[str],
    tool_problems: list[str],
) -> str:
    canonical_dir = Path.home() / ".cache" / project
    example_path = canonical_dir / "diag-receipt-<git_sha>-<config_hash>.json"
    diag_hint = (
        "uv run --project bots python3 -m arena_bots.learner.diagnose ..."
        if project == "arena"
        else "your repo's $0 mech-interp + failure-trace autopsy diagnostic"
    )
    sections: list[str] = []
    if tool_problems:
        shown_tools = tool_problems[:MAX_FORMATTED_ERRORS]
        suffix = f" (+{len(tool_problems) - MAX_FORMATTED_ERRORS} more)" if len(tool_problems) > MAX_FORMATTED_ERRORS else ""
        sections.append("Required canonical tools stale/unused: " + "; ".join(shown_tools) + suffix)
    if receipt_problems:
        where = f"({receipt_path})" if receipt_path is not None else f"(expected {example_path})"
        shown_rcpt = receipt_problems[:MAX_FORMATTED_ERRORS]
        suffix = f" (+{len(receipt_problems) - MAX_FORMATTED_ERRORS} more)" if len(receipt_problems) > MAX_FORMATTED_ERRORS else ""
        sections.append(f"Receipt {where}: " + "; ".join(shown_rcpt) + suffix)
    detail = " | ".join(sections)
    return (
        f"BLOCKED: Pre-spend ML diagnostic gate for `modal run {func_ref}` — {detail}.\n"
        f"Run $0 diagnostics + canonical tools first ({diag_hint}) and write a fresh (<48h) "
        f"`{SCHEMA_VERSION}` JSON receipt keyed by `(git_sha, config_hash)` to `{example_path}` "
        "(or `<repo>/.claude/cache/diag-receipt-<sha>-<cfg>.json`, or set `ML_DIAG_RECEIPT_PATH`) with:\n"
        '  {"schema_version": "ml-diag-receipt/2", "git_sha": "<HEAD hex>", "config_hash": "<run-id/cfg>", '
        '"created_utc": "<ISO-8601Z>", '
        '"evidence": {"diagnose_report": {"path": "...json", "sha256": "<64-hex>"}, '
        '"eval_report": {"path": "...json", "sha256": "<64-hex>"}}, '
        '"prereg": {"hypothesis": "...", "min_delta": "...", "kill_threshold": "..."}, '
        '"frontier_refs": ["arXiv:..."], "metrics": {...}}\n'
        "Unblocked without a receipt: `--dry-run`, `--eval-only`, `--allow-unverified-smoke`, "
        "`--smoke`, `0 < --max-dollars <= 0.50`, or non-training scripts (`eval`, `diagnose`, `referee`)."
    )


def _load_and_validate_candidate(
    cand: Path,
    *,
    now_ts: float,
    base_dir: Path | None,
    expected_git_sha: str | None,
    expected_config: str | None,
    require_data_audit: bool = False,
) -> tuple[bool, list[str]]:
    """Read, parse, and validate one receipt candidate. Returns `(matched_selector, errors)`."""
    try:
        size = cand.stat().st_size
    except OSError as exc:
        return True, [f"unreadable receipt file ({exc})"]
    if size > MAX_RECEIPT_BYTES:
        return True, [f"receipt exceeds {MAX_RECEIPT_BYTES // (1024 * 1024)} MiB size limit"]
    try:
        raw = cand.read_text(encoding="utf-8")
        parsed_json = json.loads(raw)
    except RecursionError:
        return True, ["corrupt receipt: JSON exceeds nesting limit"]
    except (OSError, ValueError) as exc:
        return True, [f"corrupt/unparseable receipt JSON ({exc})"]
    if not isinstance(parsed_json, dict):
        return True, ["corrupt receipt: root must be a JSON object"]

    if expected_config and not _selector_matches(expected_config, filename=cand.name, parsed=parsed_json):
        return False, [
            f"receipt config_hash ({parsed_json.get('config_hash')!r}) does not match selector '{expected_config}'"
        ]

    errors = validate_receipt(
        parsed_json,
        now=now_ts,
        base_dir=base_dir,
        receipt_path=cand,
        expected_git_sha=expected_git_sha,
        expected_config=expected_config,
        require_data_audit=require_data_audit,
    )
    return True, errors


def _manifest_data_audit_threshold(cwd: str, *, workspace_cwd: str = "") -> float | None:
    """Return optional `require_data_audit_above_dollars` float from repo canonical_tools manifest."""
    found = find_canonical_tools_manifest(cwd, workspace_cwd=workspace_cwd)
    if found is None:
        return None
    manifest = _load_canonical_manifest(found[0])
    if manifest is None:
        return None
    raw = manifest.get("require_data_audit_above_dollars")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        val = float(raw)
    except (ValueError, OverflowError):
        return None
    return val if math.isfinite(val) and val >= 0.0 else None


def check_ml_data_audit_advisory(
    cmd: str, *, cwd: str = "", workspace_cwd: str = "", now: float | None = None
) -> str | None:
    """Advisory for paid launches passing v2 receipt checks when:
      1. Receipt embeds `data_audit` with non-empty warnings (e.g. `SUBSTRATE_FIX_EXEMPT` or `SCREEN_ADVISORY`) —
         so substrate-fix and screen exemptions are ALWAYS visible, never a silent bypass; OR
      2. Launch exceeds `$2.00` (or has omitted/unparseable cap) and receipt lacks `data_audit` (when repo
         manifest has not opted into `require_data_audit_above_dollars` hard-deny).
    """
    if not cmd or "modal" not in cmd.lower():
        return None
    now_ts = time.time() if now is None else now
    eff_cwd = cwd
    for seg in _split_segments(cmd):
        if seg and seg[0] == "cd":
            eff_cwd = _apply_cd(seg, eff_cwd)
            continue
        parsed = _parse_modal_run_segment(seg)
        if parsed is None:
            continue
        func_ref, is_module, script_args = parsed
        if not is_training_modal_target(func_ref, is_module=is_module):
            continue
        if has_cheap_or_dry_bypass(script_args):
            continue
        cap, cap_status = extract_dollar_cap_state(script_args)
        repo_cwd = _resolve_effective_repo_cwd(eff_cwd, func_ref=func_ref, workspace_cwd=workspace_cwd)
        manifest_thresh = _manifest_data_audit_threshold(repo_cwd, workspace_cwd=workspace_cwd)
        preferred_cfg = _extract_script_flag_value(script_args, _CONFIG_SELECTOR_FLAGS)
        explicit_receipt = _extract_script_flag_value(script_args, _RECEIPT_SELECTOR_FLAGS)
        _, existing = candidate_receipt_files(
            repo_cwd, preferred_config=preferred_cfg, explicit_path=explicit_receipt
        )
        base_dir = _find_repo_root(repo_cwd) or (Path(repo_cwd).resolve() if repo_cwd else None)
        head_sha = resolve_git_head_sha(repo_cwd)
        for cand in existing[:MAX_RECEIPT_CANDIDATES]:
            matched, errs = _load_and_validate_candidate(
                cand,
                now_ts=now_ts,
                base_dir=base_dir,
                expected_git_sha=head_sha,
                expected_config=preferred_cfg or None,
                require_data_audit=False,
            )
            if not matched or errs:
                continue
            try:
                parsed_json = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if not isinstance(parsed_json, dict):
                return None
            if "data_audit" in parsed_json and isinstance(parsed_json["data_audit"], dict):
                _, da_warns = audit_data_confounders_split(parsed_json["data_audit"], require_complete=True)
                if da_warns:
                    return (
                        f"DATA-AUDIT ADVISORY: `modal run {func_ref}` passed with data_audit exemptions/warnings "
                        f"in `{cand.name}`: {'; '.join(da_warns[:4])}"
                    )
                return None
            if manifest_thresh is None and _exceeds_dollar_threshold(cap, cap_status, DATA_AUDIT_REQUIRED_DOLLARS):
                cap_desc = f"${cap:.2f}" if (cap_status == "parsed" and cap is not None) else f"cap={cap_status}"
                return (
                    f"DATA-AUDIT ADVISORY: Paid launch `modal run {func_ref}` ({cap_desc} > ${DATA_AUDIT_REQUIRED_DOLLARS:.2f} "
                    f"or unspecified) uses receipt `{cand.name}` with no `data_audit` block. "
                    "Before running algo/arch contrasts, verify data/teacher ceiling, stomp share, feature/action support, "
                    "and prior-anchor controls via `ml-ladder/scripts/preflight_check.py --check-data-confounders <audit.json> --require-complete` "
                    "(or embed `data_audit` in the receipt; set `require_data_audit_above_dollars` in canonical_tools.json to hard-gate)."
                )
            return None
    return None


def check_ml_spend_gate(
    cmd: str, *, cwd: str = "", workspace_cwd: str = "", now: float | None = None
) -> str | None:
    """Return a BLOCKED reason string if `cmd` is an un-receipted paid Modal ML training run, else None.

    Enforces both:
      1. Repo manifest `required_before_paid: true` canonical tool freshness (if manifest exists).
      2. Fresh (<48h) SHA-256-verified `ml-diag-receipt/2` receipt keyed by `(git_sha, config_hash)`
         matching repo HEAD (when resolvable) and `--run-id`/`--config-hash` (when passed).

    Corrupt, non-dict, oversized, or deeply-nested receipt files are DENIED (never pass silently).
    """
    if not cmd or "modal" not in cmd.lower():
        return None

    now_ts = time.time() if now is None else now
    eff_cwd = cwd
    for seg in _split_segments(cmd):
        if seg and seg[0] == "cd":
            eff_cwd = _apply_cd(seg, eff_cwd)
            continue
        parsed = _parse_modal_run_segment(seg)
        if parsed is None:
            continue
        func_ref, is_module, script_args = parsed
        if not is_training_modal_target(func_ref, is_module=is_module):
            continue
        if has_cheap_or_dry_bypass(script_args):
            continue

        repo_cwd = _resolve_effective_repo_cwd(eff_cwd, func_ref=func_ref, workspace_cwd=workspace_cwd)

        # 1. Check `required_before_paid: true` canonical tools (if repo has a manifest).
        tool_problems = _check_required_before_paid(repo_cwd, now_ts=now_ts, workspace_cwd=workspace_cwd)

        # 2. Validate matching `ml-diag-receipt/2` receipt(s).
        cap, cap_status = extract_dollar_cap_state(script_args)
        manifest_da_thresh = _manifest_data_audit_threshold(repo_cwd, workspace_cwd=workspace_cwd)
        require_data_audit = (
            manifest_da_thresh is not None and _exceeds_dollar_threshold(cap, cap_status, manifest_da_thresh)
        )
        preferred_cfg = _extract_script_flag_value(script_args, _CONFIG_SELECTOR_FLAGS)
        explicit_receipt = _extract_script_flag_value(script_args, _RECEIPT_SELECTOR_FLAGS)
        project, existing = candidate_receipt_files(
            repo_cwd,
            preferred_config=preferred_cfg,
            explicit_path=explicit_receipt,
        )
        base_dir = _find_repo_root(repo_cwd) or (Path(repo_cwd).resolve() if repo_cwd else None)
        head_sha = resolve_git_head_sha(repo_cwd)

        receipt_path: Path | None = None
        receipt_problems: list[str] = []
        if not existing:
            receipt_problems = ["missing fresh ml-diag-receipt/2 receipt"]
        else:
            valid_found = False
            first_matched_path: Path | None = None
            first_matched_errors: list[str] = []
            matched_any = False

            for cand in existing[:MAX_RECEIPT_CANDIDATES]:
                matched, errs = _load_and_validate_candidate(
                    cand,
                    now_ts=now_ts,
                    base_dir=base_dir,
                    expected_git_sha=head_sha,
                    expected_config=preferred_cfg or None,
                    require_data_audit=require_data_audit,
                )
                if not matched:
                    continue
                matched_any = True
                if not errs:
                    valid_found = True
                    break
                if first_matched_path is None:
                    first_matched_path = cand
                    first_matched_errors = errs

            if not valid_found:
                if preferred_cfg and not matched_any:
                    receipt_path = None
                    receipt_problems = [
                        (
                            f"no ml-diag-receipt/2 receipt matches selector '{preferred_cfg}' "
                            f"(found {len(existing)} unrelated receipt(s))"
                        )
                    ]
                else:
                    receipt_path = first_matched_path
                    receipt_problems = first_matched_errors or ["invalid ml-diag-receipt/2 receipt"]

        if tool_problems or receipt_problems:
            return _format_deny(project, func_ref, receipt_path, receipt_problems, tool_problems)

    return None
