"""Smoke tests for observe_run triangulation and digest composition."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import observe_run as orun


def test_triangulate_both_lanes_high_when_both_fire():
    sup = {
        "by_type": {"over_caution": 3, "rediscovery": 5},
        "vector": {"raise_autonomy": 3, "grow_coverage": 5},
        "project_filter": "genomics",
    }
    bs = {"directions": {"raise_autonomy": 29, "grow_coverage": 45}}
    hits = orun.triangulate(sup, bs, None, "genomics")
    themes = {h["theme"] for h in hits}
    assert "over_caution / timidity" in themes
    assert "prior-context / rediscovery" in themes
    high = [h for h in hits if h["confidence"] == "high"]
    assert len(high) >= 2


def test_triangulate_fleet_only_low_when_supervision_zero():
    sup = {
        "by_type": {"over_caution": 0, "rediscovery": 0},
        "project_filter": "agent-infra",
    }
    bs = {"directions": {"raise_autonomy": 29, "grow_coverage": 45}}
    hits = orun.triangulate(sup, bs, None, "agent-infra")
    timidity = [h for h in hits if "timidity" in h["theme"]]
    assert timidity and timidity[0]["confidence"] == "low"
    assert "fleet-only" in timidity[0]["theme"]
    assert timidity[0]["modes"] == ["blindspot"]


def test_annotate_candidates_known_open(tmp_path: Path):
    root = tmp_path / "run"
    root.mkdir()
    (root / "candidates.jsonl").write_text(
        json.dumps({"summary": "watch-drain PG monitor volume-free", "checkable": True}) + "\n"
    )
    # Patch REPO for test
    import observe_run as mod
    orig = mod.REPO
    mod.REPO = tmp_path
    (tmp_path / "improvement-log.md").write_text("- [ ] watch-drain PG-only monitor\n")
    try:
        n = mod.annotate_candidates_known_open(root)
        assert n == 1
        row = json.loads((root / "candidates.jsonl").read_text().strip())
        assert row.get("existing_coverage_match")
    finally:
        mod.REPO = orig


def test_compose_digest_writes_supervision_vector(tmp_path: Path):
    root = tmp_path / "run"
    root.mkdir()
    (root / "coverage-digest.txt").write_text("coverage")
    lane_meta = {
        "supervision": {
            "sessions_analyzed": 10,
            "user_turns": 100,
            "correction_rate_pct": 5.0,
            "autonomy_reading": "mixed",
            "vector": {"raise_autonomy": 2, "reduce_error": 1, "grow_coverage": 2, "amplify_taste": 0},
            "by_type": {"over_caution": 2, "rediscovery": 2},
            "examples": [{"project": "genomics", "session_id": "abc", "type_id": "over_caution", "evidence": "why ask"}],
        },
    }
    preflight = {
        "health": {"indexer_ok": True, "last_index_status": "ok"},
        "saturation": {"saturated": False, "token_overlap": 0.1},
        "promotions_allowed": True,
        "promotion_counts": {"obs": 0},
    }
    orun.compose_digest(root, ["supervision"], lane_meta, preflight, [], None)
    text = (root / "digest.md").read_text()
    assert "correction_rate=5.0%" in text
    assert "NOT legacy wasted%" in text
    assert "wasted_pct" not in text


def test_mode_days_defaults():
    assert orun.MODE_DAYS["supervision"] == 7
    assert orun.MODE_DAYS["drift"] == 21


def _make_observe_agentlogs_db(db_path: Path) -> None:
    import sqlite3
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    ts = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            session_pk INTEGER PRIMARY KEY,
            vendor TEXT NOT NULL,
            client TEXT NOT NULL,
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
            session_pk INTEGER NOT NULL,
            vendor TEXT NOT NULL,
            started_at TEXT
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
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "agy", "antigravity-cli", "a1", "agy:a1", "/Users/alien/Projects/arena", "arena", ts, ts, "operator"),
            (2, "agy", "antigravity-cli", "a2", "agy:a2", "/Users/alien/Projects/arena", "arena", ts, ts, "operator"),
            (3, "codex", "codex-cli", "c1", "codex:c1", "/Users/alien/Projects/arena", "arena", ts, ts, "operator"),
            (4, "agy", "antigravity-cli", "g1", "agy:g1", "/Users/alien/Projects/genome-engine", "genome-engine", ts, ts, "operator"),
            (5, "agy", "antigravity-cli", "sub1", "agy:sub1", "/Users/alien/Projects/noise-proj", "noise-proj", ts, ts, "subagent"),
            (6, "agy", "antigravity-cli", "sub2", "agy:sub2", "/Users/alien/Projects/noise-proj", "noise-proj", ts, ts, "subagent"),
        ],
    )
    conn.executemany(
        "INSERT INTO runs VALUES (?, ?, ?, ?)",
        [("r1", 1, "agy", ts), ("r4", 4, "agy", ts)],
    )
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("e1", "r1", 1, ts, "user_message", "USER_INPUT", "user", "<USER_REQUEST>why ask? just do it</USER_REQUEST>"),
            ("e2", "r1", 2, ts, "assistant_message", "PLANNER_RESPONSE", "assistant", "Done."),
            ("e3", "r4", 1, ts, "user_message", "USER_INPUT", "user", "summarize the pipeline"),
        ],
    )
    conn.commit()
    conn.close()


def test_active_projects_merges_agentlogs_and_fails_open(tmp_path: Path):
    empty_projects = tmp_path / "claude-projects"
    empty_projects.mkdir()
    db = tmp_path / "agentlogs.db"
    _make_observe_agentlogs_db(db)

    ranked = orun.active_projects(7, limit=6, db_path=db, projects_dir=empty_projects)
    assert ranked[0] == "arena"
    assert "genome-engine" in ranked[:2]
    assert "noise-proj" not in ranked

    # Fail-open when DB is absent
    fallback = orun.active_projects(7, limit=4, db_path=tmp_path / "absent.db", projects_dir=empty_projects)
    assert len(fallback) == 4
    assert fallback[0] == orun.DEFAULT_PROJECTS[0]


def test_prep_supervision_surfaces_agy_and_fleet_fallback(tmp_path: Path, monkeypatch):
    import supervision_session as ss

    empty_projects = tmp_path / "claude-projects"
    empty_projects.mkdir()
    monkeypatch.setattr(ss, "PROJECTS_DIR", empty_projects)

    db = tmp_path / "agentlogs.db"
    _make_observe_agentlogs_db(db)

    run_root = tmp_path / "run"
    run_root.mkdir()
    meta = orun.prep_supervision(run_root, project="agent-infra", days=7, db_path=db)

    assert meta["sessions_analyzed"] == 0
    assert (run_root / "supervision" / "supervision-report.json").is_file()
    assert (run_root / "supervision" / "supervision-fleet-report.json").is_file()
    fleet = meta["fleet_supervision"]
    assert fleet["sessions_analyzed"] == 2
    assert fleet["by_vendor"]["agy"]["sessions"] == 2
    assert fleet["vector"]["raise_autonomy"] == 1

    # Digest renders fleet fallback when local project had 0 correction hits
    preflight = {
        "health": {"indexer_ok": True, "last_index_status": "ok"},
        "saturation": {"saturated": False, "token_overlap": 0.1},
        "promotions_allowed": True,
        "promotion_counts": {},
    }
    orun.compose_digest(run_root, ["supervision"], {"supervision": meta}, preflight, [], "agent-infra")
    digest = (run_root / "digest.md").read_text()
    assert "Fleet supervision (unfiltered" in digest
    assert "agy=2s/" in digest


def test_extract_agy_architecture_md_surfaces_operator_turns(tmp_path: Path):
    db = tmp_path / "agentlogs.db"
    _make_observe_agentlogs_db(db)

    md, count = orun._extract_agy_architecture_md("arena", sessions=3, db_path=db)
    assert count == 1
    assert "[agy] arena / agy:a1" in md
    assert "why ask? just do it" in md
    assert orun._extract_agy_architecture_md("arena", sessions=3, db_path=tmp_path / "none.db") == ("", 0)
