"""events_fts: one definition (fts.py = migration 014), a content check
that fails on a real desync, and triggers that keep the index equal to its
view through every write the store does (2026-12-01)."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest

import agentlogs
from agentlogs import fts
from agentlogs import prune as pr
from agentlogs.migrations import _migration_files, _read_migration, _split_sql, apply_migrations
from agentlogs.textcap import TOOL_CAP_CHARS


def _schema_sql(db) -> dict[str, str]:
    return dict(db.execute(
        "SELECT name, sql FROM sqlite_master "
        "WHERE name IN ('events_fts', 'events_fts_content', 'events_ai', 'events_ad', 'events_au')"
    ))


def _seed_run(db) -> None:
    db.execute("INSERT INTO sessions (session_pk, vendor, client, vendor_session_id) "
               "VALUES (1, 'claude', 'cc', 's1')")
    db.execute("INSERT INTO runs (run_id, session_pk, vendor, client) VALUES ('r1', 1, 'claude', 'cc')")


def _event(db, seq: int, kind: str, text: str | None) -> int:
    return db.execute(
        "INSERT INTO events (event_id, run_id, seq, kind, text) VALUES (?, 'r1', ?, ?, ?)",
        (f"e{seq}", seq, kind, text),
    ).lastrowid


def _hits(db, token: str) -> int:
    return db.execute("SELECT COUNT(*) FROM events_fts WHERE events_fts MATCH ?", (token,)).fetchone()[0]


def _index_bytes(db) -> tuple[int, int]:
    return db.execute("SELECT COUNT(*), SUM(LENGTH(block)) FROM events_fts_data").fetchone()


@pytest.fixture
def db(tmp_path):
    con = agentlogs.connect(tmp_path / "fts.db")
    _seed_run(con)
    yield con
    con.close()


def test_migration_and_fts_module_define_the_same_objects(tmp_path):
    fresh = agentlogs.connect(tmp_path / "fresh.db")
    from_migration = _schema_sql(fresh)
    fresh.execute("DROP TABLE events_fts")
    fresh.execute("DROP VIEW events_fts_content")
    fresh.execute(fts.VIEW_SQL)
    fresh.execute(fts.TABLE_SQL)
    fts.create_triggers(fresh)
    assert _schema_sql(fresh) == from_migration
    assert len(from_migration) == 5
    fresh.close()


def test_check_fails_on_a_planted_desync(db):
    _event(db, 1, "user_message", "alpha")
    fts.check(db)
    fts.drop_triggers(db)
    _event(db, 2, "user_message", "planted")  # content row the index never saw
    with pytest.raises(sqlite3.DatabaseError):
        fts.check(db)
    fts.rebuild(db)
    fts.check(db)


def test_index_holds_searchable_kinds_and_full_tool_output(db):
    _event(db, 1, "user_message", "operatorword")
    _event(db, 2, "tool_call", "Read")
    _event(db, 3, "tool_result", "shortoutput ok")
    # the article's case: a renamed column deep inside a long schema dump
    _event(db, 4, "tool_result", "x " * TOOL_CAP_CHARS + " prcvtwo " + "x " * TOOL_CAP_CHARS)
    _event(db, 5, "status_update", "spinnerword")
    _event(db, 6, "developer_message", "injectedword")
    assert (_hits(db, "operatorword"), _hits(db, "Read"), _hits(db, "shortoutput")) == (1, 1, 1)
    assert _hits(db, "prcvtwo") == 1, "the middle of a long tool output is searchable"
    assert (_hits(db, "spinnerword"), _hits(db, "injectedword")) == (0, 0)
    fts.check(db)


def test_triggers_follow_kind_text_and_cap_changes(db):
    rid = _event(db, 1, "status_update", "movingword")
    db.execute("UPDATE events SET kind = 'user_message' WHERE rowid = ?", (rid,))
    assert _hits(db, "movingword") == 1
    fts.check(db)
    db.execute("UPDATE events SET kind = 'status_update' WHERE rowid = ?", (rid,))
    assert _hits(db, "movingword") == 0
    fts.check(db)

    long_id = _event(db, 2, "tool_result", "headword " + "y " * TOOL_CAP_CHARS + " tailword")
    assert (_hits(db, "headword"), _hits(db, "tailword")) == (1, 1)
    db.execute("UPDATE events SET text = 'headword only' WHERE rowid = ?", (long_id,))
    assert (_hits(db, "headword"), _hits(db, "tailword")) == (1, 0)
    fts.check(db)

    _event(db, 3, "user_message", None)
    db.execute("UPDATE events SET text = 'filledlater' WHERE seq = 3")
    assert _hits(db, "filledlater") == 1
    db.execute("UPDATE events SET text = NULL WHERE seq = 3")
    assert _hits(db, "filledlater") == 0
    fts.check(db)

    db.execute("DELETE FROM events WHERE rowid IN (?, ?)", (rid, long_id))
    assert _hits(db, "headword") == 0
    fts.check(db)


def test_payload_only_update_does_not_touch_the_index(db):
    rid = _event(db, 1, "user_message", "stableword")
    before = _index_bytes(db)
    db.execute("UPDATE events SET payload_json = '{}' WHERE rowid = ?", (rid,))
    db.execute("UPDATE events SET payload_json = NULL WHERE rowid = ?", (rid,))
    assert _index_bytes(db) == before
    db.execute("UPDATE events SET text = 'stableword two' WHERE rowid = ?", (rid,))
    assert _index_bytes(db) != before, "positive control: a text update does write the index"
    fts.check(db)


def test_prune_heavy_path_restores_the_canonical_triggers(db, monkeypatch):
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 1 << 50, raising=False)
    db.execute("UPDATE sessions SET start_ts = '2020-01-01T00:00:00Z'")
    db.execute("INSERT INTO sessions (session_pk, vendor, client, vendor_session_id, start_ts) "
               "VALUES (2, 'claude', 'cc', 's2', '2999-01-01T00:00:00Z')")
    db.execute("INSERT INTO runs (run_id, session_pk, vendor, client) VALUES ('r2', 2, 'claude', 'cc')")
    _event(db, 1, "user_message", "oldword")
    db.execute("INSERT INTO events (event_id, run_id, seq, kind, text) "
               "VALUES ('keep', 'r2', 1, 'user_message', 'keptword')")
    db.commit()
    canonical = _schema_sql(db)
    pr.apply_prune(db, keep_days=30)
    assert _schema_sql(db) == canonical
    assert (_hits(db, "oldword"), _hits(db, "keptword")) == (0, 1)
    fts.check(db)


def test_migrations_013_and_014_on_a_populated_v12_store(tmp_path):
    path = tmp_path / "v12.db"
    db = sqlite3.connect(path, isolation_level=None)
    for version, filename in _migration_files():
        if version > 12:
            break
        for stmt in _split_sql(_read_migration(filename)):
            db.execute(stmt)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 12
    _seed_run(db)
    _event(db, 1, "user_message", "operatorword")
    _event(db, 2, "tool_result", "bigoutput " + "z " * TOOL_CAP_CHARS)
    _event(db, 3, "tool_result", "smalloutput")
    _event(db, 4, "status_update", "spinnerword")
    fts.drop_triggers(db)  # the live store had none on 2026-12-01
    _event(db, 5, "assistant_message", "unindexedword")

    apply_migrations(db)

    assert db.execute("PRAGMA user_version").fetchone()[0] == 14
    assert (_hits(db, "operatorword"), _hits(db, "smalloutput"), _hits(db, "unindexedword")) == (1, 1, 1)
    assert (_hits(db, "bigoutput"), _hits(db, "spinnerword")) == (1, 0)
    fts.check(db)
    assert apply_migrations(db) == []
    db.close()
