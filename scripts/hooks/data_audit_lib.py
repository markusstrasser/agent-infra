"""data_audit_lib.py — Canonical Data-vs-Compute Confounder Audit (`ml-ladder` + `ml_diag_gate`).

Stdlib-only, Python 3.9+ compatible, zero subprocesses.
Maintained identically in:
  - ~/Projects/skills/ml-ladder/scripts/data_audit_lib.py
  - ~/Projects/agent-infra/scripts/hooks/data_audit_lib.py
Protected against drift by byte-for-byte identity test in test_confounder_sweep.py.
"""
from __future__ import annotations

import math
import re
from typing import Any

VALID_REGIME_TAGS: frozenset[str] = frozenset({"MECHANISTIC", "REGIME_BOUND", "VOID_CONFOUNDED"})
VALID_LEVER_CLASSES: frozenset[str] = frozenset(
    {"capacity_coupled", "high_variance", "content_coupled", "mechanistic"}
)
SENSITIVE_LEVER_CLASSES: frozenset[str] = frozenset({"capacity_coupled", "high_variance"})
KILL_VERDICTS: frozenset[str] = frozenset(
    {"KILL", "KILLED", "RETIRED", "SHELVED", "GRAVEYARD", "REJECT", "REJECTED"}
)
ADOPT_VERDICTS: frozenset[str] = frozenset({"ADOPT", "ADOPTED", "PROMOTE", "PROMOTED", "KEEP"})
VOID_VERDICTS: frozenset[str] = frozenset({"VOID", "VOID_CONFOUNDED", "UNSCORABLE", "INCONCLUSIVE"})
VALID_RUN_PURPOSES: frozenset[str] = frozenset({"contrast", "substrate_fix"})
VALID_TIERS: frozenset[str] = frozenset({"SCREEN", "CONFIRM"})

# Canonical operational screen thresholds (audited JSON may tighten, never loosen past these).
DEFAULT_MAX_STOMP_FRAC = 0.25
DEFAULT_MIN_FEATURE_DENSITY = 0.01
DEFAULT_MIN_OFFERED_WAKES = 1
DEFAULT_MAX_PRIOR_LAG_PP = 15.0
DEFAULT_MIN_SAMPLE_RATIO = 0.80
DEFAULT_STOMP_EPS = 0.05
MAX_STOMP_EPS = 0.15
DEFAULT_SLOPE_TOL = 0.002
MIN_CONFIRM_SEEDS = 3
MIN_NA_REASON_LEN = 6
MIN_FIX_TARGET_LEN = 8

_PLACEHOLDER_RE = re.compile(
    r"^(?:none|n/?a|tbd|todo|null|nil|skip|unknown|yes|true|false|ok|done|checked|-+|\.+)$",
    re.IGNORECASE,
)
_NA_PREFIX_RE = re.compile(r"^n/?a\s*:\s*(.+)$", re.IGNORECASE)

_DATA_AUDIT_KEYS: frozenset[str] = frozenset(
    {
        "teacher_ceiling",
        "teacher_ceilings",
        "target_eval_bar",
        "target_eval_bars",
        "stream_stomp_frac",
        "stream_cells",
        "feature_support",
        "action_support",
        "prior_anchor",
        "compute_audit",
        "manipulation_check",
        "verdict_claim",
        "status",
        "is_graveyard_kill",
        "regime_validity",
        "graveyard_entries",
        "ledger_entries",
    }
)
_SUBSTRATE_EXEMPT_CODES: frozenset[str] = frozenset(
    {
        "DATA_TEACHER_CEILING_BELOW_BAR",
        "DATA_TEACHER_CEILING_ZERO",
        "DATA_STREAM_STOMP_EXCESS",
        "DATA_FEATURE_SUPPORT_STARVED",
        "DATA_ACTION_SUPPORT_ZERO",
        "DATA_ACTION_ZERO_EXECUTIONS",
        "DATA_AFFORDANCE_UNREACHABLE",
        "DATA_PRIOR_ANCHOR_CONFOUNDER",
    }
)
# In explicit SCREEN tier (R0/R1 non-paralytic dev probes), these downgrade to structured warnings
# while structural invalidity (0-ceiling, 0-offered/0-exec, unreachable, unfired manipulation, SCREEN->Graveyard)
# still fails loud.
_SCREEN_SOFT_CODES: frozenset[str] = frozenset(
    {
        "DATA_TEACHER_CEILING_BELOW_BAR",
        "DATA_STREAM_STOMP_EXCESS",
        "DATA_FEATURE_SUPPORT_STARVED",
        "DATA_PRIOR_ANCHOR_CONFOUNDER",
    }
)


