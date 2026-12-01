"""Tests for agentlogs compact (write-only payload reclaim: status_update + text-backed)."""
from __future__ import annotations

import json
import sqlite3

from agentlogs.compact import (
    apply_compact_status_payloads,
    plan_compact_inline_binary,
    plan_compact_status_payloads,
    plan_compact_text_backed_payloads,
)
from agentlogs.index import TEXT_BACKED_PAYLOADLESS_KINDS, strip_inline_binary, trim_payload

# The two shapes that held 1.6GB of base64 in agentlogs.db (2026-12-01).
_B64 = "iVBORw0KGgoAAAANSUhEUgAA" + "QUJD" * 2000
_FILE_SHAPE = {"type": "image", "file": {"base64": _B64, "type": "image/png",
                                         "dimensions": {"originalWidth": 800}}}
_MEDIA_SHAPE = {"media": [[{"type": "image", "source": {"type": "base64",
                                                         "media_type": "image/png", "data": _B64}}]]}


def _db(tmp_path) -> sqlite3.Connection:
    db = sqlite3.connect(tmp_path / "t.db")
    db.executescript("""
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY,
            kind TEXT,
            text TEXT,
            payload_json TEXT
        );
        INSERT INTO events VALUES (1, 'status_update', NULL, '{"spin": "x"}');
        INSERT INTO events VALUES (2, 'tool_call', 'Bash(ls)', '{"args": 1}');
        INSERT INTO events VALUES (3, 'status_update', NULL, NULL);
        INSERT INTO events VALUES (4, 'tool_result', 'stdout here', '{"stdout": "stdout here"}');
        INSERT INTO events VALUES (5, 'tool_result', '', '{"isImage": true}');
        INSERT INTO events VALUES (6, 'reasoning', '[reasoning]', '{"encrypted_content": "gAAA"}');
        INSERT INTO events VALUES (7, 'token_usage', NULL, '{"in": 5, "out": 9}');
        INSERT INTO events VALUES (8, 'error', 'traceback...', '{"call_id": "c1"}');
    """)
    return db


def test_compact_both_passes(tmp_path):
    db = _db(tmp_path)

    status = plan_compact_status_payloads(db)
    assert status.rows == 1

    text_backed = plan_compact_text_backed_payloads(db)
    # rows 2 (tool_call), 4 (tool_result), 6 (reasoning), 8 (error) — NOT row 5
    assert text_backed.rows == 4

    out = apply_compact_status_payloads(db)
    assert out.rows == 5  # aggregate of both passes

    nulled = {r[0] for r in db.execute(
        "SELECT event_id FROM events WHERE payload_json IS NULL").fetchall()}
    assert nulled == {1, 2, 3, 4, 6, 8}


def test_sole_copy_and_unlisted_kinds_survive(tmp_path):
    """Empty-text tool_result keeps its payload (sole DB copy); token_usage is
    not in the kind set and is untouched."""
    db = _db(tmp_path)
    apply_compact_status_payloads(db)

    image_result = db.execute(
        "SELECT payload_json FROM events WHERE event_id = 5").fetchone()[0]
    assert image_result is not None, "text-empty tool_result payload is the sole DB copy"

    usage = db.execute(
        "SELECT payload_json FROM events WHERE event_id = 7").fetchone()[0]
    assert usage is not None, "token_usage is outside the text-backed kind set"


def test_apply_is_idempotent(tmp_path):
    db = _db(tmp_path)
    first = apply_compact_status_payloads(db)
    second = apply_compact_status_payloads(db)
    assert first.rows == 5
    assert second.rows == 0


def test_ingest_predicate_matches_backfill():
    """The crux invariant: trim_payload's text-backed drop (ingest) and the
    compact WHERE clause (backfill) must name the same rows — both load
    TEXT_BACKED_PAYLOADLESS_KINDS from index.py."""
    for kind in TEXT_BACKED_PAYLOADLESS_KINDS:
        # text present → ingest drops the payload entirely
        assert trim_payload({"stdout": "x"}, kind, "some text") is None
        # text empty/None → ingest keeps it (sole copy), matching the backfill guard
        assert trim_payload({"isImage": True}, kind, "") is not None
        assert trim_payload({"isImage": True}, kind, None) is not None
    # unlisted kind with text → key-level trim only, payload survives
    assert trim_payload({"in": 5}, "token_usage", "t") is not None


def test_compact_skips_vacuum_without_room(tmp_path, monkeypatch):
    """2026-11-24: an ungated VACUUM filled the disk. NULLing still lands; the
    VACUUM is skipped with a loud line and the freed pages stay free."""
    from agentlogs import prune as pr

    db = _db(tmp_path)
    db.executemany(
        "INSERT INTO events VALUES (?, 'status_update', NULL, ?)",
        [(100 + i, '{"spin": "' + "x" * 10000 + '"}') for i in range(300)],
    )
    db.commit()
    monkeypatch.setattr(pr, "_free_bytes", lambda path: 0, raising=False)

    apply_compact_status_payloads(db)

    assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0, "VACUUM ran on a full disk"
    assert db.execute(
        "SELECT COUNT(*) FROM events WHERE kind='status_update' AND payload_json IS NOT NULL"
    ).fetchone()[0] == 0


def test_strip_inline_binary_covers_both_claude_shapes():
    for payload in (_FILE_SHAPE, _MEDIA_SHAPE):
        out = json.dumps(strip_inline_binary(payload))
        assert _B64 not in out
        assert "base64 chars elided" in out
    assert strip_inline_binary(_FILE_SHAPE)["file"]["type"] == "image/png"
    # The ingest path applies it to text-empty tool_results, which keep a payload.
    assert _B64 not in json.dumps(trim_payload(_FILE_SHAPE, "tool_result", ""))


def test_strip_inline_binary_leaves_text_alone():
    prose = "error: build failed at combat.rs:42, see log. " * 200
    assert strip_inline_binary({"stdout": prose}) == {"stdout": prose}
    short = "QUJD" * 10
    assert strip_inline_binary({"data": short}) == {"data": short}


def test_compact_backfills_inline_binary(tmp_path):
    db = _db(tmp_path)
    db.execute("INSERT INTO events VALUES (9, 'tool_result', '', ?)", (json.dumps(_MEDIA_SHAPE),))
    db.execute("INSERT INTO events VALUES (10, 'user_message', 'hi', ?)", (json.dumps(_FILE_SHAPE),))
    db.commit()

    plan = plan_compact_inline_binary(db)
    assert plan.rows == 2
    assert plan.payload_bytes > 2 * len(_B64) - 1000

    apply_compact_status_payloads(db)
    for event_id in (9, 10):
        payload = db.execute("SELECT payload_json FROM events WHERE event_id = ?", (event_id,)).fetchone()[0]
        assert _B64 not in payload and "base64 chars elided" in payload
    assert plan_compact_inline_binary(db).rows == 0
