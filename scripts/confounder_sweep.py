#!/usr/bin/env python3
"""confounder_sweep.py — Proactive Cross-Vertical Confounder Sweep across active projects.

$0 deterministic pass by default across 7 orthogonal verticals:
  1. data_support          (data_audit blockers, 0%-ceiling cells, diag cell saturation, 0-LoS eval gaps)
  2. compute_cadence       (over-sharpening p05_logp < -10, negative critic ValEV, low eval roots, stale receipts >48h)
  3. eval_verifier         (checkpoint_gate FAIL, seen-vs-heldout dissociation, unresolved preregs >48h, evidence integrity)
  4. affordance_sim        (0-eligible action heads in history.json, opp-used dead buttons, stoch dead tokens, wall-wedge/idle)
  5. arch_representation   (memory horizon gap, 0 occluded memory probe wakes, GRU<static scene, feature support starvation)
  6. infra_disk_worktrees  (low disk headroom, stale linked git worktrees via worktree_gc.idle_age_days)
  7. epistemics_graveyard  (EXPERIMENTS.jsonl & mission-state Graveyard regime_validity coverage, stale frontier >7d)

Reports explicit per-project, per-vertical coverage (`measured` vs `not_measured`) so unmeasured
repos never masquerade as a clean sweep. Tracks `delta.new_high_count` against the prior state file
so scheduled `pulse` ticks alert loudly on NEW high-severity confounders without repeating standing noise.

Optional `--redteam` mode feeds a compact cross-vertical digest into
`llmx chat --subscription --lean -m claude-fable-5-2 -e high --timeout 1800`
using an atomic temp output path so stale files can never be re-certified.
"""
# Gov-ID: tool:confounder-sweep
# goal: catch data/compute/eval/affordance/representation/infra/graveyard confounders across active projects before algo tuning or graveyard kills
# verifier: scripts/tests/test_confounder_sweep.py
# blast_radius: local
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
HOOKS_DIR = SCRIPTS_DIR / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from data_audit_lib import (  # noqa: E402
    KILL_VERDICTS,
    VALID_REGIME_TAGS,
    VOID_VERDICTS,
    audit_data_confounders_split,
)

VERTICALS: tuple[str, ...] = (
    "data_support",
    "compute_cadence",
    "eval_verifier",
    "affordance_sim",
    "arch_representation",
    "infra_disk_worktrees",
    "epistemics_graveyard",
)

_STOMP_EXEMPT_CELL_RE = re.compile(
    r"(?:^|_)(?:st|standstill|noop|trivial|passive|sanity|smoke)(?:_|$)", re.IGNORECASE
)
_GRAVEYARD_LINE_RE = re.compile(
    r"^\s*[-*]?\s*(?:\*\*Graveyard:\*\*|\*\*Graveyard\*\*:|Graveyard:)\s*(.+)$",
    re.IGNORECASE,
)
_GRAVEYARD_HEADING_RE = re.compile(r"^\s*#{1,4}\s+Graveyard\b", re.IGNORECASE)
_ANY_HEADING_RE = re.compile(r"^\s*#{1,4}\s+\S")
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.+)$")
_REGIME_TAG_RE = re.compile(r"\b(?:MECHANISTIC|REGIME_BOUND|VOID_CONFOUNDED)\b")
_RECEIPT_REF_RE = re.compile(
    r"(?:\b[0-9a-f]{7,40}\b|EXPERIMENTS\.jsonl|receipt|\.json\b|\.md\b|\b(?:doe|wave\d|b\d|e\d)[-_a-z0-9]*\b|#\d+)",
    re.IGNORECASE,
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CHAMP_KEY_RE = re.compile(r"^(.+?)(?:_champ_wr|_champion_wr)$")

DEFAULT_PREREG_GRACE_HOURS = 48.0
DEFAULT_RECEIPT_MAX_AGE_HOURS = 48.0
DEFAULT_FRONTIER_MAX_DAYS = 7.0
DEFAULT_WORKTREE_IDLE_HOURS = 24.0
DEFAULT_RECENT_LEDGER_DAYS = 14
DEFAULT_REDTEAM_MODEL = "claude-fable-5-2"
DEFAULT_REDTEAM_EFFORT = "high"
DEFAULT_REDTEAM_TIMEOUT_S = 1800
MAX_DIGEST_BYTES = 24_000
MAX_RECEIPTS_PER_PROJECT = 3
MAX_JSON_BYTES = 16 * 1024 * 1024

_DATA_AUDIT_VERTICAL_MAP = {
    "DATA_AFFORDANCE_UNREACHABLE": "affordance_sim",
    "DATA_ACTION_SUPPORT_ZERO": "affordance_sim",
    "DATA_ACTION_NEVER_EXECUTED": "affordance_sim",
    "DATA_FEATURE_SUPPORT_STARVED": "arch_representation",
    "DATA_EFFECTIVE_SAMPLE_MISMATCH": "compute_cadence",
    "DATA_COMPUTE_TRUNCATED_KILL": "compute_cadence",
    "DATA_KILL_ON_RISING_CURVE": "compute_cadence",
    "DATA_MISSING_LEVER_CLASS": "compute_cadence",
    "DATA_INVALID_LEVER_CLASS": "compute_cadence",
    "DATA_MISSING_REGIME_VALIDITY": "epistemics_graveyard",
    "DATA_INVALID_REGIME_VALIDITY": "epistemics_graveyard",
}

REDTEAM_PROMPT = (
    "Across all verticals and active projects in this digest, what might be silently screwed, "
    "data/compute confounded, affordance-starved, eval-overfit, or sitting in a false graveyard? "
    "Ground every point in concrete project/file/metric numbers from the digest (never invent files). "
    "Rank the top 5 highest-leverage blind spots, classify severity (HIGH/MED), and give the "
    "cheapest $0 falsification check for each."
)


def _utc_now(now_ts: float | None = None) -> str:
    ts = time.time() if now_ts is None else now_ts
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    iso = raw.strip()
    if iso.endswith(("Z", "z")):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def _safe_load_json_any(path: Path) -> Any:
    try:
        if not path.is_file() or path.stat().st_size > MAX_JSON_BYTES:
            return None
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError):
        return None


def _safe_load_json(path: Path) -> dict[str, Any] | None:
    parsed = _safe_load_json_any(path)
    return parsed if isinstance(parsed, dict) else None


def _sha256_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65_536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _finding(
    project: str,
    vertical: str,
    severity: str,
    code: str,
    summary: str,
    evidence: str,
    cheapest_check: str,
) -> dict[str, str]:
    assert vertical in VERTICALS, f"unknown vertical: {vertical}"
    assert severity in ("high", "med", "low"), f"unknown severity: {severity}"
    return {
        "project": project,
        "vertical": vertical,
        "severity": severity,
        "code": code,
        "summary": summary,
        "evidence": evidence,
        "cheapest_check": cheapest_check,
    }


