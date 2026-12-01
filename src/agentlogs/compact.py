"""One-shot reclaim of write-only payload bloat in agentlogs.db.

Three passes, mirroring the ingest-side drops in index.trim_payload:
- status_update payloads (never read; dropped at ingest since 2026-06-14)
- text-backed payloads (tool_result/error/reasoning/tool_call envelopes whose
  content lives in events.text; dropped at ingest since 2026-07-14) — the kind
  set is LOADED from index.py, never re-stated, so ingest and backfill cannot
  disagree about what gets dropped. Rows with empty text keep their payload
  (sole DB copy).
- inline base64 inside kept payloads (image/PDF bytes), replaced by the same
  index.strip_inline_binary that ingest applies (since 2026-12-01).
Reversible only via re-index from JSONL.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from .index import INLINE_BINARY_MIN_CHARS, TEXT_BACKED_PAYLOADLESS_KINDS, strip_inline_binary


@dataclass
class CompactPlan:
    kind: str
    rows: int
    payload_bytes: int
    size_before_mb: float
    size_after_mb: float | None = None


def _db_size_mb(db: sqlite3.Connection) -> float:
    page_count, page_size = db.execute(
        "SELECT page_count, page_size FROM pragma_page_count(), pragma_page_size()"
    ).fetchone()
    return page_count * page_size / 1_048_576


def plan_compact_status_payloads(db: sqlite3.Connection) -> CompactPlan:
    row = db.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(LENGTH(payload_json)), 0)
        FROM events
        WHERE kind = 'status_update' AND payload_json IS NOT NULL AND payload_json != ''
        """
    ).fetchone()
    return CompactPlan(
        kind="status_update",
        rows=int(row[0]),
        payload_bytes=int(row[1]),
        size_before_mb=_db_size_mb(db),
    )


_KIND_LIST = ", ".join(f"'{k}'" for k in sorted(TEXT_BACKED_PAYLOADLESS_KINDS))

# Same predicate as index.trim_payload's text-backed drop: kind in the set AND
# text non-empty. Rows with empty text keep their payload (sole DB copy).
_TEXT_BACKED_WHERE = f"""
    kind IN ({_KIND_LIST})
    AND payload_json IS NOT NULL AND payload_json != ''
    AND text IS NOT NULL AND text != ''
"""


def plan_compact_text_backed_payloads(db: sqlite3.Connection) -> CompactPlan:
    row = db.execute(
        f"""
        SELECT COUNT(*), COALESCE(SUM(LENGTH(payload_json)), 0)
        FROM events WHERE {_TEXT_BACKED_WHERE}
        """
    ).fetchone()
    return CompactPlan(
        kind="text_backed",
        rows=int(row[0]),
        payload_bytes=int(row[1]),
        size_before_mb=_db_size_mb(db),
    )


def _inline_binary_rewrites(db: sqlite3.Connection) -> list[tuple[str, int, int]]:
    """(new payload_json, rowid, bytes saved) for each payload that still holds
    inline base64. A short payload cannot hold a long base64 string, so the
    length prefilter is exact, not a heuristic."""
    out: list[tuple[str, int, int]] = []
    for rowid, raw in db.execute(
        "SELECT rowid, payload_json FROM events "
        "WHERE payload_json IS NOT NULL AND LENGTH(payload_json) >= ?",
        (INLINE_BINARY_MIN_CHARS,),
    ):
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        stripped = strip_inline_binary(payload)
        if stripped != payload:
            new = json.dumps(stripped, ensure_ascii=False, separators=(",", ":"))
            out.append((new, rowid, len(raw) - len(new)))
    return out


def plan_compact_inline_binary(db: sqlite3.Connection) -> CompactPlan:
    rewrites = _inline_binary_rewrites(db)
    return CompactPlan(
        kind="inline_binary",
        rows=len(rewrites),
        payload_bytes=sum(saved for _, _, saved in rewrites),
        size_before_mb=_db_size_mb(db),
    )


def apply_compact_status_payloads(db: sqlite3.Connection) -> CompactPlan:
    """All three write-only passes + one VACUUM. Name kept for the CLI's sake;
    the returned plan aggregates the rows/bytes of every pass."""
    status = plan_compact_status_payloads(db)
    text_backed = plan_compact_text_backed_payloads(db)
    rewrites = _inline_binary_rewrites(db)
    plan = CompactPlan(
        kind="status_update+text_backed+inline_binary",
        rows=status.rows + text_backed.rows + len(rewrites),
        payload_bytes=status.payload_bytes + text_backed.payload_bytes
        + sum(saved for _, _, saved in rewrites),
        size_before_mb=status.size_before_mb,
    )
    if plan.rows:
        db.executemany(
            "UPDATE events SET payload_json = ? WHERE rowid = ?",
            [(new, rowid) for new, rowid, _ in rewrites],
        )
        db.execute(
            """
            UPDATE events
            SET payload_json = NULL
            WHERE kind = 'status_update' AND payload_json IS NOT NULL AND payload_json != ''
            """
        )
        db.execute(f"UPDATE events SET payload_json = NULL WHERE {_TEXT_BACKED_WHERE}")
        db.commit()
        from agentlogs.prune import truncate_wal, vacuum_if_room
        vacuum_if_room(db)
        db.commit()
        truncate_wal(db)
    plan.size_after_mb = _db_size_mb(db)
    return plan
