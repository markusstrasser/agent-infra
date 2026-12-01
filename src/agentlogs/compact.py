"""Apply the ingest-time storage policy to rows indexed before it.

Two passes over events, then one VACUUM:
- payload_json -> NULL. Ingest stopped writing it on 2026-12-01: no query
  reads it (consumer audits 2026-07-14 and 2026-12-01), it held 1.8 GB of a
  10 GB store (1.6 GB of it base64 images), and the raw JSONL keeps it.
- text -> textcap.cap_event_text, the function ingest calls, so a backfilled
  row and a freshly indexed one are identical.

The passes walk rowid ranges and commit each range, so an interrupted run
keeps what it finished and a rerun skips it: both predicates select only rows
still to change. The search-index triggers fire only on text or kind
changes of indexed kinds (fts.py), so the payload pass and the tool-output
caps never touch the index. Reversible only by re-indexing from the raw JSONL.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from dataclasses import dataclass

from . import fts
from .textcap import BACKFILL_WHERE, cap_event_text

CHUNK_ROWS = 20_000


def _log(msg: str) -> None:
    print(f"[compact] {msg}", file=sys.stderr, flush=True)


@dataclass
class CompactPlan:
    payload_rows: int = 0
    payload_bytes: int = 0
    text_rows: int = 0
    text_bytes_saved: int = 0
    size_before_mb: float = 0.0
    size_after_mb: float | None = None
    vacuum_skipped: str | None = None


def _db_size_mb(db: sqlite3.Connection) -> float:
    page_count, page_size = db.execute(
        "SELECT page_count, page_size FROM pragma_page_count(), pragma_page_size()"
    ).fetchone()
    return page_count * page_size / 1_048_576


_PAYLOADS = (
    "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(payload_json AS BLOB))), 0) FROM events "
    "WHERE rowid >= ? AND rowid < ? AND payload_json IS NOT NULL"
)
_TEXTS = (
    "SELECT rowid, kind, vendor_kind, role, text FROM events "
    f"WHERE rowid >= ? AND rowid < ? AND ({BACKFILL_WHERE})"
)


def _ranges(db: sqlite3.Connection, chunk_rows: int):
    lo, hi = db.execute("SELECT MIN(rowid), MAX(rowid) FROM events").fetchone()
    if lo is None:
        return
    for start in range(lo, hi + 1, chunk_rows):
        yield start, start + chunk_rows


def _text_rewrites(db: sqlite3.Connection, lo: int, hi: int) -> list[tuple[str, int, int]]:
    """(new text, rowid, bytes saved) for each row in [lo, hi) to cap."""
    out = []
    for rowid, kind, vendor_kind, role, text in db.execute(_TEXTS, (lo, hi)):
        capped = cap_event_text(kind, vendor_kind, role, text)
        if capped != text:
            out.append((capped, rowid, len(text.encode()) - len(capped.encode())))
    return out


def plan_compact(db: sqlite3.Connection, chunk_rows: int = CHUNK_ROWS) -> CompactPlan:
    """Cost both passes without writing (reads every candidate row)."""
    plan = CompactPlan(size_before_mb=_db_size_mb(db))
    for lo, hi in _ranges(db, chunk_rows):
        n, size = db.execute(_PAYLOADS, (lo, hi)).fetchone()
        plan.payload_rows += n
        plan.payload_bytes += size
        rewrites = _text_rewrites(db, lo, hi)
        plan.text_rows += len(rewrites)
        plan.text_bytes_saved += sum(saved for _, _, saved in rewrites)
    return plan


def apply_compact(db: sqlite3.Connection, chunk_rows: int = CHUNK_ROWS, log=_log) -> CompactPlan:
    plan = CompactPlan(size_before_mb=_db_size_mb(db))
    t0 = time.monotonic()
    ranges = list(_ranges(db, chunk_rows))
    for i, (lo, hi) in enumerate(ranges, 1):
        db.execute("BEGIN IMMEDIATE")
        try:
            n, size = db.execute(_PAYLOADS, (lo, hi)).fetchone()
            if n:
                db.execute(
                    "UPDATE events SET payload_json = NULL "
                    "WHERE rowid >= ? AND rowid < ? AND payload_json IS NOT NULL",
                    (lo, hi),
                )
            rewrites = _text_rewrites(db, lo, hi)
            if rewrites:
                db.executemany(
                    "UPDATE events SET text = ? WHERE rowid = ?",
                    [(text, rowid) for text, rowid, _ in rewrites],
                )
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        plan.payload_rows += n
        plan.payload_bytes += size
        plan.text_rows += len(rewrites)
        plan.text_bytes_saved += sum(saved for _, _, saved in rewrites)
        if i % 10 == 0 or i == len(ranges):
            log(f"{i}/{len(ranges)} ranges: {plan.payload_rows:,} payloads "
                f"({plan.payload_bytes / 2**20:,.0f} MB), {plan.text_rows:,} texts capped "
                f"({plan.text_bytes_saved / 2**20:,.0f} MB) ({time.monotonic() - t0:.0f}s)")

    from .prune import _VACUUM_FREELIST_FRACTION, truncate_wal, vacuum_if_room
    if plan.text_rows:
        log("merging search-index segments...")
        fts.optimize(db)
    # Gate on free pages, not on this run's changes: a rerun after a skipped
    # or interrupted VACUUM changes nothing and must still shrink the file.
    pages, freelist = db.execute(
        "SELECT page_count, freelist_count FROM pragma_page_count(), pragma_freelist_count()"
    ).fetchone()
    if pages and freelist / pages >= _VACUUM_FREELIST_FRACTION:
        plan.vacuum_skipped = vacuum_if_room(db, log=log)
    truncate_wal(db)
    plan.size_after_mb = _db_size_mb(db)
    return plan
