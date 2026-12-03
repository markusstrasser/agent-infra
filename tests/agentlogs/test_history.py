"""History store: sessions past the live window stay searchable (2026-12-02).

Covers the merge (stable keys, pk remap, tool-output cap, old schemas,
idempotency), the pre-prune guarantee (no session leaves live without
landing in history), the read-only SQL surface, and `search --all` /
`show` falling back to history."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest

import agentlogs
from agentlogs import cli, fts
from agentlogs import history as hi
from agentlogs import sqlro
from agentlogs.textcap import SENTINEL, TOOL_CAP_CHARS

MIDDLE = "renamedcolumnprcvtwo"
LONG_TOOL = "head " * 600 + MIDDLE + " tail" * 600


def _store(path: Path, sessions: list[tuple[int, str, str]]) -> Path:
    """sessions: (session_pk, uuid, start_ts). Each gets one run with a user
    message, a long tool output and a payload."""
    db = agentlogs.connect(path)
    for pk, uuid, ts in sessions:
        db.execute("INSERT INTO sources (source_id, vendor, source_kind, path, sha256, discovered_at) "
                   "VALUES (?, 'claude', 'transcript_jsonl', ?, 'x', '2026-01-01')", (pk + 100, f"/raw/{uuid}.jsonl"))
        db.execute(
            "INSERT INTO sessions (session_pk, vendor, client, vendor_session_id, session_uuid, "
            "start_ts, session_role) VALUES (?, 'claude', 'cc', ?, ?, ?, 'operator')",
            (pk, uuid, uuid, ts),
        )
        db.execute("INSERT INTO runs (run_id, session_pk, vendor, client, primary_source_id) "
                   "VALUES (?, ?, 'claude', 'cc', ?)", (f"run-{uuid}", pk, pk + 100))
        for seq, kind, text in ((1, "user_message", f"question about {uuid}word"),
                                (2, "tool_result", LONG_TOOL)):
            db.execute(
                "INSERT INTO events (event_id, run_id, seq, ts, kind, role, text, payload_json) "
                "VALUES (?, ?, ?, ?, ?, 'user', ?, '{\"big\": 1}')",
                (f"ev-{uuid}-{seq}", f"run-{uuid}", seq, ts, kind, text),
            )
        db.execute("INSERT INTO tool_calls (tool_call_id, run_id, tool_name) VALUES (?, ?, 'Bash')",
                   (f"tc-{uuid}", f"run-{uuid}"))
    db.close()
    return path


def _hits(db, token: str) -> int:
    return db.execute("SELECT COUNT(*) FROM events_fts WHERE events_fts MATCH ?", (token,)).fetchone()[0]


def test_merge_remaps_pks_caps_tool_output_and_is_idempotent(tmp_path):
    src = _store(tmp_path / "snap.db", [(7, "aaa", "2026-07-01T00:00:00Z"), (8, "bbb", "2026-07-02T00:00:00Z")])
    hist = agentlogs.connect(tmp_path / "history.db")
    # history already holds an unrelated session at pk 1, so pks must shift
    _store(tmp_path / "other.db", [(1, "zzz", "2026-06-01T00:00:00Z")])
    hi.merge_source(hist, tmp_path / "other.db", log=lambda _m: None)

    stats = hi.merge_source(hist, src, log=lambda _m: None)
    assert (stats.sessions_added, stats.runs_added, stats.events_added, stats.unmapped) == (2, 2, 4, [])
    pk = hist.execute("SELECT session_pk FROM sessions WHERE session_uuid = 'aaa'").fetchone()[0]
    assert hist.execute("SELECT session_pk FROM runs WHERE run_id = 'run-aaa'").fetchone()[0] == pk
    # the run keeps its raw-transcript path for session-roles, under a remapped source_id
    assert hist.execute("SELECT s.path FROM runs r JOIN sources s ON s.source_id = r.primary_source_id "
                        "WHERE r.run_id = 'run-aaa'").fetchone()[0] == "/raw/aaa.jsonl"
    tool = hist.execute("SELECT text FROM events WHERE event_id = 'ev-aaa-2'").fetchone()[0]
    assert len(tool) <= TOOL_CAP_CHARS and SENTINEL in tool and MIDDLE not in tool
    assert hist.execute("SELECT COUNT(*) FROM events WHERE payload_json IS NOT NULL").fetchone()[0] == 0
    assert _hits(hist, "aaaword") == 1 and _hits(hist, "head") == 3
    fts.check(hist)

    again = hi.merge_source(hist, src, log=lambda _m: None)
    assert (again.sessions_added, again.events_added) == (0, 0)


def test_bulk_merge_rebuilds_the_index_once(tmp_path):
    src = _store(tmp_path / "snap.db", [(1, "aaa", "2026-07-01T00:00:00Z")])
    hist = agentlogs.connect(tmp_path / "history.db")
    hi.merge_source(hist, src, bulk=True, log=lambda _m: None)
    assert _hits(hist, "aaaword") == 0, "triggers dropped during a bulk merge"
    hi.finish_bulk(hist)
    assert _hits(hist, "aaaword") == 1
    fts.check(hist)


def test_merge_reads_an_older_schema(tmp_path):
    src = _store(tmp_path / "old.db", [(1, "aaa", "2026-07-01T00:00:00Z")])
    con = sqlite3.connect(src)
    con.execute("DROP INDEX IF EXISTS idx_sessions_role")
    con.execute("ALTER TABLE sessions DROP COLUMN session_role")  # pre-2026-09-27 snapshots
    con.commit()
    con.close()
    hist = agentlogs.connect(tmp_path / "history.db")
    stats = hi.merge_source(hist, src, log=lambda _m: None)
    assert stats.sessions_added == 1
    assert hist.execute("SELECT session_role FROM sessions").fetchone()[0] is None


def test_append_live_takes_exactly_what_prune_will_remove(tmp_path):
    live = _store(tmp_path / "live.db", [(1, "old", "2020-01-01T00:00:00Z"), (2, "new", "2999-01-01T00:00:00Z")])
    hist = agentlogs.connect(tmp_path / "history.db")
    hi.append_live(hist, live, keep_days=30, log=lambda _m: None)
    assert [r[0] for r in hist.execute("SELECT session_uuid FROM sessions")] == ["old"]
    assert hi.missing_from_history(hist, live, "2999-12-31") == ["new"]


def test_append_live_fails_when_a_session_did_not_land(tmp_path, monkeypatch):
    """Positive control for the pre-prune guarantee."""
    live = _store(tmp_path / "live.db", [(1, "old", "2020-01-01T00:00:00Z")])
    hist = agentlogs.connect(tmp_path / "history.db")
    monkeypatch.setattr(hi, "merge_source", lambda *a, **k: hi.MergeStats(source="noop"))
    with pytest.raises(RuntimeError, match="prune would lose them"):
        hi.append_live(hist, live, keep_days=30, log=lambda _m: None)


def test_sql_is_read_only_and_describe_lists_the_core_tables(tmp_path):
    path = _store(tmp_path / "live.db", [(1, "aaa", "2026-07-01T00:00:00Z")])
    db = sqlro.connect_ro(path)
    assert sqlro.run_sql(db, "SELECT COUNT(*) AS n FROM events")[0]["n"] == 2
    with pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM events")
    text = sqlro.describe(db)
    for name in ("sessions", "runs", "events", "tool_calls", "events_fts MATCH"):
        assert name in text
    db.close()


def test_search_all_and_show_reach_history(tmp_path, monkeypatch, capsys):
    live = _store(tmp_path / "live.db", [(1, "fresh", "2026-12-01T00:00:00Z")])
    hist_path = tmp_path / "history.db"
    hist = agentlogs.connect(hist_path)
    hi.merge_source(hist, _store(tmp_path / "snap.db", [(1, "julysession", "2026-07-01T00:00:00Z")]),
                    log=lambda _m: None)
    hist.close()
    monkeypatch.setattr(hi, "DEFAULT_HISTORY_DB", hist_path)

    assert cli.main(["--db", str(live), "search", "question", "--format", "json"]) == 0
    assert "julysession" not in capsys.readouterr().out
    assert cli.main(["--db", str(live), "search", "question", "--all", "--format", "json"]) == 0
    out = capsys.readouterr().out
    assert "julysession" in out and "fresh" in out
    assert cli.main(["--db", str(live), "search", "--fts", "julysessionword OR freshword",
                     "--mode", "event", "--all"]) == 0
    assert capsys.readouterr().out.count("user_message") == 2

    monkeypatch.setattr(agentlogs.db, "DEFAULT_DB_PATH", live)
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", live)
    assert cli.main(["show", "julysession"]) == 0
    assert "julysessionword" in capsys.readouterr().out

    monkeypatch.setattr(hi, "DEFAULT_HISTORY_DB", tmp_path / "absent.db")
    assert cli.main(["--db", str(live), "search", "question", "--all"]) == 0
    assert "[DEGRADED]" in capsys.readouterr().err
