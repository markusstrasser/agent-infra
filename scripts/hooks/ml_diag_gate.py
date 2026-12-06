"""ml_diag_gate.py — artifact-keyed Pre-Spend ML Diagnostic Gate (Fable A9).

Stdlib-only, zero-LLM, zero-subprocess, fail-open on internal/IO/parse errors.
Imported by `pretool-circuit-breaker.py` so both Claude Code (`--dialect claude`)
and Antigravity (`--dialect agy`) enforce the same gate with zero extra process spawn.

Intercepts live paid Modal ML training launches (`modal run` targeting a training
script/module such as `modal_ppo.py` or `train*.py` without `--dry-run`, `--smoke`,
or `--max-dollars <= 0.50`) and requires a fresh (<48h) machine-written JSON
diagnostic receipt (`ml-diag-receipt/1`) proving:
  - `git_sha` (7-40 hex chars)
  - `created_utc` (ISO-8601 UTC, <48h old, not >5m in the future)
  - `eval_roots_valid: true` (no spent train roots)
  - `mech_interp_ok: true` (fixed-bank probe / action-factor attribution / decode parity)
  - `trace_autopsy_done: true` (failure-trace cluster autopsy under deployment decode)
  - `frontier_checked: true` + non-empty `frontier_refs` or `lever_justification`
  - zero `NaN`/`±Inf` floats anywhere and zero `null` values in `metrics`
"""
# Gov-ID: lib:ml-diag-gate
# goal: gate live paid ML Modal training launches on a fresh machine-written diagnostic receipt
# verifier: scripts/hooks/test_pretool_circuit_breaker.py
# blast_radius: shared
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cli_breaker_lib import _parse_segment_cli, _split_segments, resolve_project_slug

SCHEMA_VERSION = "ml-diag-receipt/1"
RECEIPT_FILENAME = "diag-receipt-latest.json"
MAX_RECEIPT_AGE_S = 48 * 3600
MAX_FUTURE_SKEW_S = 300
MAX_CHEAP_SMOKE_DOLLARS = 0.50
MIN_LEVER_JUSTIFICATION_LEN = 12

REQUIRED_TRUE_BOOLS: tuple[str, ...] = (
    "eval_roots_valid",
    "mech_interp_ok",
    "trace_autopsy_done",
    "frontier_checked",
)

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+")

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

_BYPASS_BOOL_FLAGS = frozenset(
    {"--dry-run", "--dry_run", "--smoke", "--smoke-test", "--smoke_test", "--eval-only", "--eval_only"}
)
_DOLLAR_CAP_FLAGS = frozenset(
    {"--max-dollars", "--max_dollars", "--max-cost", "--max_cost", "--max-budget", "--max_budget"}
)
_TRUTHY_FLAG_VALS = frozenset({"1", "true", "yes", "on"})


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
    # Leading non-training verb (`eval_ppo.py`, `diagnose_ppo.py`, `test_train.py`) always allowed.
    if leaf_toks[0] in _NON_TRAIN_TOKENS:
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

    # Skip modal global flags before subcommand.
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
            if "=" in tok:
                j += 1
            else:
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
    s = raw.strip().lstrip("$")
    if not s:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def has_cheap_or_dry_bypass(script_args: list[str]) -> bool:
    """Return True if `script_args` specifies `--dry-run`, `--smoke`, `--eval-only`, or `--max-dollars <= 0.50`."""
    last_dollar_cap: float | None = None
    i = 0
    n = len(script_args)
    while i < n:
        tok = script_args[i]
        low = tok.lower()
        if low in _BYPASS_BOOL_FLAGS:
            return True
        if "=" in low:
            flag, val = low.split("=", 1)
            if flag in _BYPASS_BOOL_FLAGS and val in _TRUTHY_FLAG_VALS:
                return True
            if flag in _DOLLAR_CAP_FLAGS:
                parsed = _parse_dollar_float(val)
                if parsed is not None:
                    last_dollar_cap = parsed
            i += 1
            continue
        if low in _DOLLAR_CAP_FLAGS and i + 1 < n:
            parsed = _parse_dollar_float(script_args[i + 1])
            if parsed is not None:
                last_dollar_cap = parsed
            i += 2
            continue
        i += 1
    return last_dollar_cap is not None and 0.0 <= last_dollar_cap <= MAX_CHEAP_SMOKE_DOLLARS


