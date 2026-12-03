"""Stored-text caps: one function (textcap.cap_event_text) for ingest and
the compact backfill, so a row reads the same whenever it was indexed, and
cap_history_text for the history store, which also caps tool output."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import agentlogs
from agentlogs import compact as cp
from agentlogs import fts
from agentlogs import index as ix
from agentlogs.textcap import (
    CAP_CHARS, SENTINEL, TOOL_CAP_CHARS, TOOL_HEAD_CHARS, cap_event_text, cap_history_text,
    cap_text,
)

# Single-token markers: FTS5 reads '-' as an operator.
HEAD_MARK = "leadingsystemprompt"
MID_MARK = "middleofthepastedfile"
TAIL_MARK = "trailinginstruction"
_PAD = "pad " * 3_000                # ~12KB each side
BIG = f"{HEAD_MARK} {_PAD}{MID_MARK} {_PAD}{TAIL_MARK}"


# ---------------------------------------------------------------- cap_text

def test_short_text_is_untouched():
    assert cap_text("hello") == "hello"
    exact = "y" * CAP_CHARS
    assert cap_text(exact) == exact
    assert cap_text(None) is None
    assert cap_text("") == ""


def test_cap_keeps_head_and_tail_and_drops_the_middle():
    out = cap_text(BIG)
    assert out.startswith(HEAD_MARK) and out.endswith(TAIL_MARK)
    assert MID_MARK not in out
    assert SENTINEL in out


def test_cap_never_grows_a_row_and_is_idempotent():
    just_over = "z" * (CAP_CHARS + 1)
    assert len(cap_text(just_over)) <= CAP_CHARS + 1
    once = cap_text(BIG)
    assert cap_text(once) == once and once.count(SENTINEL) == 1


def test_history_tool_output_cap_is_bounded_and_idempotent():
    huge = "q" * 50_000_000
    capped = cap_history_text("tool_result", None, "tool", huge)
    assert len(capped) <= TOOL_CAP_CHARS
    assert cap_history_text("tool_result", None, "tool", capped) == capped


def test_a_tool_output_quoting_the_marker_is_still_capped():
    text = f"rg found: {SENTINEL} " + "w " * 5_000
    assert len(cap_history_text("tool_result", None, "tool", text)) <= TOOL_CAP_CHARS


# ---------------------------------------------------------------- policy

def test_policy_by_kind():
    # live store: tool output verbatim (operator, 2026-12-02); history: capped
    assert cap_event_text("tool_result", "tool_result", "tool", BIG) == BIG
    out = cap_history_text("tool_result", "tool_result", "tool", BIG)
    assert out.startswith(HEAD_MARK) and out.endswith(TAIL_MARK) and len(out) <= TOOL_CAP_CHARS
    assert MID_MARK not in out
    for args in (("user_message", "meta_injected", "user"), ("developer_message", None, "developer"),
                 ("assistant_message", "message", "assistant")):
        assert cap_history_text(*args, BIG) == cap_event_text(*args, BIG)
    assert cap_event_text("user_message", "meta_injected", "user", BIG) == cap_text(BIG)
    assert cap_event_text("developer_message", None, "developer", BIG) == cap_text(BIG)
    # authored text is stored verbatim
    for kind, vendor_kind, role in (("user_message", "user", "user"),
                                    ("user_message", "message", "user"),
                                    ("assistant_message", "message", "assistant"),
                                    ("error", "GENERIC_error", "tool")):
        assert cap_event_text(kind, vendor_kind, role, BIG) == BIG


def test_codex_adapter_hands_index_verbatim_text_and_labels_injected_context():
    from agentlogs.adapters.codex import _parse_response_item
    from agentlogs.adapters.common import ParsedSource

    parsed = ParsedSource()
    injected = "<recommended_plugins>\n" + BIG
    for i, text in enumerate((BIG, injected)):
        _parse_response_item(
            parsed,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
            raw_key=f"codex:line:{i}", timestamp=None, tool_calls={}, run_id="run-1",
        )
    operator, harness = parsed.events
    assert (operator.vendor_kind, operator.text) == ("message", BIG)
    assert (harness.vendor_kind, harness.text) == ("meta_injected", injected)


# ---------------------------------------------- ingest == backfill (crux)

def _seed(db) -> int:
    db.execute("INSERT INTO sessions (session_pk, vendor, client, vendor_session_id) "
               "VALUES (1, 'codex', 'codex-cli', 's1')")
    db.execute("INSERT INTO sources (source_id, vendor, source_kind, path, sha256, discovered_at) "
               "VALUES (1, 'codex', 'transcript_jsonl', '/tmp/x.jsonl', 'abc', '2026-01-01')")
    db.execute("INSERT INTO runs (run_id, session_pk, vendor, client) VALUES ('r1', 1, 'codex', 'codex-cli')")
    return db.execute(
        "INSERT INTO imports (source_id, source_sha256, parser_name, parser_version, "
        "schema_version, imported_at, success) VALUES (1, 'abc', 'codex', '1', '1', '2026-01-01', 1)"
    ).lastrowid


def _ev(seq, kind, vendor_kind, role, text, payload=None):
    return SimpleNamespace(
        event_id=f"ev{seq}", run_id="r1", seq=seq, ts=None, kind=kind, vendor_kind=vendor_kind,
        vendor_event_id=None, role=role, text=text, payload=payload, parent_event_id=None,
        correlation_id=None, tool_call_id=None, record_key=None,
    )


_ROWS = (
    ("tool_result", "custom_tool_call_output", "tool", BIG),
    ("user_message", "meta_injected", "user", "<recommended_plugins>\n" + BIG),
    ("user_message", "message", "user", BIG),
    ("assistant_message", "message", "assistant", BIG),
)


def test_ingest_and_backfill_store_identical_rows(tmp_path):
    ingested = agentlogs.connect(tmp_path / "ingest.db")
    iid = _seed(ingested)
    parsed = SimpleNamespace(
        records=[], sessions=[], runs=[], run_configs=[], tool_calls=[], file_touches=[], run_edges=[],
        events=[_ev(i, *row, payload={"usage": {"input_tokens": 3}}) for i, row in enumerate(_ROWS, 1)],
    )
    ix._write_parsed(ingested, parsed, source_id=1, import_id=iid, stats=ix.IndexerStats())

    legacy = agentlogs.connect(tmp_path / "legacy.db")
    _seed(legacy)
    for i, (kind, vendor_kind, role, text) in enumerate(_ROWS, 1):
        legacy.execute(
            "INSERT INTO events (event_id, run_id, seq, kind, vendor_kind, role, text, payload_json) "
            "VALUES (?, 'r1', ?, ?, ?, ?, ?, '{\"usage\": 1}')",
            (f"ev{i}", i, kind, vendor_kind, role, text),
        )
    cp.apply_compact(legacy, chunk_rows=2, log=lambda _m: None)

    rows = "SELECT seq, kind, text, payload_json FROM events ORDER BY seq"
    assert ingested.execute(rows).fetchall() == legacy.execute(rows).fetchall()
    stored = dict(ingested.execute("SELECT seq, text FROM events"))
    assert stored[1] == BIG and stored[3] == BIG and stored[4] == BIG
    assert ingested.execute("SELECT COUNT(*) FROM events WHERE payload_json IS NOT NULL").fetchone()[0] == 0
    for db in (ingested, legacy):
        fts.check(db)
        assert db.execute("SELECT COUNT(*) FROM events_fts WHERE events_fts MATCH ?",
                          (TAIL_MARK,)).fetchone()[0] == 4
        assert db.execute("SELECT COUNT(*) FROM events_fts WHERE events_fts MATCH ?",
                          (MID_MARK,)).fetchone()[0] == 3  # tool output + two messages
        db.close()
    assert TOOL_HEAD_CHARS < len(HEAD_MARK) + len(_PAD)
