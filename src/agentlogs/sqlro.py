"""Read-only access to an agentlogs store, for agents writing their own SQL.

`agentlogs sql` and `agentlogs describe` open the database through a
`mode=ro` URI with `query_only` set, and never run migrations: a reader
cannot change the store, and an ad-hoc query cannot trigger a schema
upgrade the way `db.connect` does. (`sqlite3 -readonly` failed with error
14 against the live WAL store on 2026-12-02; the URI form works.)

`describe` is generated from sqlite_master, so it cannot drift from the
schema. The notes it prints are the join path and search syntax an agent
needs and the schema does not say.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

# Tables an agent queries; the rest (sources, imports, record_refs, ...) are
# indexer bookkeeping and listed by name only.
CORE_TABLES = ("sessions", "runs", "events", "tool_calls", "file_touches", "run_edges")

NOTES = """\
Join path: events.run_id -> runs.run_id; runs.session_pk -> sessions.session_pk.
  Open a hit with `agentlogs show <session_uuid>`.
sessions.session_role: operator (a person) | dispatch (claude -p, codex exec) | subagent.
events.kind: user_message, assistant_message, reasoning, tool_call, tool_result, error, ...
  Live store: tool_result text is verbatim. History store: tool output keeps its
  first and last 1 KB (full text in the raw JSONL on 2TBPNY).
Full-text search: events_fts (FTS5, porter tokenizer) over the searchable kinds.
  SELECT e.ts, e.kind, s.session_uuid, snippet(events_fts, -1, '[', ']', '…', 12)
  FROM events_fts JOIN events e ON e.rowid = events_fts.rowid
  JOIN runs r ON r.run_id = e.run_id JOIN sessions s ON s.session_pk = r.session_pk
  WHERE events_fts MATCH 'prc NEAR v2' ORDER BY e.ts DESC LIMIT 20;
  FTS5 syntax: "exact phrase", a OR b, NOT, prefix*, NEAR(a b, 5). The same
  syntax works in `agentlogs search --fts`.
Named views (v_*) are prepared joins; `agentlogs query` lists the named queries.
"""


def connect_ro(path: Path | str) -> sqlite3.Connection:
    """Open the store read-only.

    A WAL reader must create or write the `-shm` index beside the database. A
    sandboxed agent (codex workspace-write, lanes) cannot write `~/.claude`, so
    the plain `mode=ro` open fails with "unable to open database file". Then
    retry with `immutable=1`, which reads the main file without the WAL index:
    sessions committed since the indexer's last checkpoint are not visible, and
    the reader says so on stderr.
    """
    try:
        return _open(path, "mode=ro")
    except sqlite3.OperationalError as error:
        # The sandbox denial reads "unable to open database file"; a read-only
        # directory reads "attempt to write a readonly database".
        if "unable to open" not in str(error) and "readonly" not in str(error):
            raise
    print(f"[DEGRADED] {path}: no write access for the WAL index; opened immutable, "
          "so sessions since the last checkpoint may be missing", file=sys.stderr)
    return _open(path, "mode=ro&immutable=1")


def _open(path: Path | str, params: str) -> sqlite3.Connection:
    db = sqlite3.connect(f"file:{Path(path)}?{params}", uri=True, timeout=30.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("PRAGMA trusted_schema=ON")  # the FTS content view needs it
    db.execute("PRAGMA mmap_size=8589934592")  # same read path as db.connect
    db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()  # opens the WAL index now
    return db


def run_sql(db: sqlite3.Connection, sql: str, limit: int | None = None) -> list[sqlite3.Row]:
    cur = db.execute(sql)
    return cur.fetchmany(limit) if limit else cur.fetchall()


def _columns(db: sqlite3.Connection, name: str) -> str:
    return ", ".join(
        f"{r['name']} {r['type']}".strip() for r in db.execute(f'PRAGMA table_info("{name}")')
    )


def describe(db: sqlite3.Connection, samples: int = 1) -> str:
    """The schema an agent needs, generated from sqlite_master."""
    objects = db.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view') "
        "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'events_fts_%' ORDER BY type, name"
    ).fetchall()
    names = {r["name"] for r in objects}
    out = [f"user_version {db.execute('PRAGMA user_version').fetchone()[0]}", ""]
    out.append("Core tables (rows ~ max rowid):")
    for name in CORE_TABLES:
        if name not in names:
            continue
        approx = db.execute(f'SELECT MAX(rowid) FROM "{name}"').fetchone()[0] or 0
        out.append(f"  {name} (~{approx:,}): {_columns(db, name)}")
        if samples:
            row = db.execute(f'SELECT * FROM "{name}" ORDER BY rowid DESC LIMIT 1').fetchone()
            if row:
                sample = {k: (str(row[k])[:60] if row[k] is not None else None) for k in row.keys()}
                out.append(f"    sample: {sample}")
    views = [r["name"] for r in objects if r["type"] == "view" and r["name"] != "events_fts_content"]
    out += ["", "Views:"] + [f"  {v}: {_columns(db, v)}" for v in views]
    other = sorted(
        r["name"] for r in objects
        if r["type"] == "table" and r["name"] not in CORE_TABLES and r["name"] != "events_fts"
    )
    out += ["", "Other tables: " + ", ".join(other), "", NOTES]
    return "\n".join(out)