def _apply_cd(seg: list[str], cwd: str) -> str:
    """Track simple `cd <dir>` prefixes in shell chains so receipt lookup sees the target repo."""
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


def _find_repo_root(cwd: str) -> Path | None:
    if not cwd:
        return None
    try:
        cur = Path(cwd).resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    for cand in (cur, *cur.parents):
        if (cand / ".git").exists():
            return cand
    return None


def candidate_receipt_paths(cwd: str) -> tuple[str, list[Path]]:
    """Return `(project_slug, candidate_paths)` in priority order."""
    proj = resolve_project_slug(cwd)
    override = os.environ.get("ML_DIAG_RECEIPT_PATH", "").strip()
    if override:
        return proj, [Path(override).expanduser()]

    cache_root = Path(os.environ.get("ML_DIAG_CACHE_DIR", str(Path.home() / ".cache"))).expanduser()
    cands: list[Path] = [cache_root / proj / RECEIPT_FILENAME]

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
        for rel in (Path(".claude") / "cache" / RECEIPT_FILENAME, Path(".cache") / RECEIPT_FILENAME):
            p = root / rel
            if p not in cands:
                cands.append(p)
    return proj, cands


def _scan_non_finite(obj: Any, path: str, errors: list[str]) -> None:
    if isinstance(obj, float):
        if not math.isfinite(obj):
            errors.append(f"non-finite numeric value ({obj}) at '{path}'")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _scan_non_finite(v, f"{path}.{k}" if path else str(k), errors)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_non_finite(item, f"{path}[{idx}]", errors)


def _scan_null_metrics(obj: Any, path: str, errors: list[str]) -> None:
    if obj is None:
        errors.append(f"null machine metric at '{path}'")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _scan_null_metrics(v, f"{path}.{k}", errors)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_null_metrics(item, f"{path}[{idx}]", errors)


def validate_receipt(data: dict[str, Any], *, now: float | None = None) -> list[str]:
    """Validate a parsed `ml-diag-receipt/1` dict; return list of failure reasons (empty = valid)."""
    now_ts = time.time() if now is None else now
    errors: list[str] = []

    # Reject any NaN / ±Inf anywhere in the machine receipt.
    _scan_non_finite(data, "", errors)

    # 1. git_sha
    git_sha = data.get("git_sha")
    if not isinstance(git_sha, str) or not _GIT_SHA_RE.match(git_sha.strip()):
        errors.append("git_sha must be a 7-40 char hex string")

    # 2. created_utc (<48h fresh, UTC/tz-aware, not future-dated)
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
                age_s = now_ts - dt.astimezone(UTC).timestamp()
                if age_s > MAX_RECEIPT_AGE_S:
                    errors.append(f"stale receipt: created_utc is {age_s / 3600:.1f}h old (limit 48h)")
                elif age_s < -MAX_FUTURE_SKEW_S:
                    errors.append(f"created_utc is {-age_s:.0f}s in the future")
        except ValueError:
            errors.append(f"created_utc is not valid ISO-8601 ({created_raw!r})")

    # 3. Strict boolean gates (must be JSON true, never truthy int/string/false/null)
    for field in REQUIRED_TRUE_BOOLS:
        if data.get(field) is not True:
            errors.append(f"{field} must be true (got {data.get(field)!r})")

    # 4. Frontier / ml-ladder justification (non-empty arXiv/frontier refs OR explicit lever justification)
    refs = data.get("frontier_refs")
    refs_ok = False
    if isinstance(refs, list):
        if any(item is None for item in refs):
            errors.append("frontier_refs must not contain null")
        non_empty_refs = [item.strip() for item in refs if isinstance(item, str) and item.strip()]
        if non_empty_refs and len(non_empty_refs) == len(refs):
            refs_ok = True

    just = data.get("lever_justification")
    just_ok = isinstance(just, str) and len(just.strip()) >= MIN_LEVER_JUSTIFICATION_LEN

    if not (refs_ok or just_ok):
        errors.append(
            "frontier_checked requires non-empty frontier_refs (e.g. ['arXiv:2510.13786']) "
            f"or lever_justification (>={MIN_LEVER_JUSTIFICATION_LEN} chars)"
        )

    # 5. Optional structured fields (when present, must be valid and non-null)
    if "metrics" in data:
        metrics = data["metrics"]
        if not isinstance(metrics, dict):
            errors.append("metrics must be a JSON object")
        else:
            _scan_null_metrics(metrics, "metrics", errors)

    if "artifacts" in data and not isinstance(data["artifacts"], list):
        errors.append("artifacts must be a JSON list")

    return errors


