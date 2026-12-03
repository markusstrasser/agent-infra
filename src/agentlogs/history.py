"""The history store: every session that has left the live window, searchable.

The live store (agentlogs.db) keeps 30 days. Before 2026-12-02 everything
older lived only in the zstd snapshot series on 2TBPNY, which an agent cannot
search without decompressing a multi-GB file and attaching it by hand, so in
practice past-window history was never searched. This module merges sessions
into one canonical-schema store on 2TBPNY (history.db), which `agentlogs
search --all`, `show` and `sql --history` read.

What the history store keeps
- sessions, runs, events, tool_calls and run_edges, keyed by their stable ids
  (session_uuid / vendor ids, run_id, event_id, tool_call_id). session_pk is
  reassigned; a temp map carries runs over.
- event text under textcap.cap_history_text: tool output keeps its first and
  last 1 KB. The raw JSONL archive on 2TBPNY keeps the full text.
- sources (by path) and run_configs: the provenance `agentlogs session-roles`
  reads to label sessions indexed before session_role existed (2026-09-27),
  with the raw transcripts on 2TBPNY (--archive-root).
- no payload_json, imports or record_refs (indexer bookkeeping).

Merges are INSERT OR IGNORE, so they are idempotent and order matters only
for which copy of a row wins: merge newest source first, so a session's
best-labelled copy lands before older ones. A session that spans two sources
picks up its missing events from the second.

`append_live` is the retention hook: the archive recipe runs it before
`agentlogs prune`, and it fails unless every session about to leave the live
window is in history (tests/agentlogs/test_history.py).
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import fts
from .textcap import cap_history_text

DEFAULT_HISTORY_DB = Path(os.environ.get(
    "AGENTLOGS_HISTORY_DB", "/Volumes/2TBPNY/agentlogs-archive/history.db",
))

# Columns history never copies (bookkeeping FKs into tables it does not hold).
# runs.primary_source_id is remapped through sources.path instead.
_NULLED = {
    "events": {"import_id", "record_ref_id", "payload_json"},
    "tool_calls": {"import_id", "start_record_ref_id", "end_record_ref_id"},
}
_SESSION_KEYS = (
    "h.session_uuid = s.session_uuid",
    "h.vendor = s.vendor AND h.client = s.client AND h.vendor_session_id = s.vendor_session_id",
    "h.vendor = s.vendor AND h.client = s.client AND h.synthetic_session_key = s.synthetic_session_key",
)
# Source columns each key needs (an old snapshot may lack some).
_KEY_COLUMNS = (
    {"session_uuid"},
    {"vendor", "client", "vendor_session_id"},
    {"vendor", "client", "synthetic_session_key"},
)


def _log(msg: str) -> None:
    print(f"[history] {msg}", file=sys.stderr, flush=True)


@dataclass
class MergeStats:
    source: str
    sessions_seen: int = 0
    sessions_added: int = 0
    runs_added: int = 0
    events_added: int = 0
    tool_calls_added: int = 0
    unmapped: list[str] = field(default_factory=list)
    seconds: float = 0.0


def _cols(db: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [r[1] for r in db.execute(f'PRAGMA {schema}.table_info("{table}")')]


def _common(db: sqlite3.Connection, table: str) -> list[str]:
    src = set(_cols(db, "src", table))
    return [c for c in _cols(db, "main", table) if c in src]


def _count(db: sqlite3.Connection, table: str) -> int:
    return db.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0]


def merge_source(
    db: sqlite3.Connection,
    source: Path | str,
    *,
    before: str | None = None,
    bulk: bool = False,
    log=_log,
) -> MergeStats:
    """Merge sessions from an agentlogs store (live DB or a decompressed
    snapshot, any schema version) into the history store `db`.

    before: only sessions with start_ts < before (ISO). bulk: drop the FTS
    triggers for the merge and leave them dropped; call `finish_bulk` once
    after the last bulk merge.
    """
    t0 = time.monotonic()
    stats = MergeStats(source=str(source))
    db.create_function("history_cap", 4, cap_history_text, deterministic=True)
    db.execute("PRAGMA foreign_keys=OFF")  # bookkeeping FKs are nulled; see prune.py note 3
    db.execute("ATTACH DATABASE ? AS src", (str(source),))
    try:
        if bulk:
            fts.drop_triggers(db)
        where = "s.start_ts < :before" if before else "1=1"
        params = {"before": before} if before else {}
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("DROP TABLE IF EXISTS temp.picked")
            db.execute(f"CREATE TEMP TABLE picked AS SELECT s.session_pk AS src_pk FROM src.sessions s WHERE {where}", params)
            stats.sessions_seen = db.execute("SELECT COUNT(*) FROM temp.picked").fetchone()[0]

            n0 = {t: _count(db, t) for t in ("sessions", "runs", "events", "tool_calls")}
            scols = [c for c in _common(db, "sessions") if c != "session_pk"]
            db.execute(
                f"INSERT OR IGNORE INTO main.sessions ({', '.join(scols)}) "
                f"SELECT {', '.join('s.' + c for c in scols)} FROM src.sessions s "
                "JOIN temp.picked p ON p.src_pk = s.session_pk"
            )
            src_cols = set(_cols(db, "src", "sessions"))
            keys = [k for k, need in zip(_SESSION_KEYS, _KEY_COLUMNS) if need <= src_cols]
            lookup = ", ".join(
                f"(SELECT h.session_pk FROM main.sessions h WHERE {k})" for k in keys
            ) + ", NULL"
            uuid = "s.session_uuid" if "session_uuid" in src_cols else "NULL"
            db.execute("DROP TABLE IF EXISTS temp.pkmap")
            db.execute(
                "CREATE TEMP TABLE pkmap AS SELECT s.session_pk AS src_pk, "
                f"COALESCE({lookup}) AS hist_pk, {uuid} AS uuid "
                "FROM src.sessions s JOIN temp.picked p ON p.src_pk = s.session_pk"
            )
            db.execute("CREATE INDEX temp.pkmap_src ON pkmap(src_pk)")
            stats.unmapped = [
                str(r[0]) for r in db.execute("SELECT COALESCE(uuid, src_pk) FROM temp.pkmap WHERE hist_pk IS NULL")
            ]

            srccols = [c for c in _common(db, "sources") if c != "source_id"]
            db.execute(
                f"INSERT OR IGNORE INTO main.sources ({', '.join(srccols)}) "
                f"SELECT {', '.join('x.' + c for c in srccols)} FROM src.sources x WHERE x.source_id IN ("
                "SELECT r.primary_source_id FROM src.runs r JOIN temp.pkmap m ON m.src_pk = r.session_pk)"
            )
            rcols = _common(db, "runs")
            remap_source = (
                "(SELECT h.source_id FROM main.sources h JOIN src.sources x ON x.path = h.path "
                "WHERE x.source_id = r.primary_source_id)"
            )
            rsel = [
                "m.hist_pk" if c == "session_pk"
                else remap_source if c == "primary_source_id"
                else f"r.{c}"
                for c in rcols
            ]
            db.execute(
                f"INSERT OR IGNORE INTO main.runs ({', '.join(rcols)}) SELECT {', '.join(rsel)} "
                "FROM src.runs r JOIN temp.pkmap m ON m.src_pk = r.session_pk WHERE m.hist_pk IS NOT NULL"
            )
            db.execute("DROP TABLE IF EXISTS temp.picked_runs")
            db.execute(
                "CREATE TEMP TABLE picked_runs AS SELECT r.run_id FROM src.runs r "
                "JOIN temp.pkmap m ON m.src_pk = r.session_pk WHERE m.hist_pk IS NOT NULL"
            )
            db.execute("CREATE INDEX temp.picked_runs_id ON picked_runs(run_id)")

            ecols = _common(db, "events")
            esel = []
            for c in ecols:
                if c in _NULLED["events"]:
                    esel.append("NULL")
                elif c == "text":
                    vk = "e.vendor_kind" if "vendor_kind" in ecols else "NULL"
                    esel.append(f"history_cap(e.kind, {vk}, e.role, e.text)")
                else:
                    esel.append(f"e.{c}")
            db.execute(
                f"INSERT OR IGNORE INTO main.events ({', '.join(ecols)}) SELECT {', '.join(esel)} "
                "FROM src.events e WHERE e.run_id IN (SELECT run_id FROM temp.picked_runs)"
            )

            if "run_configs" in {r[0] for r in db.execute("SELECT name FROM src.sqlite_master WHERE type='table'")}:
                ccols = _common(db, "run_configs")
                db.execute(
                    f"INSERT OR IGNORE INTO main.run_configs ({', '.join(ccols)}) "
                    f"SELECT {', '.join('x.' + c for c in ccols)} FROM src.run_configs x "
                    "WHERE x.run_id IN (SELECT run_id FROM temp.picked_runs)"
                )
            tcols = _common(db, "tool_calls")
            tsel = ["NULL" if c in _NULLED["tool_calls"] else f"t.{c}" for c in tcols]
            db.execute(
                f"INSERT OR IGNORE INTO main.tool_calls ({', '.join(tcols)}) SELECT {', '.join(tsel)} "
                "FROM src.tool_calls t WHERE t.run_id IN (SELECT run_id FROM temp.picked_runs)"
            )
            if "run_edges" in {r[0] for r in db.execute("SELECT name FROM src.sqlite_master WHERE type='table'")}:
                ecols2 = _common(db, "run_edges")
                db.execute(
                    f"INSERT OR IGNORE INTO main.run_edges ({', '.join(ecols2)}) "
                    f"SELECT {', '.join('x.' + c for c in ecols2)} FROM src.run_edges x "
                    "WHERE x.src_run_id IN (SELECT run_id FROM temp.picked_runs) "
                    "AND x.dst_run_id IN (SELECT run_id FROM main.runs)"
                )
            n1 = {t: _count(db, t) for t in n0}
            stats.sessions_added = n1["sessions"] - n0["sessions"]
            stats.runs_added = n1["runs"] - n0["runs"]
            stats.events_added = n1["events"] - n0["events"]
            stats.tool_calls_added = n1["tool_calls"] - n0["tool_calls"]
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    finally:
        db.execute("DETACH DATABASE src")
        db.execute("PRAGMA foreign_keys=ON")
    stats.seconds = round(time.monotonic() - t0, 1)
    log(f"{source}: {stats.sessions_seen} sessions seen, +{stats.sessions_added} sessions, "
        f"+{stats.events_added} events, {len(stats.unmapped)} unmapped, {stats.seconds}s")
    return stats


def finish_bulk(db: sqlite3.Connection) -> None:
    """Rebuild the search index from content and restore the triggers."""
    fts.rebuild(db)
    fts.create_triggers(db)
    fts.optimize(db)


def missing_from_history(db: sqlite3.Connection, live: Path | str, before: str) -> list[str]:
    """Live sessions older than `before` that history does not hold."""
    db.execute("ATTACH DATABASE ? AS src", (str(live),))
    try:
        cond = " OR ".join(f"({k})" for k in _SESSION_KEYS)
        return [
            str(r[0]) for r in db.execute(
                "SELECT COALESCE(s.session_uuid, s.session_pk) FROM src.sessions s "
                f"WHERE s.start_ts < ? AND NOT EXISTS (SELECT 1 FROM main.sessions h WHERE {cond})",
                (before,),
            )
        ]
    finally:
        db.execute("DETACH DATABASE src")


def append_live(db: sqlite3.Connection, live: Path | str, keep_days: int, log=_log) -> MergeStats:
    """Merge live sessions about to be pruned; raise unless all landed."""
    # prune.py's own cutoff expression, so the two select the same sessions
    before = db.execute("SELECT datetime('now', ?)", (f"-{keep_days} days",)).fetchone()[0]
    stats = merge_source(db, live, before=before, log=log)
    missing = missing_from_history(db, live, before)
    if missing:
        raise RuntimeError(
            f"{len(missing)} live sessions older than {before} are not in history "
            f"(first: {missing[:3]}); prune would lose them"
        )
    return stats
