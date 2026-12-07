"""Tests for pulse.py status — additive control-plane inbox."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pulse  # noqa: E402


def test_canary_flags_constant_across_distinct_days(tmp_path, monkeypatch):
    """A should-vary, floorless metric frozen at the SAME value across DISTINCT_DAYS
    distinct days is the frozen-producer bug (AIR-1591 class) — must alarm CONSTANT."""
    now = 1_700_000_000.0
    day = 86400.0
    hist = tmp_path / "pulse-canary-history.jsonl"
    # hooks_shown: should-vary, no floor → constancy alarm applies (7.0 != any floor)
    rows = [{"name": "supervision.hooks_shown", "value": 7.0,
             "ts": now - (pulse.DISTINCT_DAYS - 1 - i) * day} for i in range(pulse.DISTINCT_DAYS)]
    hist.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(pulse, "HISTORY", hist)
    summary = pulse.canary_summary(now=now)
    hooks = next(a for a in summary["alarms"] if a["name"] == "supervision.hooks_shown")
    assert "CONSTANT" in hooks["reason"]


def test_canary_looks_past_trailing_null_within_stale(tmp_path, monkeypatch):
    """Empty-day / skip-append leaves trailing NULLs; a live prior within STALE must not ALARM."""
    now = 1_700_000_000.0
    hist = tmp_path / "pulse-canary-history.jsonl"
    rows = [
        {"name": "supervision.hooks_shown", "value": 12.0, "ts": now - 3600},
        {"name": "supervision.hooks_shown", "value": None, "ts": now},
    ]
    hist.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(pulse, "HISTORY", hist)
    summary = pulse.canary_summary(now=now)
    assert [a for a in summary["alarms"] if a["name"] == "supervision.hooks_shown"] == []


def test_canary_null_still_alarms_without_live_prior(tmp_path, monkeypatch):
    now = 1_700_000_000.0
    hist = tmp_path / "pulse-canary-history.jsonl"
    hist.write_text(json.dumps({"name": "supervision.hooks_shown", "value": None, "ts": now}) + "\n")
    monkeypatch.setattr(pulse, "HISTORY", hist)
    summary = pulse.canary_summary(now=now)
    hooks = next(a for a in summary["alarms"] if a["name"] == "supervision.hooks_shown")
    assert "NULL" in hooks["reason"]


def test_status_needs_attention_on_questions():
    m = {
        "funnel_needs_attention": False,
        "questions_count": 2,
        "canary": {"alarm_count": 0},
        "predictions_due": [],
        "maintain_draft": None,
    }
    assert pulse.status_needs_attention(m)


def test_status_needs_attention_green():
    m = {
        "funnel_needs_attention": False,
        "questions_count": 0,
        "canary": {"alarm_count": 0},
        "predictions_due": [],
        "maintain_draft": None,
    }
    assert not pulse.status_needs_attention(m)


def test_cmd_status_write_inbox_clears_when_green(tmp_path, monkeypatch):
    inbox = tmp_path / "control-plane-inbox.md"
    inbox.write_text("stale")
    monkeypatch.setattr(
        pulse,
        "gather_status",
        lambda _repo=None: {
            "funnel": {
                "captured": 0,
                "classified": 0,
                "unclassified": 0,
                "quarantine_pending": 0,
                "steward_proposals": 0,
                "rsi_close_pending": 0,
                "close_queue_open": 0,
                "fm_evidence_rows": 0,
                "disposition_queue": 0,
                "rsi_pending": [],
                "quarantine": [],
                "session_split_7d": {},
            },
            "funnel_needs_attention": False,
            "questions_count": 0,
            "questions_section": "",
            "predictions_due": [],
            "canary": {"alarm_count": 0, "alarms": [], "ok": []},
            "maintain_draft": None,
            "priorities": [],
        },
    )

    class Args:
        json = False
        write_inbox = True
        inbox_path = str(inbox)

    assert pulse.cmd_status(Args()) == 0
    assert not inbox.exists()


def test_cmd_status_write_inbox_when_attention(tmp_path, monkeypatch):
    inbox = tmp_path / "control-plane-inbox.md"
    monkeypatch.setattr(
        pulse,
        "gather_status",
        lambda _repo=None: {
            "funnel": {
                "captured": 1,
                "classified": 1,
                "unclassified": 0,
                "quarantine_pending": 0,
                "steward_proposals": 0,
                "rsi_close_pending": 0,
                "close_queue_open": 0,
                "fm_evidence_rows": 0,
                "disposition_queue": 0,
                "rsi_pending": [],
                "quarantine": [],
                "session_split_7d": {},
            },
            "funnel_needs_attention": False,
            "questions_count": 1,
            "questions_section": "## Questions for you\n- test?",
            "predictions_due": [],
            "canary": {"alarm_count": 0, "alarms": [], "ok": [{"name": "x", "level": "ok", "reason": "ok", "note": ""}]},
            "maintain_draft": None,
            "priorities": [],
            "tick": None,
        },
    )

    class Args:
        json = False
        write_inbox = True
        inbox_path = str(inbox)

    assert pulse.cmd_status(Args()) == 0
    assert inbox.is_file()
    assert "Control plane" in inbox.read_text()


def test_status_surfaces_confounder_delta_fresh_state_and_sensor_error(tmp_path):
    base = {
        "funnel_needs_attention": False,
        "questions_count": 0,
        "questions_section": "",
        "canary": {"alarm_count": 0, "alarms": [], "ok": []},
        "predictions_due": [],
        "maintain_draft": None,
        "priorities": [],
        "funnel": {
            "captured": 0,
            "classified": 0,
            "unclassified": 0,
            "quarantine_pending": 0,
            "steward_proposals": 0,
            "rsi_close_pending": 0,
            "close_queue_open": 0,
            "fm_evidence_rows": 0,
            "disposition_queue": 0,
            "rsi_pending": [],
            "quarantine": [],
            "session_split_7d": {},
        },
        "tick": None,
    }

    # Standing HIGHs with new_high_count=0 MUST NOT spam daily attention!
    standing = {
        **base,
        "confounder_sweep": {
            "high_count": 5,
            "total_count": 8,
            "new_high_count": 0,
            "top": [{"project": "arena", "vertical": "data_support", "severity": "high", "code": "CELL_ZERO_CEILING", "summary": "0/32"}],
        },
    }
    assert not pulse.status_needs_attention(standing)

    # Fresh NEW high finding appears FIRST even behind 6 older findings, and null counts never crash!
    fresh_dir = tmp_path / "artifacts" / "pulse"
    fresh_dir.mkdir(parents=True)
    old_findings = [
        {"project": "arena", "vertical": "compute_cadence", "severity": "high", "code": f"OLD_{i}", "summary": f"old {i}"}
        for i in range(6)
    ]
    new_finding = {
        "project": "arena",
        "vertical": "affordance_sim",
        "severity": "high",
        "code": "ZERO_ELIGIBLE_ACTION_HEAD_HISTORY",
        "summary": "ground had 0 eligible samples",
    }
    (fresh_dir / "confounder-sweep-latest.json").write_text(
        json.dumps(
            {
                "generated_utc": "2026-12-07T06:30:00Z",
                "counts": {"high": None, "total": 7},
                "coverage_summary": {"measured_slots": 5, "total_slots": 7},
                "delta": {"baseline_present": True, "new_high_count": 1, "new_high": [new_finding]},
                "findings": old_findings + [new_finding],
            }
        ),
        encoding="utf-8",
    )
    loaded = pulse._load_confounder_sweep(tmp_path)
    assert loaded is not None and loaded["new_high_count"] == 1
    assert loaded["top"][0]["code"] == "ZERO_ELIGIBLE_ACTION_HEAD_HISTORY"
    fresh_m = {**base, "confounder_sweep": loaded}
    assert pulse.status_needs_attention(fresh_m)
    rendered = pulse.render_status(fresh_m)
    assert "cov 5/7" in rendered
    assert "ZERO_ELIGIBLE_ACTION_HEAD_HISTORY" in rendered

    # Dead sensor error file MUST trigger attention and surface loudly
    (fresh_dir / "confounder-sweep-error.json").write_text(
        json.dumps({"ts": "2026-12-07T06:30:00Z", "error": "boom timeout"}), encoding="utf-8"
    )
    err_loaded = pulse._load_confounder_sweep(tmp_path)
    assert err_loaded is not None and "boom timeout" in err_loaded["error"]
    err_m = {**base, "confounder_sweep": err_loaded}
    assert pulse.status_needs_attention(err_m)
    assert "SENSOR ERROR" in pulse.render_status(err_m)
