"""Prune paths: heavy (sessions over retention) vs light (no-op week).

The light path exists because a zero-delete weekly run otherwise pays the
full trigger-drop + FTS-rebuild + VACUUM transaction — measured >1h on a
10.5GB DB under launchd low-priority I/O (2026-07-14).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest

import agentlogs
from agentlogs import prune as pr
from agentlogs.cli import main as cli_main


@pytest.fixture(autouse=True)
def _roomy_disk(monkeypatch):
    """The free-space gates read the machine's real disk. Tests that are not
    about room must not fail on a full laptop; the ones that are restub it."""
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 1 << 50, raising=False)


def _seed_session(db, pk: int, start_ts: str, n_events: int = 3) -> None:
    db.execute(
        "INSERT INTO sessions (session_pk, vendor, client, synthetic_session_key, start_ts) "
        "VALUES (?, 'claude', 'claude-code', ?, ?)",
        (pk, f"key-{pk}", start_ts),
    )
    run_id = f"run-{pk}"
    db.execute(
        "INSERT INTO runs (run_id, session_pk, vendor, client, started_at) "
        "VALUES (?, ?, 'claude', 'claude-code', ?)",
        (run_id, pk, start_ts),
    )
    for i in range(n_events):
        db.execute(
            "INSERT INTO events (event_id, run_id, seq, kind, text) "
            "VALUES (?, ?, ?, 'user_message', ?)",
            (f"ev-{pk}-{i}", run_id, i, f"text {pk} {i}"),
        )
    db.commit()


def test_heavy_path_deletes_old_sessions(tmp_path):
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_session(db, 1, "2020-01-01T00:00:00Z")
    _seed_session(db, 2, "2999-01-01T00:00:00Z")

    plan = pr.apply_prune(db, keep_days=30)

    assert plan.sessions == 1
    assert plan.runs == 1
    assert plan.events == 3
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
    # FTS stayed in sync (rebuild ran): surviving text still searchable.
    hit = db.execute(
        "SELECT COUNT(*) FROM events_fts WHERE events_fts MATCH '\"text 2 0\"'"
    ).fetchone()[0]
    assert hit == 1
    db.close()


def test_light_path_when_nothing_over_retention(tmp_path):
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_session(db, 1, "2999-01-01T00:00:00Z")

    plan = pr.apply_prune(db, keep_days=30)

    assert (plan.sessions, plan.runs, plan.events) == (0, 0, 0)
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
    # Light path must not touch the FTS triggers: an insert after prune
    # still auto-syncs into events_fts.
    db.execute(
        "INSERT INTO events (event_id, run_id, seq, kind, text) "
        "VALUES ('ev-post', 'run-1', 99, 'user_message', 'sentinel after light prune')"
    )
    db.commit()
    hit = db.execute(
        "SELECT COUNT(*) FROM events_fts WHERE events_fts MATCH 'sentinel'"
    ).fetchone()[0]
    assert hit == 1
    db.close()


def test_light_path_still_cleans_orphaned_record_refs(tmp_path):
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_session(db, 1, "2999-01-01T00:00:00Z")
    db.execute(
        "INSERT INTO sources (source_id, vendor, source_kind, path, sha256, discovered_at) "
        "VALUES (7, 'claude', 'jsonl', '/x.jsonl', 'abc', '2026-01-01')"
    )
    db.execute(
        "INSERT INTO imports (import_id, source_id, source_sha256, parser_name, "
        "parser_version, schema_version, imported_at, success) "
        "VALUES (7, 7, 'abc', 'p', '1', 1, '2026-01-01', 1)"
    )
    db.execute(
        "INSERT INTO record_refs (record_ref_id, source_id, raw_record_hash, "
        "raw_record_key, line_no) VALUES (1, 7, 'h', 'k', 1)"
    )
    db.commit()

    plan = pr.apply_prune(db, keep_days=30)

    assert plan.record_refs == 1
    assert db.execute("SELECT COUNT(*) FROM record_refs").fetchone()[0] == 0
    db.close()


def test_surviving_file_touch_into_pruned_tool_call_is_nulled_not_fatal(tmp_path):
    """A file_touch in a SURVIVING run can reference a tool_call in a pruned run
    (resumed-session backref). One real such row made the FK gate raise and
    blocked the weekly archive job for two weeks (2026-08-04..17); the pointer
    gets NULLed, the touch survives, prune completes."""
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_session(db, 1, "2020-01-01T00:00:00Z")
    _seed_session(db, 2, "2999-01-01T00:00:00Z")
    db.execute(
        "INSERT INTO tool_calls (tool_call_id, run_id, tool_name) "
        "VALUES ('tc-old', 'run-1', 'Bash')"
    )
    db.execute(
        "INSERT INTO file_touches (touch_id, run_id, tool_call_id, path, op) "
        "VALUES (1, 'run-2', 'tc-old', '/some/file', 'read')"
    )
    db.commit()

    plan = pr.apply_prune(db, keep_days=30)

    assert plan.sessions == 1
    surviving = db.execute("SELECT tool_call_id FROM file_touches WHERE touch_id=1").fetchone()
    assert surviving is not None and surviving[0] is None
    assert db.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0] == 0
    db.close()


# ------------------------------------------------- VACUUM free-space gate
# 2026-11-24: VACUUM of the 8 GiB store filled the disk, failed "database or
# disk is full" after the prune had committed, and the archive job reran on
# every mount. These stub the free-space reading; a skipped VACUUM leaves the
# freed pages on the freelist, a run one empties it.


def _freelist(db) -> int:
    return db.execute("PRAGMA freelist_count").fetchone()[0]


def _seed_bulky(db, pk: int, start_ts: str) -> None:
    _seed_session(db, pk, start_ts, n_events=0)
    db.executemany(
        "INSERT INTO events (event_id, run_id, seq, kind, text) "
        "VALUES (?, ?, ?, 'user_message', ?)",
        [(f"ev-{pk}-{i}", f"run-{pk}", i, f"bulk{i} " + "x" * 4000) for i in range(300)],
    )
    db.commit()


def _live_bytes(db) -> int:
    pages, freelist, size = db.execute(
        "SELECT page_count, freelist_count, page_size "
        "FROM pragma_page_count(), pragma_freelist_count(), pragma_page_size()"
    ).fetchone()
    return (pages - freelist) * size


def test_heavy_path_skips_vacuum_without_room_and_completes(tmp_path, monkeypatch, capsys):
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_bulky(db, 1, "2020-01-01T00:00:00Z")
    _seed_session(db, 2, "2999-01-01T00:00:00Z")
    # Room for the prune transaction at its gate, none by the time VACUUM asks.
    readings = iter([1 << 50])
    monkeypatch.setattr(pr, "_free_bytes", lambda path: next(readings, 0), raising=False)

    plan = pr.apply_prune(db, keep_days=30)

    assert _freelist(db) > 0, "VACUUM ran on a full disk"
    assert plan.sessions == 1
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert "VACUUM SKIPPED" in plan.vacuum_skipped
    err = capsys.readouterr().err
    assert "VACUUM SKIPPED: needs" in err and "0.0 GiB free" in err
    db.close()


def test_light_path_skips_vacuum_without_room(tmp_path, monkeypatch):
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_bulky(db, 1, "2999-01-01T00:00:00Z")
    db.execute("DELETE FROM events WHERE seq >= 50")  # freelist well over 5%
    db.commit()
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)

    plan = pr.apply_prune(db, keep_days=30)

    assert _freelist(db) > 0, "VACUUM ran on a full disk"
    assert plan.sessions == 0
    assert "VACUUM SKIPPED" in plan.vacuum_skipped
    db.close()


def test_vacuum_needs_room_for_two_copies_on_one_volume(tmp_path, monkeypatch):
    """Temp copy and WAL copy-back land on the same volume here: room for
    one copy plus the reserve is not enough."""
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_bulky(db, 1, "2999-01-01T00:00:00Z")
    db.execute("DELETE FROM events WHERE seq >= 50")
    db.commit()
    monkeypatch.setattr(pr, "_sqlite_temp_dir", lambda _db: str(tmp_path), raising=False)
    monkeypatch.setattr(
        pr, "_free_bytes",
        lambda path: getattr(pr, "_VACUUM_FREE_RESERVE_BYTES", 0) + _live_bytes(db) * 3 // 2,
        raising=False,
    )

    pr.apply_prune(db, keep_days=30)

    assert _freelist(db) > 0, "VACUUM ran with room for only one copy"
    db.close()


def test_vacuum_checks_the_temp_volume_separately(tmp_path, monkeypatch):
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_bulky(db, 1, "2999-01-01T00:00:00Z")
    db.execute("DELETE FROM events WHERE seq >= 50")
    db.commit()
    temp = tmp_path / "other-volume"
    temp.mkdir()
    monkeypatch.setattr(pr, "_sqlite_temp_dir", lambda _db: str(temp), raising=False)
    monkeypatch.setattr(
        pr, "_device", lambda path: 2 if path == str(temp) else 1, raising=False
    )
    monkeypatch.setattr(
        pr, "_free_bytes", lambda path: 0 if path == str(temp) else 1 << 50, raising=False
    )

    plan = pr.apply_prune(db, keep_days=30)

    assert _freelist(db) > 0, "VACUUM ran with no room on the temp volume"
    assert str(temp) in plan.vacuum_skipped
    db.close()


def test_vacuum_runs_when_the_disk_has_room(tmp_path, monkeypatch):
    db = agentlogs.connect(tmp_path / "t.db")
    _seed_bulky(db, 1, "2020-01-01T00:00:00Z")
    _seed_session(db, 2, "2999-01-01T00:00:00Z")
    asked: list[str] = []
    monkeypatch.setattr(
        pr, "_free_bytes", lambda path: asked.append(path) or 1 << 50, raising=False
    )

    plan = pr.apply_prune(db, keep_days=30)

    assert str(tmp_path) in asked, "free space was never read before VACUUM"
    assert _freelist(db) == 0
    assert plan.vacuum_skipped is None
    db.close()


# ------------------------------------------- prune transaction free-space gate
# The heavy path's transaction (deletes + whole-index rebuild) journals every
# page it changes before it commits, and nothing checked that this fits. It is
# refused, with nothing deleted and exit 3, when the file's size plus the
# reserve is not free.


def _two_sessions(path) -> None:
    db = agentlogs.connect(path)
    _seed_session(db, 1, "2020-01-01T00:00:00Z")
    _seed_session(db, 2, "2999-01-01T00:00:00Z")
    db.close()


def _session_count(path) -> int:
    db = agentlogs.connect(path)
    try:
        return db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    finally:
        db.close()


def test_heavy_path_refuses_when_its_transaction_does_not_fit(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    _two_sessions(path)
    db = agentlogs.connect(path)
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)

    with pytest.raises(getattr(pr, "NoRoomError", RuntimeError), match="PRUNE REFUSED"):
        pr.apply_prune(db, keep_days=30)

    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2, "deleted without room"
    assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 6
    db.close()


def test_prune_cli_exits_3_and_deletes_nothing_without_room(tmp_path, monkeypatch, capsys):
    path = tmp_path / "t.db"
    _two_sessions(path)
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)

    rc = cli_main(["--db", str(path), "prune", "--keep-days", "30", "--yes", "--no-lock"])

    assert rc == 3, "a prune that could not run reported success"
    assert "PRUNE REFUSED" in capsys.readouterr().err
    assert _session_count(path) == 2


def test_check_room_matches_what_prune_would_do(tmp_path, monkeypatch, capsys):
    path = tmp_path / "t.db"
    _two_sessions(path)
    argv = ["--db", str(path), "prune", "--keep-days", "30", "--no-lock", "--check-room"]

    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)
    assert cli_main(argv) == 3
    assert "PRUNE REFUSED" in capsys.readouterr().err
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 1 << 50, raising=False)
    assert cli_main(argv) == 0
    assert _session_count(path) == 2, "--check-room pruned"


def test_check_room_passes_when_nothing_is_over_retention(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    db = agentlogs.connect(path)
    _seed_session(db, 2, "2999-01-01T00:00:00Z")
    db.close()
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)

    rc = cli_main(["--db", str(path), "prune", "--keep-days", "30", "--no-lock", "--check-room"])

    assert rc == 0, "the light path needs no room for a transaction"
