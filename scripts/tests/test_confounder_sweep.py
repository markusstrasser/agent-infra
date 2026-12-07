"""Positive-control, negative-control, producer-shaped golden, redteam, and vendored drift tests for confounder_sweep.py."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
HOOKS_DIR = SCRIPTS_DIR / "hooks"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(HOOKS_DIR))

import confounder_sweep as cs  # noqa: E402

SKILLS_DATA_AUDIT_LIB = Path.home() / "Projects" / "skills" / "ml-ladder" / "scripts" / "data_audit_lib.py"
AGENT_INFRA_DATA_AUDIT_LIB = HOOKS_DIR / "data_audit_lib.py"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _write_clean_project(
    projects_root: Path,
    cache_root: Path,
    frontier_dir: Path,
    now_ts: float,
) -> Path:
    repo = projects_root / "cleanproj"
    _init_git_repo(repo)

    (repo / ".claude" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / ".claude" / "mission-state.md").write_text(
        "# Clean Project\n- **Graveyard:** signed_stall (`a1b2c3d`, [MECHANISTIC]); old_small_net (`doe-r1`, [REGIME_BOUND]).\n",
        encoding="utf-8",
    )

    # Arena-compatible schema: tag inline in `reason` OR top-level `regime_validity`
    (repo / "EXPERIMENTS.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"id": "e1", "date": "2026-12-06", "status": "active", "reason": "ok [REGIME_BOUND]"}),
                json.dumps({"id": "e2", "date": "2026-12-06", "status": "killed", "regime_validity": "MECHANISTIC"}),
                json.dumps({"id": "e3", "date": "2026-12-06", "status": "retired", "reason": "confounded [VOID_CONFOUNDED]"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (repo / ".claude" / "plans" / "prereg_predictions.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"prereg_id": "p1", "sealed_utc": "2026-12-01T00:00:00Z", "probs": {"a": 0.5, "b": 0.5}}),
                json.dumps({"prereg_id": "p1", "outcome_utc": "2026-12-02T00:00:00Z", "realized": "a"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    exp_dir = cache_root / "cleanproj" / "exp1"
    exp_dir.mkdir(parents=True, exist_ok=True)
    diag_path = exp_dir / "diagnose_scan.json"
    diag_path.write_text(
        json.dumps(
            {
                "behavioral_by_cell": {
                    "warrior": {"n_fights": 32, "win_rate": 0.52, "opp_used_dead_buttons": []},
                    "warrior_vs_mage": {"n_fights": 32, "win_rate": 0.48, "opp_used_dead_buttons": []},
                    "warrior_vs_rogue": {"n_fights": 32, "win_rate": 0.55, "opp_used_dead_buttons": []},
                },
                "critic": {"n_wakes": 2000, "val_ev": 1.0, "mean_v": 0.50, "mean_ret": 0.50},
                "mech_interp": {
                    "checkpoint_gate": {"status": "PASS", "flags": [], "dead_buttons_stoch": []},
                    "action_factors": {"yaw_turn": {"all": {"n": 200}, "los0": {"n": 60}}},
                    "memory": {
                        "effective_horizon_s": 18.0,
                        "memory_horizon_gap": False,
                        "state_bank_probe": {"n_wakes": 2000, "occluded_wakes": 240, "gru_over_scene_gain_yd": 0.12},
                    },
                    "scene_subchannel_share": {"a": 0.25, "b": 0.25, "c": 0.25, "d": 0.25},
                },
                "post_run_digest": {
                    "cells": {"warrior": {"wall_wedge_s_max": 0.5, "active_idle_s_max": 1.0, "not_facing_rate": 0.02}}
                },
            }
        ),
        encoding="utf-8",
    )
    (exp_dir / "history.json").write_text(
        json.dumps([{"iteration": i, "eligible_n_press": 500, "eligible_n_ground": 40} for i in range(1, 5)]),
        encoding="utf-8",
    )
    eval_path = exp_dir / "eval.json"
    eval_path.write_text(json.dumps({"ok": True}), encoding="utf-8")

    rcpt = {
        "schema_version": "ml-diag-receipt/2",
        "git_sha": "abcdef12",
        "config_hash": "clean-cfg",
        "created_utc": datetime.fromtimestamp(now_ts - 600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "verified_eval_roots": 16,
        "eval_roots_valid": True,
        "evidence": {
            "diagnose_report": {"path": str(diag_path), "sha256": _sha256(diag_path)},
            "eval_report": {"path": str(eval_path), "sha256": _sha256(eval_path)},
        },
        "metrics": {
            "p05_logp": -10.0,  # Exact boundary (-10.0) MUST pass (matches diagnose.py:1322)
            "wvr_champ_wr": 0.52,
            "wvr_ho_wr": 0.50,
        },
    }
    (cache_root / "cleanproj" / "diag-receipt-abcdef12-clean-cfg.json").write_text(
        json.dumps(rcpt), encoding="utf-8"
    )

    frontier_dir.mkdir(parents=True, exist_ok=True)
    brief = frontier_dir / "brief-cleanproj-2026-12-07.md"
    brief.write_text("# Fresh brief\n", encoding="utf-8")
    os.utime(brief, (now_ts - 3600, now_ts - 3600))
    return repo


def test_clean_fixture_emits_zero_findings_and_full_coverage(tmp_path: Path):
    """Negative control: healthy project produces ZERO noise and reports 7/7 measured verticals."""
    now_ts = 1_796_700_000.0
    p_root = tmp_path / "Projects"
    c_root = tmp_path / "cache"
    f_dir = c_root / "frontier"
    _write_clean_project(p_root, c_root, f_dir, now_ts)

    report = cs.run_sweep(
        projects_root=p_root,
        cache_root=c_root,
        frontier_dir=f_dir,
        now_ts=now_ts,
        disk_usage_override=(500 * 1024**3, 250 * 1024**3, 250 * 1024**3),
    )
    assert report["projects_scanned"] == ["cleanproj"]
    assert report["findings"] == [], f"unexpected noise on clean fixture: {report['findings']}"
    assert report["coverage_summary"] == {"measured_slots": 7, "total_slots": 7}
    md = cs.render_markdown(report)
    assert "7/7 project-verticals measured" in md
    assert "Clean sweep" in md


def test_producer_shaped_arena_golden_catches_all_seven_verticals_without_synthetic_data_audit(tmp_path: Path):
    """Positive control using real Arena producer shapes (NO synthetic data_audit block!) across all 7 verticals."""
    now_ts = 1_796_700_000.0
    p_root = tmp_path / "Projects"
    c_root = tmp_path / "cache"
    f_dir = c_root / "frontier"
    repo = p_root / "arena"
    _init_git_repo(repo)

    # 2 prunable/missing worktrees + 1 active worktree with fresh edited file (must NOT read as stale!)
    for idx in (1, 2):
        wt = tmp_path / f"wt-gone-{idx}"
        subprocess.run(["git", "worktree", "add", "-q", "-b", f"gone-{idx}", str(wt)], cwd=repo, check=True)
        subprocess.run(["rm", "-rf", str(wt)], check=True)

    # Multi-line ## Graveyard heading AND inline **Graveyard:** (verifying no leading '**' bug!)
    (repo / ".claude" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / ".claude" / "mission-state.md").write_text(
        "# Arena Mission State\n"
        "- **Graveyard:** TD(0.95); SP3O.\n"
        "## Graveyard\n"
        "- HL-Gauss critic_bins\n",
        encoding="utf-8",
    )

    # Recent (<=14d) + historical (>14d) untagged Arena ledger rows
    (repo / "bots").mkdir(parents=True, exist_ok=True)
    (repo / "bots" / "EXPERIMENTS.jsonl").write_text(
        json.dumps({"id": "recent-kill", "date": "2026-12-06", "status": "killed", "reason": "no tag"}) + "\n"
        + json.dumps({"id": "old-kill", "date": "2026-10-01", "status": "retired", "reason": "old"}) + "\n",
        encoding="utf-8",
    )

    old_sealed = datetime.fromtimestamp(now_ts - 72 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (repo / ".claude" / "plans" / "prereg_predictions.jsonl").write_text(
        json.dumps({"prereg_id": "wave4c-open", "sealed_utc": old_sealed, "probs": {"a": 0.5, "b": 0.5}}) + "\n",
        encoding="utf-8",
    )

    # Frontier sibling project `arena-other` fresh brief MUST NOT mask stale `arena` brief!
    f_dir.mkdir(parents=True, exist_ok=True)
    other_brief = f_dir / "brief-arena-other-2026-12-07.md"
    other_brief.write_text("# Other\n", encoding="utf-8")
    os.utime(other_brief, (now_ts - 60, now_ts - 60))
    old_brief = f_dir / "brief-arena-2026-11-20.md"
    old_brief.write_text("# Old\n", encoding="utf-8")
    os.utime(old_brief, (now_ts - 15 * 86400, now_ts - 15 * 86400))

    # Receipt 1 (newest: 3c): real Arena shape with sibling history.json having eligible_n_ground == 0
    exp_3c = c_root / "arena" / "exp_3c"
    exp_3c.mkdir(parents=True, exist_ok=True)
    diag_3c = exp_3c / "diagnose_scan.json"
    diag_3c.write_text(
        json.dumps(
            {
                "behavioral_by_cell": {
                    "warrior": {"n_fights": 16, "win_rate": 0.25, "opp_used_dead_buttons": []},
                    "warrior_vs_mage": {"n_fights": 16, "win_rate": 1.0, "opp_used_dead_buttons": []},
                    "mage_vs_warrior": {"n_fights": 32, "win_rate": 0.0, "opp_used_dead_buttons": []},
                },
                "critic": {"n_wakes": 4343, "val_ev": -0.147, "mean_v": 0.581, "mean_ret": 0.269},
                "mech_interp": {
                    "checkpoint_gate": {
                        "status": "FAIL",
                        "flags": ["RL_MEMORY_HORIZON_GAP:chunk=3.2s<24s", "FAIL:p05_logp=-11.26<-10.0"],
                        "dead_buttons_stoch": ["Shield Bash", "Berserker Stance", "Sweeping Strikes", "First Aid"],
                    },
                    "action_factors": {"yaw_turn": {"all": {"n": 100}, "los0": {"n": 0}}},
                    "memory": {
                        "effective_horizon_s": 0.366,
                        "memory_horizon_gap": True,
                        "state_bank_probe": {"n_wakes": 4343, "occluded_wakes": 0, "gru_over_scene_gain_yd": -0.0366},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (exp_3c / "history.json").write_text(
        json.dumps([{"iteration": i, "eligible_n_press": 5000, "eligible_n_ground": 0.0} for i in range(1, 19)]),
        encoding="utf-8",
    )
    eval_3c = exp_3c / "eval.json"
    eval_3c.write_text(json.dumps({"ok": True}), encoding="utf-8")
    rcpt_3c = c_root / "arena" / "diag-receipt-a6881b43-wave4c-3c.json"
    rcpt_3c.write_text(
        json.dumps(
            {
                "schema_version": "ml-diag-receipt/2",
                "git_sha": "a6881b43",
                "config_hash": "wave4c-3c",
                "created_utc": datetime.fromtimestamp(now_ts - 600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "verified_eval_roots": 16,
                "evidence": {
                    "diagnose_report": {"path": str(diag_3c), "sha256": _sha256(diag_3c)},
                    "eval_report": {"path": str(eval_3c), "sha256": _sha256(eval_3c)},
                },
                "metrics": {"p05_logp": -11.26, "m4b_champ_wr": 0.828, "m4b_ho_wr": 0.547},
            }
        ),
        encoding="utf-8",
    )
    os.utime(rcpt_3c, (now_ts - 10, now_ts - 10))

    # Receipt 2 (older: 3a): has opp_used_dead_buttons -> proves sweep inspects >1 verified receipt!
    exp_3a = c_root / "arena" / "exp_3a"
    exp_3a.mkdir(parents=True, exist_ok=True)
    diag_3a = exp_3a / "diagnose_scan.json"
    diag_3a.write_text(
        json.dumps(
            {"behavioral_by_cell": {"warrior": {"n_fights": 16, "win_rate": 0.4, "opp_used_dead_buttons": ["Spell Reflection"]}}}
        ),
        encoding="utf-8",
    )
    eval_3a = exp_3a / "eval.json"
    eval_3a.write_text(json.dumps({"ok": True}), encoding="utf-8")
    rcpt_3a = c_root / "arena" / "diag-receipt-a6881b43-wave4c-3a.json"
    rcpt_3a.write_text(
        json.dumps(
            {
                "schema_version": "ml-diag-receipt/2",
                "git_sha": "a6881b43",
                "config_hash": "wave4c-3a",
                "created_utc": datetime.fromtimestamp(now_ts - 1200, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "verified_eval_roots": 16,
                "evidence": {
                    "diagnose_report": {"path": str(diag_3a), "sha256": _sha256(diag_3a)},
                    "eval_report": {"path": str(eval_3a), "sha256": _sha256(eval_3a)},
                },
                "metrics": {"p05_logp": -12.86},
            }
        ),
        encoding="utf-8",
    )
    os.utime(rcpt_3a, (now_ts - 20, now_ts - 20))

    report = cs.run_sweep(
        projects_root=p_root,
        cache_root=c_root,
        frontier_dir=f_dir,
        now_ts=now_ts,
        disk_usage_override=(500 * 1024**3, 470 * 1024**3, 30 * 1024**3),
    )
    by_v = report["counts"]["by_vertical"]
    for v in cs.VERTICALS:
        assert by_v[v] > 0, f"expected findings in vertical {v}, got {by_v}"

    codes = {f["code"] for f in report["findings"]}
    for expected in (
        "DIAG_CELL_SATURATED",
        "CELL_ZERO_CEILING",
        "ZERO_OCCLUDED_EVAL_SUPPORT",
        "POLICY_OVERSHARPENING_COLLAPSE",
        "CRITIC_NEGATIVE_EXPLAINED_VARIANCE",
        "CHECKPOINT_GATE_FAIL",
        "SEEN_VS_HELDOUT_DISSOCIATION",
        "UNRESOLVED_PREREG_FORECAST",
        "ZERO_ELIGIBLE_ACTION_HEAD_HISTORY",
        "OPP_USED_DEAD_BUTTONS",
        "DEAD_ACTION_TOKENS_STOCH",
        "MEMORY_HORIZON_GAP",
        "MEMORY_PROBE_ZERO_OCCLUDED",
        "RECURRENT_WORSE_THAN_STATIC_SCENE",
        "LOW_DISK_HEADROOM",
        "STALE_GIT_WORKTREES",
        "LEDGER_RECENT_UNTAGGED_VERDICTS",
        "LEDGER_HISTORICAL_UNTAGGED_BACKLOG",
        "MISSION_GRAVEYARD_UNTAGGED",
        "MISSION_GRAVEYARD_UNVERIFIED_REF",
        "STALE_FRONTIER_SCAN",
    ):
        assert expected in codes, f"missing expected finding {expected}; got {sorted(codes)}"

    # Verify mission graveyard regex stripped '**' cleanly and counted all 3 items (inline + heading)
    grave = next(f for f in report["findings"] if f["code"] == "MISSION_GRAVEYARD_UNTAGGED")
    assert "3/3" in grave["summary"] and "**" not in grave["summary"]
    hist_f = next(f for f in report["findings"] if f["code"] == "ZERO_ELIGIBLE_ACTION_HEAD_HISTORY")
    assert "18/18 observed iters" in hist_f["summary"]


def test_unmeasured_stale_tampered_and_nonexistent_project_never_report_clean(tmp_path: Path, capsys):
    now_ts = 1_796_700_000.0
    p_root = tmp_path / "Projects"
    c_root = tmp_path / "cache"
    f_dir = c_root / "frontier"

    # 1. Nonexistent explicit --project exits 2 (never Clean sweep)
    rc_missing = cs.main(["--projects-root", str(p_root), "--project", "does-not-exist"])
    assert rc_missing == 2
    assert "project not found" in capsys.readouterr().err

    # 2. Stale receipt with empty evidence + low verified_eval_roots (without metrics!) fires all 3 checks
    repo = p_root / "staleproj"
    _init_git_repo(repo)
    (c_root / "staleproj").mkdir(parents=True)
    (c_root / "staleproj" / "diag-receipt-1111111-old.json").write_text(
        json.dumps(
            {
                "schema_version": "ml-diag-receipt/2",
                "created_utc": "2018-01-01T00:00:00Z",
                "verified_eval_roots": 1,
                "evidence": {},
            }
        ),
        encoding="utf-8",
    )
    rep = cs.run_sweep(
        projects_root=p_root,
        cache_root=c_root,
        frontier_dir=f_dir,
        now_ts=now_ts,
        disk_usage_override=(500 * 1024**3, 100 * 1024**3, 400 * 1024**3),
    )
    codes = {f["code"] for f in rep["findings"]}
    assert {"STALE_DIAG_RECEIPT", "LOW_EVAL_ROOT_POWER", "RECEIPT_EVIDENCE_MISSING"} <= codes
    assert rep["coverage"]["staleproj"]["arch_representation"] == "not_measured"

    # 3. Tampered diagnose_report sha256 emits RECEIPT_EVIDENCE_MISMATCH and MUST NOT parse tampered JSON!
    diag = c_root / "staleproj" / "tampered.json"
    diag.write_text(json.dumps({"critic": {"val_ev": -5.0}}), encoding="utf-8")
    ev = c_root / "staleproj" / "eval.json"
    ev.write_text(json.dumps({"ok": True}), encoding="utf-8")
    (c_root / "staleproj" / "diag-receipt-1111111-old.json").write_text(
        json.dumps(
            {
                "schema_version": "ml-diag-receipt/2",
                "created_utc": datetime.fromtimestamp(now_ts - 60, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "verified_eval_roots": 16,
                "evidence": {
                    "diagnose_report": {"path": str(diag), "sha256": "0" * 64},
                    "eval_report": {"path": str(ev), "sha256": _sha256(ev)},
                },
            }
        ),
        encoding="utf-8",
    )
    rep_t = cs.run_sweep(
        projects_root=p_root,
        cache_root=c_root,
        frontier_dir=f_dir,
        now_ts=now_ts,
        disk_usage_override=(500 * 1024**3, 100 * 1024**3, 400 * 1024**3),
    )
    codes_t = {f["code"] for f in rep_t["findings"]}
    assert "RECEIPT_EVIDENCE_MISMATCH" in codes_t
    assert "CRITIC_NEGATIVE_EXPLAINED_VARIANCE" not in codes_t

    # 4. Missing sha256 fields MUST emit RECEIPT_EVIDENCE_SHA_MISSING and skip parsing!
    (c_root / "staleproj" / "diag-receipt-1111111-old.json").write_text(
        json.dumps(
            {
                "schema_version": "ml-diag-receipt/2",
                "created_utc": datetime.fromtimestamp(now_ts - 60, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "verified_eval_roots": 16,
                "evidence": {
                    "diagnose_report": {"path": str(diag)},
                    "eval_report": {"path": str(ev)},
                },
            }
        ),
        encoding="utf-8",
    )
    rep_nosha = cs.run_sweep(
        projects_root=p_root,
        cache_root=c_root,
        frontier_dir=f_dir,
        now_ts=now_ts,
        disk_usage_override=(500 * 1024**3, 100 * 1024**3, 400 * 1024**3),
    )
    codes_ns = {f["code"] for f in rep_nosha["findings"]}
    assert "RECEIPT_EVIDENCE_SHA_MISSING" in codes_ns
    assert "CRITIC_NEGATIVE_EXPLAINED_VARIANCE" not in codes_ns


def test_delta_tracking_and_dedup_preserves_distinct_cells(tmp_path: Path):
    p_root = tmp_path / "Projects"
    c_root = tmp_path / "cache"
    f_dir = c_root / "frontier"
    repo = p_root / "badproj"
    _init_git_repo(repo)
    (repo / ".claude").mkdir(parents=True)
    # Embedded data_audit with TWO failing teacher cells -> dedup MUST preserve BOTH!
    (repo / "data_audit.json").write_text(
        json.dumps(
            {
                "teacher_ceilings": {"warrior": "3/17", "mage": "0/32"},
                "target_eval_bars": {"warrior": "8/17", "mage": "16/32"},
            }
        ),
        encoding="utf-8",
    )
    state_file = tmp_path / "state.json"

    # Run 1: baseline absent -> both HIGHs are new
    rc1 = cs.main(
        [
            "--projects-root", str(p_root),
            "--cache-root", str(c_root),
            "--frontier-dir", str(f_dir),
            "--write-state", str(state_file),
            "--fail-on-high",
        ]
    )
    assert rc1 == 1
    s1 = json.loads(state_file.read_text())
    ceiling_hits = [f for f in s1["findings"] if f["code"] == "DATA_TEACHER_CEILING_BELOW_BAR"]
    assert len(ceiling_hits) == 2
    assert s1["delta"]["new_high_count"] >= 2

    # Run 2 (changed summary numbers: disk GiB or count changes): delta key excludes summary -> new_high_count MUST stay 0!
    rep_a = {
        "findings": [
            {"project": "system", "vertical": "infra_disk_worktrees", "severity": "high", "code": "LOW_DISK_HEADROOM", "evidence": "/p", "summary": "33.1 GiB free"},
            {"project": "arena", "vertical": "epistemics_graveyard", "severity": "high", "code": "MISSION_GRAVEYARD_UNTAGGED", "evidence": "/m", "summary": "12/12 untagged"},
        ]
    }
    rep_b = {
        "findings": [
            {"project": "system", "vertical": "infra_disk_worktrees", "severity": "high", "code": "LOW_DISK_HEADROOM", "evidence": "/p", "summary": "33.0 GiB free"},
            {"project": "arena", "vertical": "epistemics_graveyard", "severity": "high", "code": "MISSION_GRAVEYARD_UNTAGGED", "evidence": "/m", "summary": "11/12 untagged"},
        ]
    }
    delta_stable = cs.compute_delta(rep_b, rep_a)
    assert delta_stable["baseline_present"] is True
    assert delta_stable["new_high_count"] == 0

    cs.main(
        [
            "--projects-root", str(p_root),
            "--cache-root", str(c_root),
            "--frontier-dir", str(f_dir),
            "--write-state", str(state_file),
        ]
    )
    s2 = json.loads(state_file.read_text())
    assert s2["delta"]["baseline_present"] is True
    assert s2["delta"]["new_high_count"] == 0


def test_redteam_atomic_output_never_certifies_stale_file(tmp_path: Path, monkeypatch):
    out = tmp_path / "confounder-redteam-2026-12-07.md"
    # Pre-existing earlier output on the same UTC day!
    out.write_text("## Stale Earlier Report\n" + ("old content " * 20) + "\n", encoding="utf-8")

    # Simulate a buggy/empty llmx run that exits 0 WITHOUT writing to its `-o` temp path
    class SilentProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 99999
            self.returncode = 0
            self.cmd = cmd

        def communicate(self, timeout=None):
            return ("", "")

    monkeypatch.setattr(cs.subprocess, "Popen", SilentProc)
    res_stale = cs.run_redteam({"counts": {"total": 1}, "findings": []}, out_path=out)
    assert res_stale["ok"] is False and "zero-byte" in res_stale["error"]
    assert "Stale Earlier Report" in out.read_text(encoding="utf-8")

    # Simulate a genuine run that writes to the `-o` temp path -> atomically replaces `out`!
    class GoodProc:
        def __init__(self, cmd, **kwargs):
            self.pid = 99999
            self.returncode = 0
            out_idx = cmd.index("-o") + 1
            self._target = Path(cmd[out_idx])

        def communicate(self, timeout=None):
            self._target.write_text(
                "## Fresh Redteam Analysis\n1. [HIGH] arena: eligible_n_ground == 0 across all 18 iters.\n",
                encoding="utf-8",
            )
            return ("", "")

    monkeypatch.setattr(cs.subprocess, "Popen", GoodProc)
    res_ok = cs.run_redteam({"counts": {"total": 1}, "findings": []}, out_path=out)
    assert res_ok["ok"] is True
    assert "Fresh Redteam Analysis" in out.read_text(encoding="utf-8")


def test_vendored_data_audit_lib_byte_for_byte_identity():
    """Shared machine invariant drift guard: vendored copies across skills & agent-infra MUST be byte-identical."""
    assert AGENT_INFRA_DATA_AUDIT_LIB.is_file()
    assert SKILLS_DATA_AUDIT_LIB.is_file(), f"missing canonical {SKILLS_DATA_AUDIT_LIB}"
    assert AGENT_INFRA_DATA_AUDIT_LIB.read_bytes() == SKILLS_DATA_AUDIT_LIB.read_bytes(), (
        f"vendored drift detected between {AGENT_INFRA_DATA_AUDIT_LIB} and {SKILLS_DATA_AUDIT_LIB}"
    )
