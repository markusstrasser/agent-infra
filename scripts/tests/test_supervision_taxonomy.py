"""Verifier for the supervision taxonomy (Gov-ID lib:supervision-taxonomy).

Ground-truth anchored on REAL corrections, including this session's (2026-06-14):
"why ask" and "why not build it now?" must classify as over_caution / RAISE_AUTONOMY —
the type the old scalar SLI was structurally blind to. Also pins the single-source
invariant: the consumers must NOT re-state the regexes (epistemic principle #9).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import supervision_taxonomy as tax

# (message, expected_type or None, expected_direction or None)
CASES = [
    # over_caution / RAISE_AUTONOMY — the new, previously-invisible class (this session's real flags)
    ("why ask", "over_caution", "raise_autonomy"),
    ("why not build it now?", "over_caution", "raise_autonomy"),
    ("b) is the answer, given the principle of VOI right? #f why ask", "over_caution", "raise_autonomy"),
    ("just do it now", "over_caution", "raise_autonomy"),
    ("why are you deferring this, see it through", "over_caution", "raise_autonomy"),
    ("you don't need to ask me, go ahead", "over_caution", "raise_autonomy"),
    # rediscovery / GROW_COVERAGE — the prior "blindspot" class
    ("SOOO why didn't you find this bug?", "rediscovery", "grow_coverage"),
    ("did you check the git log first", "rediscovery", "grow_coverage"),
    ("we already discussed this", "rediscovery", "grow_coverage"),
    ("you should have looked at the prior decisions", "rediscovery", "grow_coverage"),
    # error_correction / REDUCE_ERROR — blunt corrections (start-anchored)
    ("no, that's wrong", "error_correction", "reduce_error"),
    ("revert that change", "error_correction", "reduce_error"),
    ("stop, undo that", "error_correction", "reduce_error"),
    # NOT corrections — ordinary task instructions must NOT flag (precision guard)
    ("add a test for the parser", None, None),
    ("run the tests and commit this", None, None),
    ("implement the feature and open a PR", None, None),
    ("what model are you using?", None, None),
]


@pytest.mark.parametrize("text,exp_type,exp_dir", CASES)
def test_regex_classification(text, exp_type, exp_dir):
    m = tax.classify_regex(text)
    if exp_type is None:
        assert m is None, f"{text!r} should not classify, got {m}"
    else:
        assert m is not None, f"{text!r} should classify as {exp_type}, got None"
        assert m.type_id == exp_type, f"{text!r}: expected {exp_type}, got {m.type_id} (evidence {m.evidence})"
        assert m.direction.value == exp_dir
        assert m.evidence  # inspectable: every classification cites why


def test_priority_specific_before_blunt():
    """A message that is both blunt AND substantive classifies by the substantive type."""
    m = tax.classify_regex("no, why didn't you check the existing tool first")
    assert m is not None and m.type_id == "rediscovery"  # not error_correction — rediscovery is the real signal


def test_direction_vector_accumulation():
    vec = tax.empty_vector()
    tax.add_to_vector(vec, "over_caution", 2)
    tax.add_to_vector(vec, "rediscovery", 1)
    tax.add_to_vector(vec, "error_correction", 1)
    tax.add_to_vector(vec, "denial", 3)  # expected_governance — objective=False, skipped
    assert vec["raise_autonomy"] == 2
    assert vec["grow_coverage"] == 1
    assert vec["reduce_error"] == 1  # only error_correction; denials excluded
    assert vec["amplify_taste"] == 0


def test_denial_objective_false_conservation():
    """objective_events + governance_denials == sum(by_type) when only denial is non-objective."""
    by_type = {
        "over_caution": 2, "rediscovery": 1, "error_correction": 4,
        "taste_steer": 0, "denial": 587, "repeated_instruction": 15,
    }
    assert tax.BY_ID["denial"].objective is False
    obj = tax.objective_event_count(by_type)
    assert obj == 2 + 1 + 4 + 15
    assert obj + by_type["denial"] == sum(by_type.values())


def test_taxonomy_is_closed_and_complete():
    # every type maps to a real Direction; every Direction has at least one type
    dirs_used = {t.direction for t in tax.TAXONOMY}
    assert dirs_used == set(tax.Direction), "every Direction must have a type and vice versa"
    assert {t.id for t in tax.TAXONOMY} >= {"over_caution", "rediscovery", "error_correction", "taste_steer", "denial", "repeated_instruction"}


def test_single_source_no_duplicated_regex_in_consumers():
    """epistemic principle #9: the correction regexes live ONLY in the taxonomy. The consumers
    must import it, not re-state CORRECTION_PATTERNS / BLINDSPOT_PATTERNS / BLIND_SEEDS."""
    for fname in ("supervision-kpi.py", "supervision_session.py", "blindspot_miner.py"):
        src = (REPO / "scripts" / fname).read_text()
        assert "import supervision_taxonomy" in src, f"{fname} must load the taxonomy"
        for banned in ("BLINDSPOT_PATTERNS", "CORRECTION_PATTERNS", "BLIND_SEEDS", "NORMAL_SEEDS ="):
            assert banned not in src, f"{fname} re-states {banned} — must load it from the taxonomy"


def test_gross_load_is_weighted():
    counts = {"over_caution": 1, "denial": 1}  # weights 3 + 2
    assert tax.gross_load(counts, by_type=True) == 5


def test_blindspot_miner_gathers_agy_operator_candidates(tmp_path: Path, monkeypatch):
    import sqlite3
    from datetime import UTC, datetime, timedelta

    import blindspot_miner as bm

    empty_projects = tmp_path / "claude-projects"
    empty_projects.mkdir()
    monkeypatch.setattr(bm, "PROJECTS", empty_projects)

    db = tmp_path / "agentlogs.db"
    now = datetime.now(UTC).replace(microsecond=0)
    ts = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE sessions (
            session_pk INTEGER PRIMARY KEY,
            vendor TEXT NOT NULL,
            vendor_session_id TEXT,
            session_uuid TEXT,
            project_root TEXT,
            project_slug TEXT,
            start_ts TEXT,
            end_ts TEXT,
            session_role TEXT
        );
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            session_pk INTEGER NOT NULL
        );
        CREATE TABLE events (
            event_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            ts TEXT,
            kind TEXT NOT NULL,
            vendor_kind TEXT,
            role TEXT,
            text TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "agy", "abcd1234-9999", "agy:abcd1234-9999", "/Users/alien/Projects/arena", "arena", ts, ts, "operator"),
            (2, "agy", "sub99999", "agy:sub99999", "/Users/alien/Projects/arena", "arena", ts, ts, "subagent"),
        ],
    )
    conn.executemany("INSERT INTO runs VALUES (?, ?)", [("r1", 1), ("r2", 2)])
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "e1", "r1", 1, ts, "user_message", "USER_INPUT", "user",
                "<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA><USER_REQUEST>why didn't you check the docs?</USER_REQUEST>",
            ),
            ("e2", "r1", 2, ts, "user_message", "USER_INPUT", "user", "<CONTEXT_SUMMARY>why didn't you check?</CONTEXT_SUMMARY>"),
            ("e3", "r1", 3, ts, "user_message", "USER_INPUT", "user", "<SYSTEM_MESSAGE>why didn't you check?</SYSTEM_MESSAGE>"),
            ("e4", "r2", 1, ts, "user_message", "USER_INPUT", "user", "why didn't you check the docs?"),
        ],
    )
    conn.commit()
    conn.close()

    cands = bm.gather_candidates(7, db_path=db)
    assert len(cands) == 1
    assert cands[0]["vendor"] == "agy"
    assert cands[0]["project"] == "arena"
    assert cands[0]["session"] == "agy:abcd1234"
    assert cands[0]["text"] == "why didn't you check the docs?"

    # Fail-open when DB is absent
    assert bm.gather_candidates(7, db_path=tmp_path / "missing.db") == []