def _format_deny(project: str, func_ref: str, receipt_path: Path | None, problems: list[str]) -> str:
    canonical = Path.home() / ".cache" / project / RECEIPT_FILENAME
    diag_hint = (
        "uv run --project bots python3 -m arena_bots.learner.diagnose ..."
        if project == "arena"
        else "your repo's $0 mech-interp + failure-trace autopsy diagnostic"
    )
    where = f"({receipt_path})" if receipt_path is not None else f"(expected {canonical})"
    detail = "; ".join(problems)
    return (
        f"BLOCKED: Pre-spend ML diagnostic gate for `modal run {func_ref}` {where} — {detail}.\n"
        f"Run $0 diagnostics + fresh `frontier brief --auto .` first ({diag_hint}) and write a fresh (<48h) "
        f"`{SCHEMA_VERSION}` JSON receipt to `{canonical}` (or `<repo>/.claude/cache/{RECEIPT_FILENAME}`) with:\n"
        '  {"schema_version": "ml-diag-receipt/1", "git_sha": "<7-40 hex>", "created_utc": "<ISO-8601Z>", '
        '"eval_roots_valid": true, "mech_interp_ok": true, "trace_autopsy_done": true, '
        '"frontier_checked": true, "frontier_refs": ["arXiv:..."], "lever_justification": "...", "metrics": {...}}\n'
        "Unblocked without a receipt: `--dry-run`, `--smoke`, `--max-dollars <= 0.50`, or non-training scripts (`eval`, `diagnose`, `referee`)."
    )


def check_ml_spend_gate(cmd: str, *, cwd: str = "", now: float | None = None) -> str | None:
    """Return a BLOCKED reason string if `cmd` is an un-receipted paid Modal ML training run, else None.

    Fail-open on non-ML commands, corrupt/unparseable receipt JSON, or IO errors.
    """
    if not cmd or "modal" not in cmd.lower():
        return None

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

        project, cands = candidate_receipt_paths(eff_cwd)
        existing: list[tuple[float, Path]] = []
        for p in cands:
            try:
                if p.is_file():
                    existing.append((p.stat().st_mtime, p))
            except OSError:
                continue

        if not existing:
            return _format_deny(project, func_ref, None, ["missing fresh diagnostic receipt"])

        # Validate newest existing receipt.
        existing.sort(key=lambda pair: pair[0], reverse=True)
        receipt_path = existing[0][1]
        try:
            raw = receipt_path.read_text(encoding="utf-8")
            parsed_json = json.loads(raw)
        except (OSError, ValueError):
            # Fail-open on corrupt/truncated JSON or transient read error (Constitution P10).
            continue
        if not isinstance(parsed_json, dict):
            # Corrupt root shape -> fail-open.
            continue

        errors = validate_receipt(parsed_json, now=now)
        if errors:
            return _format_deny(project, func_ref, receipt_path, errors)

    return None
