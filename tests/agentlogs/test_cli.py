"""CLI + search + query + lock tests."""
from __future__ import annotations

import json
import multiprocessing
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest

import agentlogs
from agentlogs import index as ix
from agentlogs import search as se
from agentlogs.cli import main as cli_main
from agentlogs.locks import IndexerLockBusy, indexer_lock


def _seeded_db(tmp_path: Path) -> Path:
    """A small DB with one Gemini session ingested."""
    db_path = tmp_path / "seed.db"
    db = agentlogs.connect(db_path)
    ix.index_vendor(db, "gemini", limit_sources=2)
    db.close()
    return db_path


def test_cli_stats(tmp_path, capsys):
    db_path = _seeded_db(tmp_path)
    rc = cli_main(["--db", str(db_path), "stats"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "vendor" in out and "gemini" in out


def test_cli_recent(tmp_path, capsys):
    db_path = _seeded_db(tmp_path)
    rc = cli_main(["--db", str(db_path), "recent", "-n", "5"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "session_uuid" in out


def test_cli_search_session_mode(tmp_path, capsys):
    db_path = _seeded_db(tmp_path)
    rc = cli_main(["--db", str(db_path), "search", "the", "--limit", "3"])
    # May or may not have hits — just verify no crash
    assert rc == 0


def test_cli_search_event_mode(tmp_path, capsys):
    db_path = _seeded_db(tmp_path)
    rc = cli_main(["--db", str(db_path), "search", "the", "--mode", "event", "--limit", "3"])
    assert rc == 0


def test_cli_search_help_describes_literal_query(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main(["search", "--help"])

    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "literal search text" in out
    assert "FTS5 query string" not in out


def test_cli_search_json_formats_slots_dataclasses(tmp_path, capsys) -> None:
    db_path = tmp_path / "search-json.db"
    db = agentlogs.connect(db_path)
    db.execute(
        """
        INSERT INTO sessions
          (session_pk, vendor, client, session_uuid, project_slug, session_role)
        VALUES (1, 'claude', 'claude-code', 's-json', 'genomics', 'operator')
        """
    )
    db.execute(
        """
        INSERT INTO runs (run_id, session_pk, vendor, client)
        VALUES ('r-json', 1, 'claude', 'claude-code')
        """
    )
    db.execute(
        """
        INSERT INTO events (event_id, run_id, seq, kind, text)
        VALUES ('e-json', 'r-json', 1, 'tool_result', 'asparagus payload event')
        """
    )
    db.close()

    rc = cli_main(["--db", str(db_path), "search", "asparagus", "--format", "json"])
    assert rc == 0
    session_payload = json.loads(capsys.readouterr().out)
    assert session_payload[0]["session_uuid"] == "s-json"

    rc = cli_main(
        ["--db", str(db_path), "search", "asparagus", "--mode", "event", "--format", "json"]
    )
    assert rc == 0
    event_payload = json.loads(capsys.readouterr().out)
    assert event_payload[0]["event_id"] == "e-json"


def test_search_treats_paths_and_hyphens_as_literals(tmp_path) -> None:
    db = agentlogs.connect(tmp_path / "fts-literals.db")
    db.execute(
        """
        INSERT INTO sessions
          (session_pk, vendor, client, session_uuid, project_slug, session_role)
        VALUES (1, 'claude', 'claude-code', 's-1', 'genomics', 'operator')
        """
    )
    db.execute(
        """
        INSERT INTO runs (run_id, session_pk, vendor, client)
        VALUES ('r-1', 1, 'claude', 'claude-code')
        """
    )
    db.execute(
        """
        INSERT INTO events (event_id, run_id, seq, kind, text)
        VALUES (
          'e-1',
          'r-1',
          1,
          'tool_result',
          'dispatch launch failed: [Errno 17] File exists: data/wgs; sample-state followup'
        )
        """
    )

    hits = se.search_sessions(
        db,
        "data/wgs File exists sample-state",
        project="genomics",
    )

    assert len(hits) == 1
    assert hits[0].session_uuid == "s-1"


def test_cli_query_list(tmp_path, capsys):
    db_path = _seeded_db(tmp_path)
    rc = cli_main(["--db", str(db_path), "query"])
    assert rc == 0
    out = capsys.readouterr().out
    # Just spot-check one known named query
    assert "tool_failure_rate_by_tool" in out


def test_session_role_from_claude_stamps(tmp_path):
    """session_role comes from Claude Code's own stamps (migration 011). An interactive
    session stays the operator's when it spawns subagents: the transcript under
    <session>/subagents/ shares the parent's session row, and before 011 its sticky
    subagent flag flipped the parent (65 of 65 such sessions, 2026-09-27). `claude -p`
    is a dispatch; a legacy top-level agent-*.jsonl is its own subagent session."""
    import os

    projects = tmp_path / "projects" / "-Users-x-Projects-proj"
    op_id = "11111111-1111-1111-1111-111111111111"
    tick_id = "44444444-4444-4444-4444-444444444444"
    sub_dir = projects / op_id / "subagents"
    sub_dir.mkdir(parents=True)

    def _line(role, text, ts, entrypoint):
        return json.dumps({
            "type": role, "timestamp": ts, "cwd": "/proj", "gitBranch": "main",
            "entrypoint": entrypoint, "uuid": f"{role}-{ts}",
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        }) + "\n"

    op = projects / f"{op_id}.jsonl"
    op.write_text(_line("user", "operator turn", "2026-06-16T10:00:00Z", "cli")
                  + _line("assistant", "ok", "2026-06-16T10:00:01Z", "cli"))
    sa = sub_dir / "agent-22222222222222222.jsonl"
    sa.write_text(_line("user", "subagent brief", "2026-06-16T10:05:00Z", "cli")
                  + _line("assistant", "done", "2026-06-16T10:05:01Z", "cli"))
    legacy = projects / "agent-33333333333333333.jsonl"
    legacy.write_text(_line("user", "legacy brief", "2026-06-16T09:00:00Z", "cli"))
    tick = projects / f"{tick_id}.jsonl"
    tick.write_text(_line("user", "Watch tick: read loop/WATCH.md", "2026-06-16T11:00:00Z", "sdk-cli")
                    + _line("assistant", "verdict ok", "2026-06-16T11:00:05Z", "sdk-cli"))
    # the indexer goes newest-first: make the subagent transcript land before its parent
    os.utime(op, (1_000_000, 1_000_000))
    os.utime(sa, (2_000_000, 2_000_000))

    db = agentlogs.connect(tmp_path / "roles.db")
    ix.index_vendor(db, "claude", source_paths=[op, sa, legacy, tick])

    def roles():
        return dict(db.execute("SELECT vendor_session_id, session_role FROM sessions WHERE vendor='claude'"))

    expected = {op_id: "operator", tick_id: "dispatch", "agent-33333333333333333": "subagent"}
    assert roles() == expected
    edge = db.execute(
        "SELECT src_run_id FROM run_edges WHERE dst_run_id = 'claude:agent-22222222222222222' "
        "AND edge_type = 'spawned_by'"
    ).fetchone()
    assert edge and edge[0] == f"claude:{op_id}"

    # the subagent transcript grows and is re-imported after its parent: still operator
    with sa.open("a") as fh:
        fh.write(_line("assistant", "one more finding", "2026-06-16T10:06:00Z", "cli"))
    ix.index_vendor(db, "claude", source_paths=[sa])
    assert roles() == expected

    assert [r["role"] for r in se.recent_sessions(db, role="operator")] == ["operator"]
    assert [r["role"] for r in se.recent_sessions(db, role="dispatch")] == ["dispatch"]
    assert [r["role"] for r in se.recent_sessions(db, role="subagent")] == ["subagent"]
    db.close()


def test_query_signatures():
    params = agentlogs.list_queries()
    assert "tool_failure_rate_by_tool" in params
    assert "build_then_retire" in params


def test_query_missing_param_raises(tmp_path):
    db = agentlogs.connect(tmp_path / "new.db")
    try:
        with pytest.raises(ValueError, match="requires parameters"):
            agentlogs.run_query(db, "tool_failure_rate_by_tool")
    finally:
        db.close()


def test_indexer_lock_serializes(tmp_path):
    lock_path = tmp_path / "test.lock"
    enter_times: list[tuple[int, float]] = []
    exit_times: list[tuple[int, float]] = []

    def worker(idx: int):
        with indexer_lock(lock_path, timeout_s=10.0):
            enter_times.append((idx, time.monotonic()))
            time.sleep(0.2)
            exit_times.append((idx, time.monotonic()))

    t1 = threading.Thread(target=worker, args=(1,))
    t2 = threading.Thread(target=worker, args=(2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # The two critical sections must not overlap (serialized by flock).
    # Order: first exits before second enters (or vice versa).
    e1, e2 = sorted(enter_times, key=lambda t: t[1])
    x_first = next(t for t in exit_times if t[0] == e1[0])
    assert x_first[1] <= e2[1] + 0.05


def _lock_holder(lock_path_str: str, hold_s: float) -> None:
    """Subprocess helper: acquire indexer_lock and hold it for hold_s seconds.

    fcntl.flock is a process-level lock; threads in the same process share
    it. Testing timeout semantics requires a separate process.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from agentlogs.locks import indexer_lock as _lock

    with _lock(Path(lock_path_str), timeout_s=10.0):
        time.sleep(hold_s)


def test_indexer_lock_timeout_raises(tmp_path):
    lock_path = tmp_path / "hot.lock"
    ctx = multiprocessing.get_context("fork")
    holder = ctx.Process(target=_lock_holder, args=(str(lock_path), 1.0))
    holder.start()
    try:
        time.sleep(0.2)  # give subprocess time to acquire
        with pytest.raises(IndexerLockBusy):
            with indexer_lock(lock_path, timeout_s=0.3):
                pass
    finally:
        holder.join(timeout=5.0)


def test_readers_work_without_write_access_to_the_store_dir(tmp_path, capsys):
    """A sandboxed lane cannot create the WAL index beside the store (2026-12-07:
    every codex dedup lane's `agentlogs search` died at `PRAGMA journal_mode=WAL`).
    Readers must still answer, through the immutable fallback, and say so."""
    db_path = _seeded_db(tmp_path)
    for side in (".db-wal", ".db-shm"):
        assert not db_path.with_suffix(side).exists()
    tmp_path.chmod(0o555)
    try:
        assert cli_main(["--db", str(db_path), "recent", "-n", "5"]) == 0
        assert "session_uuid" in capsys.readouterr().out
        assert cli_main(["--db", str(db_path), "search", "the", "--limit", "3"]) == 0
        assert cli_main(["--db", str(db_path), "sql", "SELECT COUNT(*) AS n FROM sessions"]) == 0
        captured = capsys.readouterr()
        assert "[DEGRADED]" in captured.err
    finally:
        tmp_path.chmod(0o755)