def _is_valid_na(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    m = _NA_PREFIX_RE.match(value.strip())
    if not m:
        return False
    reason = m.group(1).strip()
    return len(reason) >= MIN_NA_REASON_LEN and not _PLACEHOLDER_RE.match(reason)


def _parse_score_str(text: str) -> tuple[int, int]:
    if "/" not in text:
        raise ValueError(f"score {text!r} is not k/n")
    k_str, n_str = text.replace(" ", "").split("/", 1)
    wins, total = int(k_str), int(n_str)
    if total <= 0 or not 0 <= wins <= total:
        raise ValueError(f"score {text!r} is not a count out of a positive total")
    return wins, total


def _parse_rate(value: Any, label: str) -> float:
    """Parse a finite rate in [0, 1] from float/int or 'k/n' string; rejects bool/NaN/Inf/overflow."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} must be a rate in [0, 1] or 'k/n' string (got {value!r})")
    try:
        if isinstance(value, str):
            s = value.strip()
            if "/" in s:
                wins, total = _parse_score_str(s)
                return wins / total
            val = float(s)
        elif isinstance(value, (int, float)):
            val = float(value)
        else:
            raise ValueError(f"{label} must be numeric or 'k/n' string (got {value!r})")
    except (ValueError, OverflowError, TypeError) as exc:
        raise ValueError(f"{label} is not a valid finite rate ({value!r}): {exc}") from exc
    if not math.isfinite(val) or not (0.0 <= val <= 1.0):
        raise ValueError(f"{label} must be finite and in [0, 1] (got {value!r})")
    return val


def _parse_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number (got {value!r})")
    try:
        val = float(value)
    except (ValueError, OverflowError, TypeError) as exc:
        raise ValueError(f"{label} overflows float ({value!r})") from exc
    if not math.isfinite(val):
        raise ValueError(f"{label} must be finite (got {value!r})")
    return val


def _parse_nonneg_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer (got {value!r})")
    return value


def _parse_strict_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a JSON boolean true/false (got {value!r})")
    return value


def _norm_token(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return re.sub(r"[\s-]+", "_", raw.strip().lower())


def _iter_named_entries(raw: Any, label: str, errors: list[str]) -> list[tuple[str, Any]]:
    if isinstance(raw, dict):
        if not raw:
            errors.append(f"DATA_AUDIT_EMPTY: {label} cannot be an empty object (use 'N/A: <reason>' if inapplicable)")
            return []
        return [(str(k), v) for k, v in raw.items()]
    if isinstance(raw, list):
        if not raw:
            errors.append(f"DATA_AUDIT_EMPTY: {label} cannot be an empty list (use 'N/A: <reason>' if inapplicable)")
            return []
        out: list[tuple[str, Any]] = []
        for idx, item in enumerate(raw):
            if not isinstance(item, dict):
                errors.append(f"DATA_AUDIT_INVALID: {label}[{idx}] must be an object")
                continue
            name = str(item.get("name") or item.get("feature") or item.get("action") or f"#{idx}")
            out.append((name, item))
        return out
    errors.append(f"DATA_AUDIT_INVALID: {label} must be a non-empty object, list, or 'N/A: <reason>'")
    return []


def _audit_manipulation_checks(
    raw_mc: Any,
    label: str,
    *,
    is_unscorable_verdict: bool,
    errors: list[str],
    warnings: list[str],
) -> None:
    """Verify manipulation checks actually fired (R1/G4: fired_count==0 or reach_rate==0 -> UNSCORABLE, never killed/adopted)."""
    items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_mc, dict):
        if "fired_count" in raw_mc or "reach_rate" in raw_mc or "name" in raw_mc:
            items.append((str(raw_mc.get("name") or "manipulation_check"), raw_mc))
        elif raw_mc:
            for k, v in raw_mc.items():
                if isinstance(v, dict):
                    items.append((str(k), v))
                else:
                    errors.append(f"DATA_AUDIT_INVALID: {label}.manipulation_check.{k} must be an object")
        else:
            errors.append(f"DATA_AUDIT_EMPTY: {label}.manipulation_check cannot be empty")
            return
    elif isinstance(raw_mc, list):
        if not raw_mc:
            errors.append(f"DATA_AUDIT_EMPTY: {label}.manipulation_check cannot be empty")
            return
        for idx, item in enumerate(raw_mc):
            if not isinstance(item, dict):
                errors.append(f"DATA_AUDIT_INVALID: {label}.manipulation_check[{idx}] must be an object")
                continue
            items.append((str(item.get("name") or f"#{idx}"), item))
    else:
        errors.append(f"DATA_AUDIT_INVALID: {label}.manipulation_check must be an object or list of objects")
        return

    for name, item in items:
        has_measure = False
        unfired_reason = ""
        if item.get("fired_count") is not None:
            has_measure = True
            try:
                fc = _parse_nonneg_int(item["fired_count"], f"{label}.manipulation_check[{name}].fired_count")
                if fc == 0:
                    unfired_reason = "fired_count=0"
            except ValueError as err:
                errors.append(f"DATA_AUDIT_INVALID: {err}")
        if item.get("reach_rate") is not None:
            has_measure = True
            try:
                rr = _parse_rate(item["reach_rate"], f"{label}.manipulation_check[{name}].reach_rate")
                if rr == 0.0:
                    unfired_reason = f"{unfired_reason}, reach_rate=0" if unfired_reason else "reach_rate=0"
            except ValueError as err:
                errors.append(f"DATA_AUDIT_INVALID: {err}")
        if not has_measure:
            errors.append(
                f"DATA_AUDIT_EMPTY: {label}.manipulation_check[{name}] must report fired_count or reach_rate"
            )
            continue
        if unfired_reason:
            msg = (
                f"DATA_MANIPULATION_CHECK_UNFIRED: {label}.manipulation_check[{name}] never fired "
                f"({unfired_reason}) — result is UNSCORABLE, never a valid kill or adoption"
            )
            if is_unscorable_verdict:
                warnings.append(msg)
            else:
                errors.append(msg)


def _audit_verdict_record(
    rec: dict[str, Any],
    label: str,
    errors: list[str],
    warnings: list[str],
    *,
    parent_tier: str | None = None,
    is_ledger_entry: bool = False,
) -> bool:
    """Validate verdict/kill/adoption compute parity, tier symmetry (R0/R3/R4), manipulation check, and regime_validity."""
    raw_v = rec.get("verdict_claim")
    if raw_v is None and rec.get("status") is not None:
        raw_v = rec.get("status")
    verdict_norm = ""
    if raw_v is not None:
        if not isinstance(raw_v, str) or not raw_v.strip():
            errors.append(f"DATA_AUDIT_INVALID: {label}.verdict_claim/status must be a non-empty string")
        else:
            verdict_norm = re.sub(r"[\s-]+", "_", raw_v.strip().upper())

    is_graveyard_flag = False
    if "is_graveyard_kill" in rec and rec["is_graveyard_kill"] is not None:
        try:
            is_graveyard_flag = _parse_strict_bool(rec["is_graveyard_kill"], f"{label}.is_graveyard_kill")
        except ValueError as err:
            errors.append(f"DATA_AUDIT_INVALID: {err}")

    rec_tier = parent_tier
    if rec.get("tier") is not None:
        t_norm = str(rec["tier"]).strip().upper()
        if t_norm not in VALID_TIERS:
            errors.append(f"DATA_AUDIT_INVALID: {label}.tier={rec['tier']!r} must be one of {sorted(VALID_TIERS)}")
        else:
            rec_tier = t_norm

    is_void = verdict_norm in VOID_VERDICTS
    is_kill = is_graveyard_flag or (verdict_norm in KILL_VERDICTS)
    is_adopt = verdict_norm in ADOPT_VERDICTS
    has_verdict = is_kill or is_adopt or is_void or bool(verdict_norm) or is_ledger_entry

    # Manipulation check (if present on record)
    if rec.get("manipulation_check") is not None:
        _audit_manipulation_checks(
            rec["manipulation_check"],
            label,
            is_unscorable_verdict=is_void,
            errors=errors,
            warnings=warnings,
        )

    # R0: SCREEN tier may NEVER enter a Graveyard kill
    if is_kill and rec_tier == "SCREEN":
        errors.append(
            f"DATA_SCREEN_CANNOT_GRAVEYARD: {label} cannot enter a {verdict_norm or 'KILL'} / graveyard verdict "
            "from tier='SCREEN' (SCREEN outputs deprioritize/promote-artifact only; use tier='CONFIRM' with >=3 seeds)"
        )

    # R3 & R4: Symmetric CONFIRM checks for BOTH kills and adoptions
    if rec_tier == "CONFIRM" and (is_kill or is_adopt):
        structural_proof = False
        if rec.get("structural_proof") is not None:
            try:
                structural_proof = _parse_strict_bool(rec["structural_proof"], f"{label}.structural_proof")
            except ValueError as err:
                errors.append(f"DATA_AUDIT_INVALID: {err}")
        if not structural_proof:
            seeds_raw = rec.get("seeds")
            if seeds_raw is None:
                errors.append(
                    f"DATA_INSUFFICIENT_SEEDS_FOR_CONFIRM: {label} tier='CONFIRM' {verdict_norm or 'verdict'} "
                    f"requires seeds >= {MIN_CONFIRM_SEEDS} (or structural_proof=true)"
                )
            else:
                try:
                    seeds = _parse_nonneg_int(seeds_raw, f"{label}.seeds")
                    if seeds < MIN_CONFIRM_SEEDS:
                        errors.append(
                            f"DATA_INSUFFICIENT_SEEDS_FOR_CONFIRM: {label} tier='CONFIRM' {verdict_norm or 'verdict'} "
                            f"has seeds={seeds} < {MIN_CONFIRM_SEEDS}"
                        )
                except ValueError as err:
                    errors.append(f"DATA_AUDIT_INVALID: {err}")
        if rec.get("is_bundled") is not None:
            try:
                if _parse_strict_bool(rec["is_bundled"], f"{label}.is_bundled"):
                    errors.append(
                        f"DATA_BUNDLED_CONTRAST_NO_ATTRIBUTION: {label} bundled multi-lever run cannot "
                        f"establish a CONFIRM {verdict_norm or 'verdict'} (artifact promotion only)"
                    )
            except ValueError as err:
                errors.append(f"DATA_AUDIT_INVALID: {err}")

    # Compute audit validation (effective sample parity + truncated-kill guard)
    ca = rec.get("compute_audit")
    if ca is not None and not isinstance(ca, dict):
        errors.append(f"DATA_AUDIT_INVALID: {label}.compute_audit must be a JSON object")
        ca = None

    has_sample_pair = False
    if isinstance(ca, dict):
        has_arm = ca.get("effective_samples_arm") is not None
        has_ctrl = ca.get("effective_samples_ctrl") is not None
        if has_arm or has_ctrl:
            if not (has_arm and has_ctrl):
                errors.append(
                    f"DATA_AUDIT_INVALID: {label}.compute_audit requires both effective_samples_arm and effective_samples_ctrl"
                )
            else:
                try:
                    arm_n = _parse_finite_float(ca["effective_samples_arm"], f"{label}.compute_audit.effective_samples_arm")
                    ctrl_n = _parse_finite_float(ca["effective_samples_ctrl"], f"{label}.compute_audit.effective_samples_ctrl")
                    min_ratio = DEFAULT_MIN_SAMPLE_RATIO
                    if ca.get("min_sample_ratio") is not None:
                        min_ratio = _parse_rate(ca["min_sample_ratio"], f"{label}.compute_audit.min_sample_ratio")
                        if min_ratio < DEFAULT_MIN_SAMPLE_RATIO - 1e-9:
                            errors.append(
                                f"DATA_THRESHOLD_OVERRIDE_LOOSENED: {label}.compute_audit.min_sample_ratio="
                                f"{min_ratio:.2f} < canonical floor {DEFAULT_MIN_SAMPLE_RATIO:.2f}"
                            )
                            min_ratio = DEFAULT_MIN_SAMPLE_RATIO
                    if arm_n <= 0.0 or ctrl_n <= 0.0:
                        raise ValueError("effective_samples must be > 0")
                    has_sample_pair = True
                    ratio = min(arm_n, ctrl_n) / max(arm_n, ctrl_n)
                    if ratio < min_ratio - 1e-9:
                        errors.append(
                            f"DATA_EFFECTIVE_SAMPLE_MISMATCH: {label} effective non-degenerate samples unmatched "
                            f"(arm={arm_n:g} vs ctrl={ctrl_n:g}, ratio={ratio:.2f} < {min_ratio:.2f})"
                        )
                except ValueError as err:
                    errors.append(f"DATA_AUDIT_INVALID: {err}")

    if is_kill:
        lc_raw = rec.get("lever_class")
        lc = _norm_token(lc_raw)
        if not lc:
            errors.append(
                f"DATA_MISSING_LEVER_CLASS: {label} kill verdict '{verdict_norm or 'KILL'}' must declare "
                f"lever_class in {sorted(VALID_LEVER_CLASSES)}"
            )
        elif lc not in VALID_LEVER_CLASSES:
            errors.append(
                f"DATA_INVALID_LEVER_CLASS: {label}.lever_class={lc_raw!r} must be one of {sorted(VALID_LEVER_CLASSES)}"
            )

        if lc in SENSITIVE_LEVER_CLASSES:
            v_lbl = verdict_norm or "KILL"
            if not isinstance(ca, dict):
                errors.append(
                    f"DATA_COMPUTE_TRUNCATED_KILL: {label} cannot mark {lc} lever as {v_lbl} "
                    "without compute_audit (effective_samples_arm/ctrl, single_truncated_cutoff=false, numeric learning_curve_slope)"
                )
            else:
                if "single_truncated_cutoff" not in ca:
                    errors.append(
                        f"DATA_COMPUTE_TRUNCATED_KILL: {label}.compute_audit missing single_truncated_cutoff=false"
                    )
                else:
                    try:
                        if _parse_strict_bool(ca["single_truncated_cutoff"], f"{label}.compute_audit.single_truncated_cutoff"):
                            errors.append(
                                f"DATA_COMPUTE_TRUNCATED_KILL: {label} cannot mark {lc} lever as {v_lbl} "
                                "from a single truncated cutoff without convergence curve"
                            )
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")

                if "matched_nondegenerate_samples" not in ca:
                    errors.append(
                        f"DATA_COMPUTE_TRUNCATED_KILL: {label}.compute_audit missing matched_nondegenerate_samples=true"
                    )
                else:
                    try:
                        if not _parse_strict_bool(
                            ca["matched_nondegenerate_samples"], f"{label}.compute_audit.matched_nondegenerate_samples"
                        ):
                            errors.append(
                                f"DATA_COMPUTE_TRUNCATED_KILL: {label} {lc} lever {v_lbl} requires matched_nondegenerate_samples=true"
                            )
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")

                if not has_sample_pair:
                    errors.append(
                        f"DATA_COMPUTE_TRUNCATED_KILL: {label} {lc} lever {v_lbl} requires numeric "
                        "effective_samples_arm and effective_samples_ctrl (not a bare boolean)"
                    )

                if ca.get("learning_curve_slope") is None:
                    errors.append(
                        f"DATA_COMPUTE_TRUNCATED_KILL: {label} {lc} lever {v_lbl} requires numeric "
                        "learning_curve_slope at cutoff"
                    )
                else:
                    try:
                        slope = _parse_finite_float(ca["learning_curve_slope"], f"{label}.compute_audit.learning_curve_slope")
                        tol = DEFAULT_SLOPE_TOL
                        if ca.get("slope_tol") is not None:
                            tol = _parse_finite_float(ca["slope_tol"], f"{label}.compute_audit.slope_tol")
                            if tol < 0.0:
                                raise ValueError("slope_tol must be >= 0")
                            if tol > DEFAULT_SLOPE_TOL + 1e-12:
                                errors.append(
                                    f"DATA_THRESHOLD_OVERRIDE_LOOSENED: {label}.compute_audit.slope_tol={tol} "
                                    f"> canonical max {DEFAULT_SLOPE_TOL}"
                                )
                                tol = DEFAULT_SLOPE_TOL
                        if slope > tol:
                            errors.append(
                                f"DATA_KILL_ON_RISING_CURVE: {label} {lc} lever has positive "
                                f"learning_curve_slope={slope:+.4g} (> tol {tol:g}) at cutoff — run 2x-3x doubling before killing"
                            )
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")

    # regime_validity tag check
    has_tag_key = "regime_validity" in rec and rec["regime_validity"] is not None
    if has_tag_key:
        tag = rec["regime_validity"]
        if not isinstance(tag, str) or tag.strip() not in VALID_REGIME_TAGS:
            errors.append(
                f"DATA_INVALID_REGIME_VALIDITY: {label}.regime_validity={tag!r} must be one of {sorted(VALID_REGIME_TAGS)}"
            )
        elif verdict_norm in ("VOID", "VOID_CONFOUNDED") and tag.strip() != "VOID_CONFOUNDED":
            errors.append(
                f"DATA_INVALID_REGIME_VALIDITY: {label} VOID verdict must carry regime_validity='VOID_CONFOUNDED' (got {tag!r})"
            )
    elif has_verdict:
        errors.append(
            f"DATA_MISSING_REGIME_VALIDITY: {label} missing required regime_validity tag "
            f"({' | '.join(sorted(VALID_REGIME_TAGS))})"
        )

    return has_verdict or (ca is not None) or (rec.get("manipulation_check") is not None)


def audit_data_confounders_split(
    raw_cfg: Any,
    *,
    require_complete: bool = False,
) -> tuple[list[str], list[str]]:
    """Audit data-vs-compute confounders before algo/arch contrasts or graveyard verdicts.

    Automatically unwraps a top-level `{"data_audit": {...}}` wrapper when no direct audit keys
    exist on the outer dict (so passing a receipt or preflight JSON directly to the CLI works).

    When `require_complete=True` (used for paid pre-launch gates & full preflight blocks), requires
    all 4 pre-launch pillars (`teacher_ceiling`/`teacher_ceilings` with target bar, `stream_stomp_frac`/
    `stream_cells`, `feature_support`/`action_support`, `prior_anchor`) to be either substantive
    measurements or explicit `'N/A: <reason>'` entries.

    Supports:
      - `run_purpose: "substrate_fix"` + descriptive `fix_target` (>=8 chars): downgrades substrate
        blockers to `SUBSTRATE_FIX_EXEMPT` warnings (surfaced via hook advisory) so repairs never deadlock.
      - `tier: "SCREEN"` vs `"CONFIRM"`: `SCREEN` blocks Graveyard kills & structural invalidity while
        downgrading non-structural screen thresholds to `[SCREEN-WARN]` (with auto-cap `<=10%` guidance).
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(raw_cfg, dict):
        return ["DATA_AUDIT_INVALID: expected a data_audit JSON object"], []

    cfg = raw_cfg
    if "data_audit" in raw_cfg and not (set(raw_cfg.keys()) & _DATA_AUDIT_KEYS):
        inner = raw_cfg["data_audit"]
        if not isinstance(inner, dict):
            return ["DATA_AUDIT_INVALID: embedded data_audit must be a JSON object"], []
        cfg = inner

    if not (set(cfg.keys()) & _DATA_AUDIT_KEYS):
        return [
            "DATA_AUDIT_EMPTY: data_audit has none of the recognized audit fields "
            "(teacher_ceiling, stream_stomp_frac, feature_support, action_support, "
            "prior_anchor, compute_audit, manipulation_check, verdict_claim, ledger_entries)"
        ], []

    for key in sorted(set(cfg.keys()) & _DATA_AUDIT_KEYS):
        if cfg[key] is None:
            errors.append(
                f"DATA_AUDIT_EMPTY: '{key}' cannot be null (supply a real measurement or 'N/A: <reason>')"
            )

    run_purpose = "contrast"
    if "run_purpose" in cfg and cfg["run_purpose"] is not None:
        rp = _norm_token(cfg["run_purpose"])
        if rp not in VALID_RUN_PURPOSES:
            errors.append(
                f"DATA_AUDIT_INVALID: run_purpose={cfg['run_purpose']!r} must be one of {sorted(VALID_RUN_PURPOSES)}"
            )
        else:
            run_purpose = rp
    substrate_fix_valid = False
    if run_purpose == "substrate_fix":
        ft = cfg.get("fix_target")
        if not isinstance(ft, str) or len(ft.strip()) < MIN_FIX_TARGET_LEN or _PLACEHOLDER_RE.match(ft.strip()):
            errors.append(
                "DATA_AUDIT_INVALID: run_purpose='substrate_fix' requires descriptive fix_target (>=8 chars)"
            )
        else:
            substrate_fix_valid = True

    tier: str | None = None
    if cfg.get("tier") is not None:
        t_norm = str(cfg["tier"]).strip().upper()
        if t_norm not in VALID_TIERS:
            errors.append(f"DATA_AUDIT_INVALID: tier={cfg['tier']!r} must be one of {sorted(VALID_TIERS)}")
        else:
            tier = t_norm

    substantive_sections = 0

    # 1. Teacher / data ceiling vs target eval bar (N/A on one field NEVER suppresses a measured sibling!)
    raw_scalar_ceil = cfg.get("teacher_ceiling")
    raw_dict_ceil = cfg.get("teacher_ceilings")
    scalar_ceil_na = _is_valid_na(raw_scalar_ceil)
    dict_ceil_na = _is_valid_na(raw_dict_ceil)
    has_scalar_ceil = raw_scalar_ceil is not None and not scalar_ceil_na
    has_dict_ceil = raw_dict_ceil is not None and not dict_ceil_na
    has_any_bar = cfg.get("target_eval_bar") is not None or cfg.get("target_eval_bars") is not None

    if (scalar_ceil_na or dict_ceil_na) and not (has_scalar_ceil or has_dict_ceil or has_any_bar):
        substantive_sections += 1
    elif has_scalar_ceil or has_dict_ceil or has_any_bar:
        substantive_sections += 1
        if has_any_bar and not (has_scalar_ceil or has_dict_ceil):
            errors.append(
                "DATA_TEACHER_CEILING_MISSING: target_eval_bar declared without measuring teacher_ceiling / teacher_ceilings"
            )
        global_bar: tuple[float, Any] | None = None
        if cfg.get("target_eval_bar") is not None:
            try:
                global_bar = (_parse_rate(cfg["target_eval_bar"], "target_eval_bar"), cfg["target_eval_bar"])
            except ValueError as err:
                errors.append(f"DATA_AUDIT_INVALID: {err}")

        per_cell_bars: dict[str, tuple[float, Any]] = {}
        if cfg.get("target_eval_bars") is not None:
            if not isinstance(cfg["target_eval_bars"], dict) or not cfg["target_eval_bars"]:
                errors.append("DATA_AUDIT_INVALID: target_eval_bars must be a non-empty JSON object")
            else:
                for cell, raw_bar in cfg["target_eval_bars"].items():
                    try:
                        per_cell_bars[str(cell)] = (_parse_rate(raw_bar, f"target_eval_bars.{cell}"), raw_bar)
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")

        if require_complete and (has_scalar_ceil or has_dict_ceil) and not has_any_bar:
            errors.append(
                "DATA_TARGET_BAR_MISSING: require_complete requires target_eval_bar / target_eval_bars alongside teacher_ceiling"
            )

        # If per-cell bars are declared without teacher_ceilings, every declared cell is unmeasured!
        if per_cell_bars and not has_dict_ceil:
            for missing_cell in sorted(per_cell_bars.keys()):
                errors.append(
                    f"DATA_TEACHER_CEILING_MISSING: target_eval_bars cell '{missing_cell}' has no measured ceiling in teacher_ceilings"
                )

        def _check_ceiling(label: str, raw_ceil: Any, bar_pair: tuple[float, Any] | None) -> None:
            try:
                ceil_rate = _parse_rate(raw_ceil, f"teacher_ceiling[{label}]")
            except ValueError as err:
                errors.append(f"DATA_AUDIT_INVALID: {err}")
                return
            if bar_pair is not None:
                bar_rate, raw_bar = bar_pair
                if ceil_rate < bar_rate - 1e-9:
                    errors.append(
                        f"DATA_TEACHER_CEILING_BELOW_BAR: {label} teacher/data ceiling "
                        f"{ceil_rate:.3f} ({raw_ceil}) < target eval bar {bar_rate:.3f} ({raw_bar})"
                    )
            elif ceil_rate <= 0.0:
                errors.append(f"DATA_TEACHER_CEILING_ZERO: {label} teacher/data ceiling is 0 ({raw_ceil})")

        if has_scalar_ceil:
            _check_ceiling("overall", raw_scalar_ceil, global_bar)
        if has_dict_ceil:
            if not isinstance(raw_dict_ceil, dict) or not raw_dict_ceil:
                errors.append("DATA_AUDIT_EMPTY: teacher_ceilings must be a non-empty JSON object")
            else:
                tc_keys = {str(k) for k in raw_dict_ceil.keys()}
                for missing_cell in sorted(set(per_cell_bars.keys()) - tc_keys):
                    errors.append(
                        f"DATA_TEACHER_CEILING_MISSING: target_eval_bars cell '{missing_cell}' has no measured ceiling in teacher_ceilings"
                    )
                for cell, raw_ceil in raw_dict_ceil.items():
                    c_str = str(cell)
                    bar_pair = per_cell_bars.get(c_str, global_bar)
                    if bar_pair is None and per_cell_bars:
                        errors.append(
                            f"DATA_TARGET_BAR_MISSING: teacher_ceilings cell '{c_str}' has no matching entry in target_eval_bars"
                        )
                    _check_ceiling(c_str, raw_ceil, bar_pair)
    elif require_complete:
        errors.append(
            "DATA_AUDIT_INCOMPLETE: missing teacher_ceiling/teacher_ceilings (provide measurement or 'N/A: <reason>')"
        )

    # 2. Stream zero-variance stomp fraction (N/A on one field NEVER suppresses a measured sibling!)
    max_stomp_frac = DEFAULT_MAX_STOMP_FRAC
    if cfg.get("max_stomp_frac") is not None:
        try:
            req_max = _parse_rate(cfg["max_stomp_frac"], "max_stomp_frac")
            if req_max > DEFAULT_MAX_STOMP_FRAC + 1e-9:
                errors.append(
                    f"DATA_THRESHOLD_OVERRIDE_LOOSENED: max_stomp_frac={req_max:.3f} > canonical ceiling {DEFAULT_MAX_STOMP_FRAC:.3f}"
                )
            else:
                max_stomp_frac = req_max
        except ValueError as err:
            errors.append(f"DATA_AUDIT_INVALID: {err}")

    raw_stomp_frac = cfg.get("stream_stomp_frac")
    raw_stream_cells = cfg.get("stream_cells")
    stomp_frac_na = _is_valid_na(raw_stomp_frac)
    stream_cells_na = _is_valid_na(raw_stream_cells)
    has_stomp_frac = raw_stomp_frac is not None and not stomp_frac_na
    has_stream_cells = raw_stream_cells is not None and not stream_cells_na

    if (stomp_frac_na or stream_cells_na) and not (has_stomp_frac or has_stream_cells):
        substantive_sections += 1
    elif has_stomp_frac or has_stream_cells:
        substantive_sections += 1
        if has_stomp_frac:
            try:
                stomp_frac = _parse_rate(raw_stomp_frac, "stream_stomp_frac")
                if stomp_frac > max_stomp_frac + 1e-9:
                    errors.append(
                        f"DATA_STREAM_STOMP_EXCESS: zero-variance stomp fraction {stomp_frac:.3f} > max {max_stomp_frac:.3f} "
                        "(cap >=95%/<=5% training cells to <=10% wakes before algo contrasts)"
                    )
            except ValueError as err:
                errors.append(f"DATA_AUDIT_INVALID: {err}")

        if has_stream_cells:
            if not isinstance(raw_stream_cells, list) or not raw_stream_cells:
                errors.append("DATA_AUDIT_EMPTY: stream_cells must be a non-empty list")
            else:
                total_w = 0.0
                stomp_w = 0.0
                stomp_names: list[str] = []
                for idx, cell in enumerate(raw_stream_cells):
                    if not isinstance(cell, dict):
                        errors.append(f"DATA_AUDIT_INVALID: stream_cells[{idx}] must be an object")
                        continue
                    cname = str(cell.get("name") or f"cell#{idx}")
                    try:
                        raw_w = cell.get("weight")
                        if raw_w is None:
                            raw_w = cell.get("wakes", cell.get("n_fights"))
                        if raw_w is None and isinstance(cell.get("win_rate"), str) and "/" in cell["win_rate"]:
                            _, raw_w = _parse_score_str(cell["win_rate"].strip())
                        if raw_w is None:
                            errors.append(
                                f"DATA_STREAM_CELL_WEIGHT_MISSING: stream_cells[{cname}] must declare training-stream "
                                "weight, wakes, n_fights, or 'k/n' win_rate"
                            )
                            continue
                        w = _parse_finite_float(raw_w, f"stream_cells[{cname}].weight")
                        if w <= 0.0:
                            raise ValueError(f"stream_cells[{cname}].weight must be > 0")
                        eps = DEFAULT_STOMP_EPS
                        if cell.get("stomp_eps") is not None:
                            eps = _parse_rate(cell["stomp_eps"], f"stream_cells[{cname}].stomp_eps")
                            if eps < DEFAULT_STOMP_EPS - 1e-9 or eps > MAX_STOMP_EPS + 1e-9:
                                errors.append(
                                    f"DATA_THRESHOLD_OVERRIDE_LOOSENED: stream_cells[{cname}].stomp_eps={eps:.3f} "
                                    f"outside allowed [{DEFAULT_STOMP_EPS:.2f}, {MAX_STOMP_EPS:.2f}]"
                                )
                                eps = DEFAULT_STOMP_EPS
                        wr_stomp: bool | None = None
                        if cell.get("win_rate") is not None:
                            wr = _parse_rate(cell["win_rate"], f"stream_cells[{cname}].win_rate")
                            wr_stomp = wr >= 1.0 - eps - 1e-9 or wr <= eps + 1e-9
                        if "zero_variance" in cell and cell["zero_variance"] is not None:
                            zv = _parse_strict_bool(cell["zero_variance"], f"stream_cells[{cname}].zero_variance")
                            if not zv and wr_stomp is True:
                                errors.append(
                                    f"DATA_AUDIT_INVALID: stream_cells[{cname}].zero_variance=false contradicts stomp win_rate"
                                )
                                is_stomp = True
                            else:
                                is_stomp = zv or bool(wr_stomp)
                        elif wr_stomp is not None:
                            is_stomp = wr_stomp
                        else:
                            raise ValueError(f"stream_cells[{cname}] requires win_rate or zero_variance")
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")
                        continue
                    total_w += w
                    if is_stomp:
                        stomp_w += w
                        stomp_names.append(cname)
                if total_w > 0.0 and (stomp_w / total_w) > max_stomp_frac + 1e-9:
                    errors.append(
                        f"DATA_STREAM_STOMP_EXCESS: weighted stomp cell fraction {stomp_w / total_w:.3f} "
                        f"> max {max_stomp_frac:.3f} (stomp cells: {', '.join(stomp_names)}; cap to <=10% wakes)"
                    )
    elif require_complete:
        errors.append(
            "DATA_AUDIT_INCOMPLETE: missing stream_stomp_frac/stream_cells (provide measurement or 'N/A: <reason>')"
        )

    # 3. Architecture-relevant feature & action support
    default_min_density = DEFAULT_MIN_FEATURE_DENSITY
    if cfg.get("min_feature_density") is not None:
        try:
            req_d = _parse_rate(cfg["min_feature_density"], "min_feature_density")
            if req_d < DEFAULT_MIN_FEATURE_DENSITY - 1e-12:
                errors.append(
                    f"DATA_THRESHOLD_OVERRIDE_LOOSENED: min_feature_density={req_d:.4%} < canonical floor {DEFAULT_MIN_FEATURE_DENSITY:.2%}"
                )
            else:
                default_min_density = req_d
        except ValueError as err:
            errors.append(f"DATA_AUDIT_INVALID: {err}")

    def _audit_support(raw_block: Any, block_label: str, *, numeric_as_wakes: bool) -> None:
        for name, item in _iter_named_entries(raw_block, block_label, errors):
            lever = ""
            reachable = True
            density_raw: Any = None
            min_density = default_min_density
            offered_raw: Any = None
            min_offered = DEFAULT_MIN_OFFERED_WAKES
            executed_raw: Any = None
            if isinstance(item, dict):
                if not item:
                    errors.append(f"DATA_AUDIT_EMPTY: {block_label}.{name} cannot be empty")
                    continue
                lever = str(item.get("lever") or "").strip()
                if "reachable" in item:
                    try:
                        reachable = _parse_strict_bool(item["reachable"], f"{block_label}.{name}.reachable")
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")
                density_raw = item.get("density")
                if item.get("min_density") is not None:
                    try:
                        req_md = _parse_rate(item["min_density"], f"{block_label}.{name}.min_density")
                        if req_md < DEFAULT_MIN_FEATURE_DENSITY - 1e-12:
                            errors.append(
                                f"DATA_THRESHOLD_OVERRIDE_LOOSENED: {block_label}.{name}.min_density={req_md:.4%} "
                                f"< canonical floor {DEFAULT_MIN_FEATURE_DENSITY:.2%}"
                            )
                        else:
                            min_density = req_md
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")
                offered_raw = item.get("offered_wakes")
                if item.get("min_offered_wakes") is not None:
                    try:
                        req_mo = _parse_nonneg_int(item["min_offered_wakes"], f"{block_label}.{name}.min_offered_wakes")
                        if req_mo < DEFAULT_MIN_OFFERED_WAKES:
                            errors.append(
                                f"DATA_THRESHOLD_OVERRIDE_LOOSENED: {block_label}.{name}.min_offered_wakes={req_mo} "
                                f"< canonical floor {DEFAULT_MIN_OFFERED_WAKES}"
                            )
                        else:
                            min_offered = req_mo
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")
                executed_raw = item.get("executed")
                if density_raw is None and offered_raw is None and "reachable" not in item:
                    errors.append(
                        f"DATA_AUDIT_EMPTY: {block_label}.{name} must measure density, offered_wakes, or reachable"
                    )
            elif numeric_as_wakes:
                offered_raw = item
            else:
                density_raw = item

            lever_note = f" (lever: {lever})" if lever else ""
            if not reachable:
                errors.append(f"DATA_AFFORDANCE_UNREACHABLE: '{name}' is unreachable in engine/sim{lever_note}")
            if offered_raw is not None:
                try:
                    offered = _parse_nonneg_int(offered_raw, f"{block_label}.{name}.offered_wakes")
                    if offered < min_offered:
                        errors.append(
                            f"DATA_ACTION_SUPPORT_ZERO: '{name}' has offered_wakes={offered} < min {min_offered}{lever_note}"
                        )
                    elif executed_raw is not None:
                        executed = _parse_nonneg_int(executed_raw, f"{block_label}.{name}.executed")
                        if offered > 0 and executed == 0:
                            errors.append(
                                f"DATA_ACTION_ZERO_EXECUTIONS: '{name}' had {offered} offered wakes "
                                f"but 0 executions{lever_note} — head/data support is unexercised"
                            )
                except ValueError as err:
                    errors.append(f"DATA_AUDIT_INVALID: {err}")
            if density_raw is not None:
                try:
                    density = _parse_rate(density_raw, f"{block_label}.{name}.density")
                    if density == 0.0:
                        errors.append(
                            f"DATA_FEATURE_SUPPORT_ZERO: '{name}' support density=0.0000%{lever_note}"
                        )
                    elif density < min_density - 1e-12:
                        errors.append(
                            f"DATA_FEATURE_SUPPORT_STARVED: '{name}' support density={density:.4%} "
                            f"< min {min_density:.2%}{lever_note}"
                        )
                except ValueError as err:
                    errors.append(f"DATA_AUDIT_INVALID: {err}")

    support_present = cfg.get("feature_support") is not None or cfg.get("action_support") is not None
    if support_present:
        substantive_sections += 1
        if cfg.get("feature_support") is not None and not _is_valid_na(cfg["feature_support"]):
            _audit_support(cfg["feature_support"], "feature_support", numeric_as_wakes=False)
        if cfg.get("action_support") is not None and not _is_valid_na(cfg["action_support"]):
            _audit_support(cfg["action_support"], "action_support", numeric_as_wakes=True)
    elif require_complete:
        errors.append(
            "DATA_AUDIT_INCOMPLETE: missing feature_support/action_support (provide measurement or 'N/A: <reason>')"
        )

    # 4. Prior-anchor confounder
    if cfg.get("prior_anchor") is not None:
        substantive_sections += 1
        pa = cfg["prior_anchor"]
        if not _is_valid_na(pa):
            if not isinstance(pa, dict) or not pa:
                errors.append("DATA_AUDIT_INVALID: prior_anchor must be a non-empty JSON object or 'N/A: <reason>'")
            else:
                kl_val: float | None = None
                if pa.get("kl_coef") is not None:
                    try:
                        kl_val = _parse_finite_float(pa["kl_coef"], "prior_anchor.kl_coef")
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")

                active = True
                if "active" in pa and pa["active"] is not None:
                    try:
                        active = _parse_strict_bool(pa["active"], "prior_anchor.active")
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")
                elif kl_val is not None:
                    active = kl_val > 0.0

                if not active and kl_val is not None and kl_val > 0.0:
                    errors.append(
                        f"DATA_AUDIT_INVALID: prior_anchor.active=false contradicts positive kl_coef={kl_val}"
                    )
                    active = True

                max_lag_pp = DEFAULT_MAX_PRIOR_LAG_PP
                if pa.get("max_lag_pp") is not None:
                    try:
                        req_lag = _parse_finite_float(pa["max_lag_pp"], "prior_anchor.max_lag_pp")
                        if req_lag < 0.0:
                            raise ValueError("prior_anchor.max_lag_pp must be >= 0")
                        if req_lag > DEFAULT_MAX_PRIOR_LAG_PP + 1e-9:
                            errors.append(
                                f"DATA_THRESHOLD_OVERRIDE_LOOSENED: prior_anchor.max_lag_pp={req_lag:.1f}pp "
                                f"> canonical ceiling {DEFAULT_MAX_PRIOR_LAG_PP:.1f}pp"
                            )
                        else:
                            max_lag_pp = req_lag
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")

                has_control = False
                if "has_ema_or_self_distill_control" in pa and pa["has_ema_or_self_distill_control"] is not None:
                    try:
                        has_control = _parse_strict_bool(
                            pa["has_ema_or_self_distill_control"], "prior_anchor.has_ema_or_self_distill_control"
                        )
                    except ValueError as err:
                        errors.append(f"DATA_AUDIT_INVALID: {err}")

                pairs: list[tuple[str, Any, Any]] = []
                if pa.get("anchor_wr") is not None or pa.get("online_wr") is not None:
                    if pa.get("anchor_wr") is None or pa.get("online_wr") is None:
                        errors.append("DATA_AUDIT_INVALID: prior_anchor requires both anchor_wr and online_wr")
                    else:
                        pairs.append(("overall", pa["anchor_wr"], pa["online_wr"]))
                if pa.get("anchor_cell_wr") is not None or pa.get("online_cell_wr") is not None:
                    a_cells = pa.get("anchor_cell_wr")
                    o_cells = pa.get("online_cell_wr")
                    if not isinstance(a_cells, dict) or not isinstance(o_cells, dict) or not a_cells or not o_cells:
                        errors.append(
                            "DATA_AUDIT_INVALID: prior_anchor.anchor_cell_wr and online_cell_wr must be non-empty objects"
                        )
                    else:
                        a_keys = {str(k) for k in a_cells.keys()}
                        o_keys = {str(k) for k in o_cells.keys()}
                        if a_keys != o_keys:
                            only_a = sorted(a_keys - o_keys)
                            only_o = sorted(o_keys - a_keys)
                            errors.append(
                                f"DATA_PRIOR_ANCHOR_CELL_MISMATCH: anchor_cell_wr and online_cell_wr keys differ "
                                f"(anchor_only={only_a}, online_only={only_o})"
                            )
                        for cell in sorted(a_keys & o_keys):
                            pairs.append((cell, a_cells[cell], o_cells[cell]))

                if active:
                    if not pairs:
                        errors.append(
                            "DATA_AUDIT_EMPTY: active prior_anchor must compare anchor_wr/online_wr or anchor_cell_wr/online_cell_wr"
                        )
                    for cell, raw_a, raw_o in pairs:
                        try:
                            a_rate = _parse_rate(raw_a, f"prior_anchor.anchor[{cell}]")
                            o_rate = _parse_rate(raw_o, f"prior_anchor.online[{cell}]")
                        except ValueError as err:
                            errors.append(f"DATA_AUDIT_INVALID: {err}")
                            continue
                        lag_pp = (o_rate - a_rate) * 100.0
                        if lag_pp > max_lag_pp + 1e-9:
                            if not has_control:
                                errors.append(
                                    f"DATA_PRIOR_ANCHOR_CONFOUNDER: KL/prior anchor lags online RL on "
                                    f"'{cell}' by {lag_pp:.1f}pp (anchor={a_rate:.3f}, online={o_rate:.3f}, "
                                    f"limit={max_lag_pp:.1f}pp) without an EMA/self-distillation control"
                                )
                            else:
                                warnings.append(
                                    f"DATA_PRIOR_ANCHOR_LAG_CONTROLLED: prior anchor lags online RL on "
                                    f"'{cell}' by {lag_pp:.1f}pp (EMA/self-distillation control declared)"
                                )
    elif require_complete:
        errors.append(
            "DATA_AUDIT_INCOMPLETE: missing prior_anchor (provide measurement or 'N/A: <reason>')"
        )

    # 5 & 6. Top-level verdict/compute/manipulation/regime_validity + graveyard/ledger entries
    if _audit_verdict_record(cfg, "top_level", errors, warnings, parent_tier=tier, is_ledger_entry=False):
        substantive_sections += 1

    for list_key in ("graveyard_entries", "ledger_entries"):
        if cfg.get(list_key) is None:
            continue
        substantive_sections += 1
        entries = cfg[list_key]
        if not isinstance(entries, list) or not entries:
            errors.append(f"DATA_AUDIT_EMPTY: {list_key} must be a non-empty list of entry objects")
            continue
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                errors.append(f"DATA_AUDIT_INVALID: {list_key}[{idx}] must be an object")
                continue
            eid = str(entry.get("id") or entry.get("name") or f"#{idx}")
            _audit_verdict_record(entry, f"{list_key}[{eid}]", errors, warnings, parent_tier=tier, is_ledger_entry=True)

    if substantive_sections == 0 and not errors:
        errors.append(
            "DATA_AUDIT_EMPTY: data_audit contains no substantive measurements or verdicts "
            "(bare regime_validity or is_graveyard_kill=false alone is not a clean audit)"
        )

    # Tier='SCREEN' (R0/R1 non-paralytic dev probes): downgrade non-structural screen thresholds to warnings
    # while preserving hard blocks on structural invalidity and SCREEN->Graveyard attempts.
    if tier == "SCREEN" and errors:
        kept: list[str] = []
        for err in errors:
            code = err.split(":", 1)[0].strip() if ":" in err else ""
            if code in _SCREEN_SOFT_CODES:
                warnings.append(f"SCREEN_ADVISORY: {err}")
            else:
                kept.append(err)
        errors = kept

    # run_purpose='substrate_fix': downgrade substrate blockers to warnings (surfaced by hook advisory).
    if substrate_fix_valid and errors:
        kept_errors: list[str] = []
        for err in errors:
            code = err.split(":", 1)[0].strip() if ":" in err else ""
            if code in _SUBSTRATE_EXEMPT_CODES:
                warnings.append(f"SUBSTRATE_FIX_EXEMPT({cfg['fix_target'].strip()}): {err}")
            else:
                kept_errors.append(err)
        errors = kept_errors

    return errors, warnings