def _dedup_key(f: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Deduplication key: includes summary so distinct failing cells/features in one file are preserved."""
    return (
        str(f.get("project") or ""),
        str(f.get("vertical") or ""),
        str(f.get("code") or ""),
        str(f.get("evidence") or ""),
        str(f.get("summary") or ""),
    )


def _delta_key(f: dict[str, Any]) -> tuple[str, str, str, str]:
    """Stable delta key (excludes fluctuating numbers in summary so disk GiB / row counts never re-alert daily)."""
    return (
        str(f.get("project") or ""),
        str(f.get("vertical") or ""),
        str(f.get("code") or ""),
        str(f.get("evidence") or ""),
    )


def _find_experiment_ledgers(repo: Path) -> list[Path]:
    found: list[Path] = []
    direct = repo / "EXPERIMENTS.jsonl"
    if direct.is_file():
        found.append(direct)
    try:
        for child in sorted(repo.iterdir()):
            if child.name.startswith(".") or not child.is_dir():
                continue
            cand = child / "EXPERIMENTS.jsonl"
            if cand.is_file():
                found.append(cand)
    except OSError:
        pass
    return found


def _find_prereg_files(repo: Path) -> list[Path]:
    out: list[Path] = []
    for rel in (
        Path(".claude") / "plans" / "prereg_predictions.jsonl",
        Path("prereg_predictions.jsonl"),
        Path("plans") / "prereg_predictions.jsonl",
    ):
        p = repo / rel
        if p.is_file():
            out.append(p)
    return out


def _find_canonical_manifest(repo: Path) -> Path | None:
    for rel in (Path("tools") / "canonical_tools.json", Path(".claude") / "canonical-tools.json"):
        p = repo / rel
        if p.is_file():
            return p
    return None


def _default_cache_root() -> Path:
    return Path(os.environ.get("ML_DIAG_CACHE_DIR", str(Path.home() / ".cache"))).expanduser()


def _find_diag_receipts(repo: Path, project: str, cache_root: Path) -> list[Path]:
    dirs = [
        cache_root / project,
        repo / ".claude" / "cache",
        repo / ".cache",
    ]
    found: list[tuple[float, Path]] = []
    seen: set[Path] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            with os.scandir(d) as it:
                for entry in it:
                    if not (entry.name.startswith("diag-receipt-") and entry.name.endswith(".json")):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        p = Path(entry.path).resolve()
                        if p in seen:
                            continue
                        seen.add(p)
                        found.append((entry.stat().st_mtime, p))
                    except OSError:
                        continue
        except OSError:
            continue
    found.sort(key=lambda item: (item[0], str(item[1])), reverse=True)
    return [p for _, p in found[:MAX_RECEIPTS_PER_PROJECT]]


def _find_preflight_files(repo: Path) -> list[Path]:
    out: list[Path] = []
    for rel in (
        Path("preflight.json"),
        Path(".claude") / "preflight.json",
        Path("data_audit.json"),
        Path(".claude") / "data_audit.json",
    ):
        p = repo / rel
        if p.is_file():
            out.append(p)
    return out


def discover_active_projects(
    projects_root: Path,
    *,
    cache_root: Path,
    project_filter: str | None = None,
) -> list[tuple[str, Path]]:
    """Discover active project repos under `projects_root` (fast depth-1/2 scan)."""
    if project_filter:
        cand = Path(project_filter).expanduser()
        if cand.is_dir():
            resolved = cand.resolve()
            return [(resolved.name, resolved)]
        named = projects_root / project_filter
        if named.is_dir():
            return [(named.name, named.resolve())]
        return []

    if not projects_root.is_dir():
        return []

    selected: list[tuple[str, Path]] = []
    try:
        children = sorted(projects_root.iterdir())
    except OSError:
        return []

    for child in children:
        if child.name.startswith(".") or not child.is_dir():
            continue
        if not (child / ".git").exists():
            continue
        name = child.name
        has_signal = (
            (child / ".claude" / "mission-state.md").is_file()
            or bool(_find_experiment_ledgers(child))
            or _find_canonical_manifest(child) is not None
            or bool(_find_prereg_files(child))
            or bool(_find_preflight_files(child))
            or bool(_find_diag_receipts(child, name, cache_root))
        )
        if has_signal:
            selected.append((name, child.resolve()))
    return selected


def _audit_embedded_data_audit(
    project: str,
    source_label: str,
    data_audit: Any,
    findings: list[dict[str, str]],
    measured: set[str],
) -> None:
    measured.add("data_support")
    errors, warnings = audit_data_confounders_split(data_audit)
    for err in errors:
        code = err.split(":", 1)[0].strip() if ":" in err else "DATA_AUDIT_ERROR"
        vertical = _DATA_AUDIT_VERTICAL_MAP.get(code, "data_support")
        measured.add(vertical)
        findings.append(
            _finding(
                project,
                vertical,
                "high",
                code,
                err,
                source_label,
                f"ml-ladder/scripts/preflight_check.py --check-data-confounders {source_label}",
            )
        )
    for warn in warnings:
        code = warn.split(":", 1)[0].strip() if ":" in warn else "DATA_AUDIT_WARN"
        vertical = _DATA_AUDIT_VERTICAL_MAP.get(code, "data_support")
        measured.add(vertical)
        findings.append(
            _finding(
                project,
                vertical,
                "low",
                code,
                warn,
                source_label,
                f"Review controlled confounder warning in {source_label}",
            )
        )


def _scan_sibling_history(
    project: str,
    diag_path: Path,
    findings: list[dict[str, str]],
    measured: set[str],
) -> None:
    """Inspect sibling `history.json` next to `diagnose_scan.json` for 0-eligible action heads."""
    hist_path = diag_path.parent / "history.json"
    rows = _safe_load_json_any(hist_path)
    if not isinstance(rows, list) or len(rows) < 3:
        return
    dict_rows = [r for r in rows if isinstance(r, dict)]
    if len(dict_rows) < 3:
        return

    measured.add("affordance_sim")
    measured.add("compute_cadence")

    elig_totals: dict[str, float] = {}
    elig_counts: dict[str, int] = {}
    for r in dict_rows:
        for k, v in r.items():
            if not str(k).startswith("eligible_n_"):
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                head = str(k)[len("eligible_n_") :]
                elig_totals[head] = elig_totals.get(head, 0.0) + float(v)
                elig_counts[head] = elig_counts.get(head, 0) + 1

    zero_heads = sorted(
        (head, elig_counts[head])
        for head, total in elig_totals.items()
        if elig_counts.get(head, 0) >= 3 and total == 0.0
    )
    if zero_heads:
        desc = ", ".join(f"{head} ({cnt}/{len(dict_rows)} observed iters)" for head, cnt in zero_heads)
        findings.append(
            _finding(
                project,
                "affordance_sim",
                "high",
                "ZERO_ELIGIBLE_ACTION_HEAD_HISTORY",
                f"Action head(s) had 0 eligible samples across observed training iters: {desc}",
                str(hist_path),
                "Inspect data/curriculum coverage and affordance reachability for 0-eligible heads before comparing algos",
            )
        )


def _scan_diagnose_report(
    project: str,
    diag_path: Path,
    diag: dict[str, Any],
    findings: list[dict[str, str]],
    measured: set[str],
    *,
    p05_logp: float | None = None,
) -> None:
    rel_src = str(diag_path)

    # 1. Behavioral cells -> data_support & affordance_sim
    beh = diag.get("behavioral_by_cell")
    if isinstance(beh, dict) and beh:
        measured.add("data_support")
        measured.add("affordance_sim")
        saturated_high: list[str] = []
        zero_cells: list[str] = []
        opp_dead_hits: list[str] = []
        for cname, cdata in beh.items():
            if not isinstance(cdata, dict):
                continue
            opp_dead = cdata.get("opp_used_dead_buttons")
            if isinstance(opp_dead, list) and opp_dead:
                opp_dead_hits.append(f"{cname}:{','.join(str(x) for x in opp_dead[:4])}")
            if _STOMP_EXEMPT_CELL_RE.search(str(cname)):
                continue
            n_fights = cdata.get("n_fights")
            wr = cdata.get("win_rate")
            if (
                isinstance(n_fights, int)
                and not isinstance(n_fights, bool)
                and n_fights >= 16
                and isinstance(wr, (int, float))
                and not isinstance(wr, bool)
            ):
                if wr >= 0.95:
                    saturated_high.append(f"{cname}={wr:.2f} (n={n_fights})")
                elif wr <= 0.05:
                    zero_cells.append(f"{cname}={wr:.2f} (n={n_fights})")

        if saturated_high:
            findings.append(
                _finding(
                    project,
                    "data_support",
                    "med",
                    "DIAG_CELL_SATURATED",
                    f"Diagnostic eval cell(s) saturated at >=95% WR (verify training-stream weight is not diluted): {', '.join(saturated_high)}",
                    rel_src,
                    "Check training-stream cell weights/PFSP allocation so saturated matchups do not waste rollout budget",
                )
            )
        if zero_cells:
            findings.append(
                _finding(
                    project,
                    "data_support",
                    "high",
                    "CELL_ZERO_CEILING",
                    f"Core matchup cell(s) at <=5% win rate (n>=16): {', '.join(zero_cells)}",
                    rel_src,
                    "Measure teacher/positive-control ceiling on those cells before tuning RL/BC",
                )
            )
        if opp_dead_hits:
            findings.append(
                _finding(
                    project,
                    "affordance_sim",
                    "high",
                    "OPP_USED_DEAD_BUTTONS",
                    f"Opponent uses buttons the learner never presses: {'; '.join(opp_dead_hits[:4])}",
                    rel_src,
                    "Check legality/action mask and teacher coverage for opponent-used abilities",
                )
            )

    # 2. Critic health -> compute_cadence
    critic = diag.get("critic")
    if isinstance(critic, dict):
        val_ev = critic.get("val_ev")
        n_wakes = critic.get("n_wakes")
        if isinstance(val_ev, (int, float)) and not isinstance(val_ev, bool):
            measured.add("compute_cadence")
            if val_ev < 0.0:
                mean_v = critic.get("mean_v")
                mean_ret = critic.get("mean_ret")
                findings.append(
                    _finding(
                        project,
                        "compute_cadence",
                        "high",
                        "CRITIC_NEGATIVE_EXPLAINED_VARIANCE",
                        f"Critic ValEV is negative ({val_ev:.3f}; mean_v={mean_v}, mean_ret={mean_ret}) — value baseline is worse than mean return",
                        rel_src,
                        "Audit critic update cadence, target scale, and rollout return variance at $0",
                    )
                )
            elif (
                val_ev > 0.995
                and isinstance(n_wakes, int)
                and n_wakes >= 100
                and p05_logp is not None
                and p05_logp < -10.0
            ):
                findings.append(
                    _finding(
                        project,
                        "compute_cadence",
                        "med",
                        "CRITIC_COLLAPSE_SUSPECT_EV",
                        f"Critic ValEV={val_ev:.4f} paired with p05_logp={p05_logp:.2f} — check for actor collapse",
                        rel_src,
                        "Inspect policy entropy and per-cell outcome variance",
                    )
                )

    # 3. Mech interp -> eval_verifier, affordance_sim, arch_representation, data_support
    mi = diag.get("mech_interp")
    if isinstance(mi, dict):
        cg = mi.get("checkpoint_gate")
        if isinstance(cg, dict):
            measured.add("eval_verifier")
            measured.add("affordance_sim")
            if str(cg.get("status") or "").upper() == "FAIL":
                flags = cg.get("flags") if isinstance(cg.get("flags"), list) else []
                findings.append(
                    _finding(
                        project,
                        "eval_verifier",
                        "high",
                        "CHECKPOINT_GATE_FAIL",
                        f"checkpoint_gate FAIL: {', '.join(str(f) for f in flags[:6]) or 'no flags listed'}",
                        rel_src,
                        "Inspect diagnose_scan.json checkpoint_gate flags before chaining runs",
                    )
                )
            dead_stoch = cg.get("dead_buttons_stoch")
            if isinstance(dead_stoch, list) and len(dead_stoch) >= 3:
                findings.append(
                    _finding(
                        project,
                        "affordance_sim",
                        "med",
                        "DEAD_ACTION_TOKENS_STOCH",
                        f"{len(dead_stoch)} legal action buttons have 0 stochastic usage: {', '.join(str(x) for x in dead_stoch[:6])}",
                        rel_src,
                        "Verify whether dead buttons are absent from teacher data, masked, or unreachable",
                    )
                )

        af = mi.get("action_factors")
        if isinstance(af, dict):
            yaw = af.get("yaw_turn")
            if isinstance(yaw, dict):
                n_all = (yaw.get("all") or {}).get("n") if isinstance(yaw.get("all"), dict) else None
                n_los0 = (yaw.get("los0") or {}).get("n") if isinstance(yaw.get("los0"), dict) else None
                if isinstance(n_all, int) and n_all >= 20:
                    measured.add("data_support")
                    if n_los0 == 0:
                        findings.append(
                            _finding(
                                project,
                                "data_support",
                                "med",
                                "ZERO_OCCLUDED_EVAL_SUPPORT",
                                f"Diagnostic action_factors has 0 non-LoS wakes out of {n_all} (cannot measure pillar/LoS behavior)",
                                rel_src,
                                "Include LoS-occluded pillar states in diagnostic and training panels",
                            )
                        )

        mem = mi.get("memory")
        if isinstance(mem, dict):
            measured.add("arch_representation")
            if mem.get("memory_horizon_gap") is True:
                eff_s = mem.get("effective_horizon_s")
                findings.append(
                    _finding(
                        project,
                        "arch_representation",
                        "high",
                        "MEMORY_HORIZON_GAP",
                        f"Memory horizon gap flagged (effective_horizon_s={eff_s}s) — temporal state decays faster than domain mechanics",
                        rel_src,
                        "Verify whether horizon gap is recurrent shift/decay or kl(0) reset artifact",
                    )
                )
            sbp = mem.get("state_bank_probe")
            if isinstance(sbp, dict):
                n_w = sbp.get("n_wakes")
                occ = sbp.get("occluded_wakes")
                if isinstance(n_w, int) and n_w >= 100 and occ == 0:
                    findings.append(
                        _finding(
                            project,
                            "arch_representation",
                            "med",
                            "MEMORY_PROBE_ZERO_OCCLUDED",
                            f"state_bank_probe had 0 occluded wakes across {n_w} wakes — memory readout is unmeasured under partial observability",
                            rel_src,
                            "Evaluate state_bank_probe on LoS-occluded / stealth / mid-fight reset trajectories",
                        )
                    )
                gain = sbp.get("gru_over_scene_gain_yd")
                if isinstance(gain, (int, float)) and not isinstance(gain, bool) and gain < 0.0:
                    findings.append(
                        _finding(
                            project,
                            "arch_representation",
                            "med",
                            "RECURRENT_WORSE_THAN_STATIC_SCENE",
                            f"Recurrent state_bank_probe trails static scene ({gain:+.4f} yd gain) — memory adds noise or lacks PO signal",
                            rel_src,
                            "Audit recurrent LR/routing and PO episode coverage before comparing sequence architectures",
                        )
                    )

        subch = mi.get("scene_subchannel_share")
        if isinstance(subch, dict) and len(subch) >= 4:
            measured.add("arch_representation")
            zeros = [str(k) for k, v in subch.items() if isinstance(v, (int, float)) and float(v) == 0.0]
            if len(zeros) / len(subch) >= 0.40:
                findings.append(
                    _finding(
                        project,
                        "arch_representation",
                        "low",
                        "ZERO_SUBCHANNEL_SHARE",
                        f"{len(zeros)}/{len(subch)} scene subchannels have 0.0 share ({', '.join(zeros[:6])})",
                        rel_src,
                        "Confirm zero-share channels are intentionally class-unused vs unpopulated input bugs",
                    )
                )

    # 4. Post-run digest affordance/physics checks
    prd = diag.get("post_run_digest")
    if isinstance(prd, dict) and isinstance(prd.get("cells"), dict):
        measured.add("affordance_sim")
        bad_phys: list[str] = []
        for cname, cdata in prd["cells"].items():
            if not isinstance(cdata, dict):
                continue
            wedge = cdata.get("wall_wedge_s_max")
            idle = cdata.get("active_idle_s_max")
            nf = cdata.get("not_facing_rate")
            if isinstance(wedge, (int, float)) and wedge > 5.0:
                bad_phys.append(f"{cname}:wall_wedge={wedge:.1f}s")
            if isinstance(idle, (int, float)) and idle > 10.0:
                bad_phys.append(f"{cname}:active_idle={idle:.1f}s")
            if isinstance(nf, (int, float)) and nf > 0.15:
                bad_phys.append(f"{cname}:not_facing={nf:.1%}")
        if bad_phys:
            findings.append(
                _finding(
                    project,
                    "affordance_sim",
                    "med",
                    "SIM_AFFORDANCE_DEGRADATION",
                    f"Movement/facing physics degradation in post_run_digest: {', '.join(bad_phys[:6])}",
                    rel_src,
                    "Inspect wall-slip/facing traces before attributing losses to policy optimization",
                )
            )


def _scan_receipt(
    project: str,
    repo: Path,
    receipt_path: Path,
    now_ts: float,
    findings: list[dict[str, str]],
    measured: set[str],
    *,
    is_latest: bool,
) -> None:
    measured.add("eval_verifier")
    data = _safe_load_json(receipt_path)
    if data is None:
        findings.append(
            _finding(
                project,
                "eval_verifier",
                "high",
                "CORRUPT_DIAG_RECEIPT",
                f"Diag receipt is unreadable or malformed JSON: {receipt_path.name}",
                str(receipt_path),
                "Regenerate diag receipt via canonical diagnose command",
            )
        )
        return

    if is_latest:
        cts = _parse_iso_ts(data.get("created_utc"))
        if cts is not None:
            measured.add("compute_cadence")
            age_h = (now_ts - cts) / 3600.0
            if age_h > DEFAULT_RECEIPT_MAX_AGE_HOURS:
                findings.append(
                    _finding(
                        project,
                        "compute_cadence",
                        "med",
                        "STALE_DIAG_RECEIPT",
                        f"Newest diag receipt {receipt_path.name} is {age_h:.1f}h old (> {DEFAULT_RECEIPT_MAX_AGE_HOURS:g}h)",
                        str(receipt_path),
                        "Refresh $0 diagnostics and emit a new ml-diag-receipt/2 receipt before paid launches",
                    )
                )

    if data.get("eval_roots_valid") is False:
        findings.append(
            _finding(
                project,
                "eval_verifier",
                "high",
                "EVAL_ROOTS_INVALID",
                f"Receipt {receipt_path.name} has eval_roots_valid=false",
                str(receipt_path),
                "Re-run eval on canonical non-overlapping roots",
            )
        )

    roots = data.get("verified_eval_roots")
    if isinstance(roots, int) and not isinstance(roots, bool):
        measured.add("compute_cadence")
        if roots < 8:
            findings.append(
                _finding(
                    project,
                    "compute_cadence",
                    "med",
                    "LOW_EVAL_ROOT_POWER",
                    f"Receipt {receipt_path.name} uses only verified_eval_roots={roots} (<8)",
                    str(receipt_path),
                    "Increase paired eval roots before comparing narrow deltas",
                )
            )

    if "data_audit" in data and data["data_audit"] is not None:
        _audit_embedded_data_audit(project, str(receipt_path), data["data_audit"], findings, measured)

    p05_val: float | None = None
    metrics = data.get("metrics")
    if isinstance(metrics, dict):
        measured.add("compute_cadence")
        p05 = metrics.get("p05_logp")
        if isinstance(p05, (int, float)) and not isinstance(p05, bool):
            p05_val = float(p05)
            # Match Arena diagnose.py:1322 strictly (< -10.0 fails; -10.0 passes)
            if p05_val < -10.0:
                findings.append(
                    _finding(
                        project,
                        "compute_cadence",
                        "high",
                        "POLICY_OVERSHARPENING_COLLAPSE",
                        f"Receipt {receipt_path.name} reports p05_logp={p05_val:.2f} (< -10.0 over-sharpening threshold)",
                        str(receipt_path),
                        "Check entropy floor, KL regularization, and action-head temperature before scaling",
                    )
                )

        # Seen-vs-heldout dissociation
        for k, v in metrics.items():
            m = _CHAMP_KEY_RE.match(str(k))
            if not m or not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            prefix = m.group(1)
            ho_val = None
            ho_key = ""
            for cand_k in (f"{prefix}_ho_wr", f"{prefix}_heldout_wr"):
                if cand_k in metrics and isinstance(metrics[cand_k], (int, float)) and not isinstance(metrics[cand_k], bool):
                    ho_val = float(metrics[cand_k])
                    ho_key = cand_k
                    break
            if ho_val is None:
                continue
            gap = float(v) - ho_val
            if abs(gap) > 0.20 + 1e-9:
                sev = "high" if gap > 0.25 else "med"
                direction = "seen>>heldout (deterministic-opponent overfit)" if gap > 0 else "heldout>>seen (eval skew)"
                findings.append(
                    _finding(
                        project,
                        "eval_verifier",
                        sev,
                        "SEEN_VS_HELDOUT_DISSOCIATION",
                        f"{k}={float(v):.3f} vs {ho_key}={ho_val:.3f} (gap {gap * 100:+.1f}pp: {direction})",
                        str(receipt_path),
                        "Audit opponent diversity and heldout vs champion difficulty calibration",
                    )
                )

    # Verify required evidence keys & SHA-256 digests; NEVER parse a tampered/mismatched file.
    ev = data.get("evidence")
    if not isinstance(ev, dict) or not ev:
        findings.append(
            _finding(
                project,
                "eval_verifier",
                "high",
                "RECEIPT_EVIDENCE_MISSING",
                f"Receipt {receipt_path.name} has missing or empty evidence block",
                str(receipt_path),
                "Regenerate ml-diag-receipt/2 with verified diagnose_report and eval_report digests",
            )
        )
        return

    for key in ("diagnose_report", "eval_report"):
        entry = ev.get(key)
        if not isinstance(entry, dict):
            findings.append(
                _finding(
                    project,
                    "eval_verifier",
                    "high" if is_latest else "med",
                    "RECEIPT_EVIDENCE_MISSING",
                    f"Receipt {receipt_path.name} is missing evidence.{key}",
                    str(receipt_path),
                    "Regenerate receipt with both diagnose_report and eval_report entries",
                )
            )
            continue
        raw_p = entry.get("path")
        claimed_sha = entry.get("sha256")
        if not isinstance(raw_p, str) or not raw_p.strip():
            findings.append(
                _finding(
                    project,
                    "eval_verifier",
                    "high" if is_latest else "med",
                    "RECEIPT_EVIDENCE_MISSING",
                    f"Receipt {receipt_path.name} evidence.{key}.path is empty",
                    str(receipt_path),
                    "Regenerate receipt with valid evidence file path",
                )
            )
            continue
        ep = Path(raw_p).expanduser()
        if not ep.is_absolute():
            ep = repo / ep
        if not ep.is_file():
            findings.append(
                _finding(
                    project,
                    "eval_verifier",
                    "high" if is_latest else "med",
                    "RECEIPT_EVIDENCE_MISSING",
                    f"Receipt {receipt_path.name} references missing evidence.{key}: {raw_p}",
                    str(receipt_path),
                    "Verify evidence artifact path or regenerate receipt",
                )
            )
            continue
        if not isinstance(claimed_sha, str) or not _SHA256_HEX_RE.match(claimed_sha.strip()):
            findings.append(
                _finding(
                    project,
                    "eval_verifier",
                    "high" if is_latest else "med",
                    "RECEIPT_EVIDENCE_SHA_MISSING",
                    f"Receipt {receipt_path.name} evidence.{key} lacks a valid 64-hex sha256 digest (file skipped)",
                    str(receipt_path),
                    "Regenerate ml-diag-receipt/2 with verified SHA-256 evidence digests",
                )
            )
            continue
        actual = _sha256_file(ep)
        if actual is None or actual.lower() != claimed_sha.strip().lower():
            findings.append(
                _finding(
                    project,
                    "eval_verifier",
                    "high" if is_latest else "med",
                    "RECEIPT_EVIDENCE_MISMATCH",
                    f"Receipt {receipt_path.name} evidence.{key} SHA-256 mismatch on {ep.name} (file skipped)",
                    str(receipt_path),
                    "Recompute diagnose/eval report and rewrite receipt",
                )
            )
            continue
        if key == "diagnose_report":
            diag = _safe_load_json(ep)
            if diag is not None:
                _scan_diagnose_report(project, ep, diag, findings, measured, p05_logp=p05_val)
                _scan_sibling_history(project, ep, findings, measured)


def _row_has_regime_tag(row: dict[str, Any]) -> str | None:
    """Detect regime_validity in top-level key, nested design dict, or inline [TAG] in reason (schema-safe)."""
    top = row.get("regime_validity")
    if isinstance(top, str) and top.strip() in VALID_REGIME_TAGS:
        return top.strip()
    design = row.get("design")
    if isinstance(design, dict):
        dtag = design.get("regime_validity")
        if isinstance(dtag, str) and dtag.strip() in VALID_REGIME_TAGS:
            return dtag.strip()
    reason = row.get("reason")
    if isinstance(reason, str):
        m = _REGIME_TAG_RE.search(reason)
        if m:
            return m.group(0)
    return None


def _scan_experiments_ledger(
    project: str,
    ledger_path: Path,
    now_ts: float,
    findings: list[dict[str, str]],
    measured: set[str],
) -> dict[str, int]:
    total = 0
    recent_untagged_kills = 0
    historical_untagged_kills = 0
    void_count = 0
    today = datetime.fromtimestamp(now_ts, tz=timezone.utc).date()
    try:
        lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"total": 0, "recent_untagged_kills": 0, "historical_untagged_kills": 0, "void_count": 0}

    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        total += 1
        tag = _row_has_regime_tag(row)
        if tag == "VOID_CONFOUNDED":
            void_count += 1
        status = re.sub(r"[\s-]+", "_", str(row.get("status") or "").strip().upper())
        if tag is None and (status in KILL_VERDICTS or status in VOID_VERDICTS):
            is_recent = True
            raw_d = row.get("date")
            if isinstance(raw_d, str) and len(raw_d) >= 10:
                try:
                    age_days = (today - date.fromisoformat(raw_d[:10])).days
                    is_recent = age_days <= DEFAULT_RECENT_LEDGER_DAYS
                except ValueError:
                    is_recent = True
            if is_recent:
                recent_untagged_kills += 1
            else:
                historical_untagged_kills += 1

    if total > 0:
        measured.add("epistemics_graveyard")
    if recent_untagged_kills > 0:
        findings.append(
            _finding(
                project,
                "epistemics_graveyard",
                "high",
                "LEDGER_RECENT_UNTAGGED_VERDICTS",
                f"{ledger_path.name}: {recent_untagged_kills} recent (<={DEFAULT_RECENT_LEDGER_DAYS}d) killed/retired/shelved row(s) lack a regime_validity tag",
                str(ledger_path),
                "Tag new verdicts [MECHANISTIC|REGIME_BOUND|VOID_CONFOUNDED] in reason or ledger schema (if strict v2 schema forbids extra keys, tag reason or extend schema first)",
            )
        )
    if historical_untagged_kills > 0:
        findings.append(
            _finding(
                project,
                "epistemics_graveyard",
                "med",
                "LEDGER_HISTORICAL_UNTAGGED_BACKLOG",
                f"{ledger_path.name}: {historical_untagged_kills}/{total} historical killed/retired/shelved rows predate regime_validity tagging",
                str(ledger_path),
                "Audit historical graveyard rows before citing them as universal kills",
            )
        )
    return {
        "total": total,
        "recent_untagged_kills": recent_untagged_kills,
        "historical_untagged_kills": historical_untagged_kills,
        "void_count": void_count,
    }


def _scan_mission_state(
    project: str,
    mission_path: Path,
    findings: list[dict[str, str]],
    measured: set[str],
) -> None:
    try:
        lines = mission_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    untagged: list[str] = []
    unverified_ref: list[str] = []
    total_items = 0
    in_graveyard_section = False
    for line in lines:
        if _GRAVEYARD_HEADING_RE.match(line):
            in_graveyard_section = True
            continue
        if in_graveyard_section and _ANY_HEADING_RE.match(line):
            in_graveyard_section = False

        m = _GRAVEYARD_LINE_RE.match(line)
        if m:
            body = m.group(1).strip().rstrip(".")
            if not body or body.lower() in ("none", "empty", "n/a"):
                continue
            for item in (part.strip() for part in body.split(";") if part.strip()):
                total_items += 1
                if not _REGIME_TAG_RE.search(item):
                    untagged.append(item[:40])
                if not _RECEIPT_REF_RE.search(item):
                    unverified_ref.append(item[:40])
            continue

        if in_graveyard_section:
            bm = _BULLET_RE.match(line)
            if bm:
                item = bm.group(1).strip()
                if item and item.lower() not in ("none", "empty", "n/a"):
                    total_items += 1
                    if not _REGIME_TAG_RE.search(item):
                        untagged.append(item[:40])
                    if not _RECEIPT_REF_RE.search(item):
                        unverified_ref.append(item[:40])

    if total_items > 0:
        measured.add("epistemics_graveyard")
    if untagged:
        findings.append(
            _finding(
                project,
                "epistemics_graveyard",
                "high",
                "MISSION_GRAVEYARD_UNTAGGED",
                f"mission-state.md Graveyard has {len(untagged)}/{total_items} entries without regime_validity tag (e.g. {', '.join(untagged[:4])})",
                str(mission_path),
                "Tag each Graveyard entry [MECHANISTIC], [REGIME_BOUND], or [VOID_CONFOUNDED]",
            )
        )
    if unverified_ref:
        findings.append(
            _finding(
                project,
                "epistemics_graveyard",
                "med",
                "MISSION_GRAVEYARD_UNVERIFIED_REF",
                f"mission-state.md Graveyard has {len(unverified_ref)}/{total_items} entries lacking commit/receipt/run-id provenance (e.g. {', '.join(unverified_ref[:4])})",
                str(mission_path),
                "Attach commit SHA, EXPERIMENTS.jsonl id, or receipt path to every Graveyard entry",
            )
        )


def _scan_prereg_file(
    project: str,
    prereg_path: Path,
    now_ts: float,
    findings: list[dict[str, str]],
    measured: set[str],
) -> None:
    try:
        lines = prereg_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    sealed: dict[str, float] = {}
    resolved: set[str] = set()
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        pid = str(row.get("prereg_id") or "").strip()
        if not pid:
            continue
        if row.get("outcome_utc") or row.get("realized") is not None:
            resolved.add(pid)
        elif row.get("sealed_utc"):
            ts = _parse_iso_ts(row["sealed_utc"])
            if ts is not None and (pid not in sealed or ts < sealed[pid]):
                sealed[pid] = ts

    if sealed or resolved:
        measured.add("eval_verifier")
    overdue = [
        pid for pid, ts in sorted(sealed.items())
        if pid not in resolved and (now_ts - ts) > DEFAULT_PREREG_GRACE_HOURS * 3600.0
    ]
    if overdue:
        findings.append(
            _finding(
                project,
                "eval_verifier",
                "med",
                "UNRESOLVED_PREREG_FORECAST",
                f"{len(overdue)} prereg forecast(s) sealed >48h ago without outcome row: {', '.join(overdue[:4])}",
                str(prereg_path),
                "Append outcome_utc + realized + Brier score rows to prereg_predictions.jsonl",
            )
        )


def _scan_frontier_freshness(
    project: str,
    repo: Path,
    frontier_dir: Path,
    now_ts: float,
    findings: list[dict[str, str]],
    measured: set[str],
) -> None:
    manifest_path = _find_canonical_manifest(repo)
    requires_frontier = False
    if manifest_path is not None:
        mdata = _safe_load_json(manifest_path)
        if isinstance(mdata, dict) and isinstance(mdata.get("tools"), list):
            for t in mdata["tools"]:
                if isinstance(t, dict) and "frontier" in str(t.get("name") or "").lower():
                    requires_frontier = True
                    break

    has_ml_ledger = bool(_find_experiment_ledgers(repo))
    exact_re = re.compile(rf"^(?:brief|shepard)-{re.escape(project.lower())}-(\d{{4}}-\d{{2}}-\d{{2}})\.md$", re.IGNORECASE)
    newest_ts: float | None = None
    newest_name = ""
    if frontier_dir.is_dir():
        try:
            for entry in os.scandir(frontier_dir):
                m = exact_re.match(entry.name)
                if not m:
                    continue
                try:
                    file_ts = entry.stat().st_mtime
                except OSError:
                    continue
                try:
                    name_dt = datetime.fromisoformat(m.group(1)).replace(tzinfo=timezone.utc).timestamp() + 86400.0
                    eff_ts = min(file_ts, name_dt)
                except ValueError:
                    eff_ts = file_ts
                if newest_ts is None or eff_ts > newest_ts:
                    newest_ts = eff_ts
                    newest_name = entry.name
        except OSError:
            pass

    if newest_ts is None:
        if requires_frontier or has_ml_ledger:
            measured.add("epistemics_graveyard")
            findings.append(
                _finding(
                    project,
                    "epistemics_graveyard",
                    "med",
                    "STALE_FRONTIER_SCAN",
                    f"No frontier brief/shepard scan found for '{project}' in {frontier_dir}",
                    str(frontier_dir),
                    f"Run `frontier brief --auto . && frontier shepard . --project {project}`",
                )
            )
        return

    measured.add("epistemics_graveyard")
    age_days = max(0.0, (now_ts - newest_ts) / 86400.0)
    if age_days > DEFAULT_FRONTIER_MAX_DAYS:
        findings.append(
            _finding(
                project,
                "epistemics_graveyard",
                "med",
                "STALE_FRONTIER_SCAN",
                f"Newest frontier scan ({newest_name}) is {age_days:.1f}d old (> {DEFAULT_FRONTIER_MAX_DAYS:g}d)",
                str(frontier_dir / newest_name),
                f"Run `frontier brief --auto . && frontier shepard . --project {project}`",
            )
        )


def _worktree_idle_hours(wt_path: Path, now_ts: float) -> float:
    """Measure linked worktree idle age reusing worktree_gc.idle_age_days (checks dirty files + git index/HEAD)."""
    try:
        import worktree_gc as wgc  # noqa: E402

        return float(wgc.idle_age_days(wt_path, now=now_ts)) * 24.0
    except Exception:
        try:
            return max(0.0, (now_ts - wt_path.stat().st_mtime) / 3600.0)
        except OSError:
            return 0.0


def _scan_worktrees(
    project: str,
    repo: Path,
    now_ts: float,
    findings: list[dict[str, str]],
    measured: set[str],
) -> None:
    if not (repo / ".git").exists():
        return
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if proc.returncode != 0:
        return
    measured.add("infra_disk_worktrees")

    trees: list[tuple[Path, bool]] = []
    cur_path: Path | None = None
    cur_prunable = False
    for raw_line in proc.stdout.splitlines() + [""]:
        line = raw_line.strip()
        if not line:
            if cur_path is not None:
                trees.append((cur_path, cur_prunable))
                cur_path = None
                cur_prunable = False
            continue
        if line.startswith("worktree "):
            cur_path = Path(line[len("worktree ") :].strip())
        elif line.startswith("prunable"):
            cur_prunable = True

    if len(trees) <= 1:
        return
    linked = trees[1:]
    stale: list[str] = []
    prunable = 0
    for wt_path, is_prunable in linked:
        if is_prunable or not wt_path.exists():
            prunable += 1
            stale.append(wt_path.name)
            continue
        if _worktree_idle_hours(wt_path, now_ts) > DEFAULT_WORKTREE_IDLE_HOURS:
            stale.append(wt_path.name)

    if len(stale) >= 2 or prunable >= 1:
        sev = "high" if len(stale) >= 5 else "med"
        findings.append(
            _finding(
                project,
                "infra_disk_worktrees",
                sev,
                "STALE_GIT_WORKTREES",
                f"{len(stale)} stale/prunable linked worktree(s) ({prunable} prunable, {len(linked)} total linked): {', '.join(stale[:5])}",
                str(repo),
                "Run `just -f ~/Projects/agent-infra/justfile worktree-gc` to inspect/reclaim",
            )
        )


def _scan_disk(
    projects_root: Path,
    findings: list[dict[str, str]],
    *,
    disk_usage_override: tuple[int, int, int] | None = None,
) -> dict[str, float]:
    try:
        if disk_usage_override is not None:
            total, used, free = disk_usage_override
        else:
            usage = shutil.disk_usage(projects_root if projects_root.exists() else Path.home())
            total, used, free = usage.total, usage.used, usage.free
    except OSError:
        return {}
    if total <= 0:
        return {}
    free_pct = (free / total) * 100.0
    free_gb = free / (1024**3)
    if free_pct < 10.0 or free_gb < 20.0:
        findings.append(
            _finding(
                "system",
                "infra_disk_worktrees",
                "high",
                "LOW_DISK_HEADROOM",
                f"Low disk headroom: {free_gb:.1f} GiB free ({free_pct:.1f}% of {total / (1024**3):.0f} GiB; APFS purgeable may not be counted)",
                str(projects_root),
                "Run `just worktree-gc` / `just archive-logs` before large builds or runs",
            )
        )
    elif free_pct < 15.0 or free_gb < 35.0:
        findings.append(
            _finding(
                "system",
                "infra_disk_worktrees",
                "med",
                "DISK_HEADROOM_TIGHT",
                f"Disk headroom tightening: {free_gb:.1f} GiB free ({free_pct:.1f}%)",
                str(projects_root),
                "Check worktree/cache growth with `just worktree-gc suggest`",
            )
        )
    return {"free_gb": round(free_gb, 1), "free_pct": round(free_pct, 1)}


def run_sweep(
    *,
    projects_root: Path | None = None,
    cache_root: Path | None = None,
    frontier_dir: Path | None = None,
    project_filter: str | None = None,
    now_ts: float | None = None,
    disk_usage_override: tuple[int, int, int] | None = None,
) -> dict[str, Any]:
    """Run the $0 deterministic cross-vertical confounder sweep and return a structured report."""
    ts = time.time() if now_ts is None else now_ts
    p_root = (projects_root or (Path.home() / "Projects")).expanduser()
    c_root = (cache_root or _default_cache_root()).expanduser()
    f_dir = (frontier_dir or (c_root / "frontier")).expanduser()

    projects = discover_active_projects(p_root, cache_root=c_root, project_filter=project_filter)
    findings: list[dict[str, str]] = []
    scanned_names: list[str] = []
    coverage: dict[str, dict[str, str]] = {}
    ledger_meta: dict[str, dict[str, int]] = {}

    disk_info = _scan_disk(p_root, findings, disk_usage_override=disk_usage_override)

    for proj_name, repo in projects:
        scanned_names.append(proj_name)
        measured: set[str] = set()
        if disk_info:
            measured.add("infra_disk_worktrees")

        for pf in _find_preflight_files(repo):
            pdata = _safe_load_json(pf)
            if pdata is None:
                continue
            if "data_audit" in pdata:
                _audit_embedded_data_audit(proj_name, str(pf), pdata["data_audit"], findings, measured)
            elif pf.name == "data_audit.json":
                _audit_embedded_data_audit(proj_name, str(pf), pdata, findings, measured)

        receipts = _find_diag_receipts(repo, proj_name, c_root)
        for idx, rpath in enumerate(receipts):
            _scan_receipt(proj_name, repo, rpath, ts, findings, measured, is_latest=(idx == 0))

        for ledger in _find_experiment_ledgers(repo):
            stats = _scan_experiments_ledger(proj_name, ledger, ts, findings, measured)
            ledger_meta[f"{proj_name}/{ledger.name}"] = stats

        ms = repo / ".claude" / "mission-state.md"
        if ms.is_file():
            _scan_mission_state(proj_name, ms, findings, measured)

        for pf in _find_prereg_files(repo):
            _scan_prereg_file(proj_name, pf, ts, findings, measured)

        _scan_frontier_freshness(proj_name, repo, f_dir, ts, findings, measured)
        _scan_worktrees(proj_name, repo, ts, findings, measured)

        coverage[proj_name] = {v: ("measured" if v in measured else "not_measured") for v in VERTICALS}

    sev_rank = {"high": 0, "med": 1, "low": 2}
    deduped: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str, str, str, str]] = set()
    for f in sorted(
        findings,
        key=lambda x: (sev_rank[x["severity"]], x["project"], x["vertical"], x["code"], x["summary"]),
    ):
        k = _dedup_key(f)
        if k in seen_keys:
            continue
        seen_keys.add(k)
        deduped.append(f)

    by_vertical = {v: 0 for v in VERTICALS}
    by_severity = {"high": 0, "med": 0, "low": 0}
    for f in deduped:
        by_vertical[f["vertical"]] += 1
        by_severity[f["severity"]] += 1

    total_slots = len(coverage) * len(VERTICALS)
    measured_slots = sum(
        1 for vmap in coverage.values() for state in vmap.values() if state == "measured"
    )

    return {
        "schema_version": "confounder-sweep/1",
        "generated_utc": _utc_now(ts),
        "projects_scanned": scanned_names,
        "disk": disk_info,
        "coverage": coverage,
        "coverage_summary": {
            "measured_slots": measured_slots,
            "total_slots": total_slots,
        },
        "ledger_summary": ledger_meta,
        "counts": {
            "total": len(deduped),
            "high": by_severity["high"],
            "med": by_severity["med"],
            "low": by_severity["low"],
            "by_vertical": by_vertical,
        },
        "findings": deduped,
    }


def compute_delta(report: dict[str, Any], prev_state: dict[str, Any] | None) -> dict[str, Any]:
    """Compare current HIGH findings against `prev_state` using stable keys (no summary numbers)."""
    cur_high = [f for f in (report.get("findings") or []) if f.get("severity") == "high"]
    if not isinstance(prev_state, dict) or not isinstance(prev_state.get("findings"), list):
        return {
            "baseline_present": False,
            "new_high_count": len(cur_high),
            "new_high": cur_high[:8],
        }
    prev_keys = {
        _delta_key(f)
        for f in prev_state["findings"]
        if isinstance(f, dict) and f.get("severity") == "high"
    }
    new_high = [f for f in cur_high if _delta_key(f) not in prev_keys]
    return {
        "baseline_present": True,
        "new_high_count": len(new_high),
        "new_high": new_high[:8],
    }


def _write_state_atomic(state_path: Path, report: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def render_markdown(report: dict[str, Any], *, max_bytes: int = MAX_DIGEST_BYTES) -> str:
    counts = report.get("counts") or {}
    projects = report.get("projects_scanned") or []
    disk = report.get("disk") or {}
    cov = report.get("coverage") or {}
    cov_sum = report.get("coverage_summary") or {}
    m_slots = cov_sum.get("measured_slots", 0)
    t_slots = cov_sum.get("total_slots", 0)

    lines = [
        f"# Cross-Vertical Confounder Sweep — {report.get('generated_utc', '?')}",
        f"- **Projects scanned ({len(projects)}):** {', '.join(projects) or '(none)'}",
        f"- **Coverage:** {m_slots}/{t_slots} project-verticals measured",
        f"- **Totals:** {counts.get('total', 0)} findings ({counts.get('high', 0)} high, {counts.get('med', 0)} med, {counts.get('low', 0)} low)",
    ]
    delta = report.get("delta")
    if isinstance(delta, dict) and delta.get("baseline_present"):
        lines.append(f"- **New HIGH since prior sweep:** {delta.get('new_high_count', 0)}")
    if disk:
        lines.append(f"- **Disk:** {disk.get('free_gb', '?')} GiB free ({disk.get('free_pct', '?')}%)")
    unmeasured_notes: list[str] = []
    for proj, vmap in sorted(cov.items()):
        miss = [v for v in VERTICALS if vmap.get(v) != "measured"]
        if miss:
            unmeasured_notes.append(f"`{proj}` missing {', '.join(miss)}")
    if unmeasured_notes:
        lines.append(f"- **Unmeasured:** {'; '.join(unmeasured_notes)}")
    lines.append("")

    findings = report.get("findings") or []
    if not findings:
        if not projects:
            lines.append("! No active projects matched — nothing measured.")
        elif t_slots > 0 and m_slots == t_slots:
            lines.append("✓ Clean sweep — zero confounders detected across all 7 measured verticals.")
        else:
            lines.append(
                f"✓ 0 confounders on measured verticals ({m_slots}/{t_slots} project-verticals measured; see Unmeasured above)."
            )
        return "\n".join(lines) + "\n"

    for v in VERTICALS:
        v_items = [f for f in findings if f.get("vertical") == v]
        if not v_items:
            continue
        lines.append(f"## {v} ({len(v_items)})")
        for f in v_items:
            lines.append(
                f"- **[{f['severity'].upper()}] `{f['project']}` · `{f['code']}`**: {f['summary']} "
                f"(`{f['evidence']}` → _{f['cheapest_check']}_)"
            )
        lines.append("")

    text = "\n".join(lines) + "\n"
    if len(text.encode("utf-8")) > max_bytes:
        encoded = text.encode("utf-8")[: max_bytes - 64]
        text = encoded.decode("utf-8", errors="ignore").rstrip() + "\n\n... [truncated to digest cap]\n"
    return text


def build_redteam_cmd(
    digest_path: Path,
    out_path: Path,
    *,
    model: str = DEFAULT_REDTEAM_MODEL,
    effort: str = DEFAULT_REDTEAM_EFFORT,
    timeout_s: int = DEFAULT_REDTEAM_TIMEOUT_S,
) -> list[str]:
    return [
        "llmx",
        "chat",
        "--subscription",
        "--lean",
        "-m",
        model,
        "-e",
        effort,
        "--timeout",
        str(timeout_s),
        "-f",
        str(digest_path),
        "-o",
        str(out_path),
        REDTEAM_PROMPT,
    ]


def run_redteam(
    report: dict[str, Any],
    *,
    out_path: Path,
    model: str = DEFAULT_REDTEAM_MODEL,
    effort: str = DEFAULT_REDTEAM_EFFORT,
    timeout_s: int = DEFAULT_REDTEAM_TIMEOUT_S,
) -> dict[str, Any]:
    """Feed the compact cross-vertical digest into `llmx chat --subscription --lean` (killpg-safe, atomic output)."""
    digest_md = render_markdown(report, max_bytes=MAX_DIGEST_BYTES)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", suffix="-confounder-digest.md", encoding="utf-8", delete=False
    ) as tf:
        tf.write(digest_md)
        digest_path = Path(tf.name)

    tmp_out = out_path.with_name(f".{out_path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
    tmp_out.unlink(missing_ok=True)
    cmd = build_redteam_cmd(digest_path, tmp_out, model=model, effort=effort, timeout_s=timeout_s)

    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            return {"ok": False, "error": f"failed to launch llmx: {exc}", "out_path": str(out_path)}

        try:
            stdout, stderr = proc.communicate(timeout=timeout_s + 30)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.communicate()
            return {"ok": False, "error": f"redteam llmx timed out after {timeout_s}s", "out_path": str(out_path)}

        if proc.returncode != 0:
            return {
                "ok": False,
                "exit_code": proc.returncode,
                "error": (stderr or stdout or f"exit {proc.returncode}")[:400],
                "out_path": str(out_path),
            }
        if not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            return {
                "ok": False,
                "error": "zero-byte redteam output (transport failure, never valid reviewer evidence)",
                "out_path": str(out_path),
            }
        content = tmp_out.read_text(encoding="utf-8", errors="replace").strip()
        if len(content) < 40:
            return {
                "ok": False,
                "error": f"redteam output unexpectedly short ({len(content)} chars)",
                "out_path": str(out_path),
            }
        size = tmp_out.stat().st_size
        os.replace(tmp_out, out_path)
        return {
            "ok": True,
            "model": model,
            "effort": effort,
            "out_path": str(out_path),
            "bytes": size,
        }
    finally:
        digest_path.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Proactive cross-vertical confounder sweep across active projects.")
    ap.add_argument("--project", help="Restrict sweep to one project name or absolute path")
    ap.add_argument("--projects-root", type=Path, help="Projects root directory (default ~/Projects)")
    ap.add_argument("--cache-root", type=Path, help="Cache root directory (default ~/.cache or ML_DIAG_CACHE_DIR)")
    ap.add_argument("--frontier-dir", type=Path, help="Frontier cache directory (default ~/.cache/frontier)")
    ap.add_argument("--json", action="store_true", help="Emit JSON report to stdout")
    ap.add_argument("--write-state", type=Path, help="Write JSON report (with delta vs previous) to this path")
    ap.add_argument("--fail-on-high", action="store_true", help="Exit 1 when any high-severity confounder fires")
    ap.add_argument(
        "--redteam",
        action="store_true",
        help="Also feed compact digest to llmx claude-fable-5-2 (-e high, --lean, --subscription)",
    )
    ap.add_argument("--redteam-model", default=DEFAULT_REDTEAM_MODEL)
    ap.add_argument("--redteam-effort", default=DEFAULT_REDTEAM_EFFORT)
    ap.add_argument("--redteam-timeout", type=int, default=DEFAULT_REDTEAM_TIMEOUT_S)
    ap.add_argument("--redteam-out", type=Path, help="Output markdown path for --redteam")
    args = ap.parse_args(argv)

    report = run_sweep(
        projects_root=args.projects_root,
        cache_root=args.cache_root,
        frontier_dir=args.frontier_dir,
        project_filter=args.project,
    )

    if args.project and not report["projects_scanned"]:
        print(f"✗ confounder_sweep: project not found: {args.project}", file=sys.stderr)
        return 2

    if args.write_state is not None:
        prev_state = _safe_load_json(args.write_state)
        report["delta"] = compute_delta(report, prev_state)
        _write_state_atomic(args.write_state, report)

    if args.redteam:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out_path = args.redteam_out or (REPO_ROOT / "artifacts" / "pulse" / f"confounder-redteam-{day}.md")
        report["redteam"] = run_redteam(
            report,
            out_path=out_path,
            model=args.redteam_model,
            effort=args.redteam_effort,
            timeout_s=args.redteam_timeout,
        )
        if args.write_state is not None:
            _write_state_atomic(args.write_state, report)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report), end="")
        if "redteam" in report:
            rt = report["redteam"]
            status = f"✓ wrote {rt['out_path']} ({rt.get('bytes', 0)} B)" if rt.get("ok") else f"✗ redteam failed: {rt.get('error')}"
            print(f"\n[redteam] {status}")

    if args.redteam and not (report.get("redteam") or {}).get("ok", False):
        return 1
    if args.fail_on_high and (report.get("counts") or {}).get("high", 0) > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
