"""Regression tests for blindspot_miner agentlogs.db multi-vendor gathering."""
from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import blindspot_miner as bm


def _make_agentlogs_db(db_path: Path) -> None:
    now_iso = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            session_pk INTEGER PRIMARY KEY,
            vendor TEXT,
            vendor_session_id TEXT,
            session_uuid TEXT,
            session_role TEXT,
            project_slug TEXT,
            project_root TEXT,
            start_ts TEXT,
            end_ts TEXT
        );
        CREATE TABLE runs (
            run_id INTEGER PRIMARY KEY,
            session_pk INTEGER
        );
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY,
            run_id INTEGER,
            seq INTEGER,
            ts TEXT,
            role TEXT,
            kind TEXT,
            vendor_kind TEXT,
            text TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "agy", "agy-11111111", "agy-11111111", "operator", "agent-infra", "/Users/alien/Projects/agent-infra", now_iso, now_iso),
            (2, "codex", "cx-22222222", "cx-22222222", "operator", "arena", "/Users/alien/Projects/arena", now_iso, now_iso),
            (3, "codex", "cx-33333333", "cx-33333333", "dispatch", "arena", "/Users/alien/Projects/arena", now_iso, now_iso),
        ],
    )
    conn.executemany("INSERT INTO runs VALUES (?, ?)", [(10, 1), (20, 2), (30, 3)])
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (100, 10, 1, now_iso, "user", "user_message", "", "<USER_REQUEST>why didn't you check the live file first?</USER_REQUEST>"),
            (200, 20, 1, now_iso, "user", "user_message", "", "that's wrong, we already have a script for this"),
            (300, 30, 1, now_iso, "user", "user_message", "", "that's wrong, headless dispatch prompt must be excluded"),
        ],
    )
    conn.commit()
    conn.close()


def test_gather_candidates_includes_agy_and_codex_operators_only(tmp_path: Path, monkeypatch):
    db = tmp_path / "agentlogs.db"
    _make_agentlogs_db(db)
    monkeypatch.setattr(bm, "recent_sessions", lambda days: [])
    cands = bm.gather_candidates(7, db_path=db)
    vendors = {c["vendor"] for c in cands}
    assert vendors == {"agy", "codex"}
    assert len(cands) == 2
    assert all("headless dispatch" not in c["text"] for c in cands)
