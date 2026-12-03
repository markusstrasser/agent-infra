"""agentlogs compact: NULL payloads and cap injected context over older rows, in
committed rowid ranges that a rerun resumes, then VACUUM if the disk allows."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest

import agentlogs
from agentlogs import compact as cp
from agentlogs import fts
from agentlogs import prune as pr
from agentlogs.textcap import CAP_CHARS

_LONG = "start " + "middle " * 2_000 + " finish"
_B64 = "iVBORw0KGgo" + "QUJD" * 3_000


@pytest.fixture(autouse=True)
def _roomy_disk(monkeypatch):
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 1 << 50, raising=False)


def _db(tmp_path, n: int = 40):
    db = agentlogs.connect(tmp_path / "c.db")
    db.execute("INSERT INTO sessions (session_pk, vendor, client, vendor_session_id) VALUES (1, 'claude', 'cc', 's')")
    db.execute("INSERT INTO runs (run_id, session_pk, vendor, client) VALUES ('r1', 1, 'claude', 'cc')")
    for i in range(n):
        kind, text, payload = [
            ("developer_message", _LONG, '{"file": {"base64": "%s"}}' % _B64),
            ("user_message", "hello there", '{"x": 1}'),
            ("token_usage", None, '{"usage": {"input_tokens": 5}}'),
            ("tool_result", _LONG, None),
        ][i % 4]
        db.execute("INSERT INTO events (event_id, run_id, seq, kind, text, payload_json) "
                   "VALUES (?, 'r1', ?, ?, ?, ?)", (f"e{i}", i, kind, text, payload))
    return db


def _state(db):
    return db.execute("SELECT rowid, text, payload_json FROM events ORDER BY rowid").fetchall()


def test_apply_nulls_payloads_caps_injected_context_and_keeps_search_in_sync(tmp_path):
    db = _db(tmp_path)
    plan = cp.plan_compact(db, chunk_rows=7)
    assert (plan.payload_rows, plan.text_rows) == (30, 10)
    assert db.execute("SELECT COUNT(*) FROM events WHERE payload_json IS NOT NULL").fetchone()[0] == 30

    done = cp.apply_compact(db, chunk_rows=7, log=lambda _m: None)

    assert (done.payload_rows, done.text_rows) == (plan.payload_rows, plan.text_rows)
    assert (done.payload_bytes, done.text_bytes_saved) == (plan.payload_bytes, plan.text_bytes_saved)
    assert db.execute("SELECT COUNT(*) FROM events WHERE payload_json IS NOT NULL").fetchone()[0] == 0
    texts = [t for (t,) in db.execute("SELECT text FROM events WHERE kind = 'developer_message'")]
    assert all(len(t) <= CAP_CHARS and t.startswith("start") and t.endswith("finish") for t in texts)
    tools = [t for (t,) in db.execute("SELECT text FROM events WHERE kind = 'tool_result'")]
    assert tools == [_LONG] * 10, "tool output stays verbatim in the live store (2026-12-02)"
    assert db.execute("SELECT text FROM events WHERE seq = 1").fetchone()[0] == "hello there"
    fts.check(db)
    # developer context is not indexed; the ten verbatim tool outputs are
    assert db.execute("SELECT COUNT(*) FROM events_fts WHERE events_fts MATCH 'middle'").fetchone()[0] == 10
    assert cp.plan_compact(db).payload_rows == 0 and cp.plan_compact(db).text_rows == 0


def test_an_interrupted_run_keeps_finished_ranges_and_a_rerun_completes(tmp_path, monkeypatch):
    reference = _db(tmp_path / "ref")
    cp.apply_compact(reference, chunk_rows=7, log=lambda _m: None)

    db = _db(tmp_path / "cut")
    real = cp.cap_event_text
    calls = {"n": 0}

    def dies_midway(*args):
        calls["n"] += 1
        if calls["n"] == 6:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(cp, "cap_event_text", dies_midway)
    with pytest.raises(KeyboardInterrupt):
        cp.apply_compact(db, chunk_rows=7, log=lambda _m: None)
    partial = db.execute("SELECT COUNT(*) FROM events WHERE payload_json IS NULL AND kind = 'developer_message'").fetchone()[0]
    assert 0 < partial < 10, "earlier ranges committed, the interrupted one rolled back"
    fts.check(db)

    monkeypatch.setattr(cp, "cap_event_text", real)
    cp.apply_compact(db, chunk_rows=7, log=lambda _m: None)
    assert _state(db) == _state(reference)
    fts.check(db)


def test_compact_skips_vacuum_without_room(tmp_path, monkeypatch):
    """2026-11-24: an ungated VACUUM filled the disk. The UPDATEs still land;
    the VACUUM is skipped with a loud line and the freed pages stay free."""
    db = _db(tmp_path, n=400)
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)
    done = cp.apply_compact(db, log=lambda _m: None)
    assert done.vacuum_skipped and "VACUUM SKIPPED" in done.vacuum_skipped
    assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0
    assert db.execute("SELECT COUNT(*) FROM events WHERE payload_json IS NOT NULL").fetchone()[0] == 0


def test_a_rerun_after_a_skipped_vacuum_still_shrinks_the_file(tmp_path, monkeypatch):
    db = _db(tmp_path, n=400)
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)
    first = cp.apply_compact(db, log=lambda _m: None)
    assert first.vacuum_skipped
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 1 << 50, raising=False)
    second = cp.apply_compact(db, log=lambda _m: None)
    assert (second.payload_rows, second.text_rows) == (0, 0)
    assert second.vacuum_skipped is None
    assert second.size_after_mb < first.size_after_mb
    assert db.execute("PRAGMA freelist_count").fetchone()[0] == 0


def test_compact_vacuums_when_there_is_room(tmp_path):
    db = _db(tmp_path, n=400)
    done = cp.apply_compact(db, log=lambda _m: None)
    assert done.vacuum_skipped is None
    assert done.size_after_mb < done.size_before_mb
    assert db.execute("PRAGMA freelist_count").fetchone()[0] == 0


def test_cli_exits_3_when_the_lock_is_busy(tmp_path, monkeypatch):
    from agentlogs import cli, gateway

    class Busy:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            raise gateway.IndexerLockBusy("held")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(gateway, "write_gateway", Busy)
    assert cli.main(["--db", str(tmp_path / "x.db"), "compact", "--yes"]) == 3
