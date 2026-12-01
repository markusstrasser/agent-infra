"""Single definition of the events full-text index.

`events_fts` is an external-content FTS5 table over a view of the events
worth searching:
- what the operator and the agents wrote, plus tool names (dispatch.py's
  anti-pattern scan matches "Read"/"WebSearch" on tool_call rows);
- tool output as stored under the textcap cap (first and last 1 KB), so an
  old error message stays findable. A legacy row longer than the cap is left
  out until `agentlogs compact` caps it; then the UPDATE trigger indexes it.
Status lines, token usage and injected developer context are not indexed. On
2026-12-01 the old index covered all 3.3 GB of event text in 1.45 GB.

Pointing FTS5 at a view, not at `events` with filtered triggers, keeps
`'rebuild'` and the content check honest: both read the same predicate the
triggers use, so a rebuild cannot pull anything else into the index.

Migration 013 creates the same objects. tests/agentlogs/test_fts.py asserts a
fresh database and these statements agree.
"""
from __future__ import annotations

import sqlite3

from .textcap import TOOL_CAP_CHARS, TOOL_OUTPUT_KINDS

FTS_KINDS = ("user_message", "assistant_message", "reasoning", "error", "tool_call")
TRIGGERS = ("events_ai", "events_ad", "events_au")
SEARCHABLE_KINDS = frozenset(FTS_KINDS) | TOOL_OUTPUT_KINDS


def _indexed(alias: str = "") -> str:
    """The predicate for one events row (alias 'new.'/'old.' in triggers)."""
    kinds = ", ".join(f"'{k}'" for k in FTS_KINDS)
    tools = ", ".join(f"'{k}'" for k in sorted(TOOL_OUTPUT_KINDS))
    return (
        f"({alias}kind IN ({kinds}) OR ({alias}kind IN ({tools}) "
        f"AND length({alias}text) <= {TOOL_CAP_CHARS}))"
    )


VIEW_SQL = (
    "CREATE VIEW events_fts_content AS "
    f"SELECT rowid AS id, text FROM events WHERE {_indexed()}"
)
TABLE_SQL = (
    "CREATE VIRTUAL TABLE events_fts USING fts5("
    "text, content='events_fts_content', content_rowid='id', "
    "tokenize='porter unicode61')"
)
# Each statement on its own: executescript() commits implicitly (prune.py
# docstring note 2). The UPDATE trigger names its columns, so payload-only
# updates never touch the index.
TRIGGER_SQL = (
    f"CREATE TRIGGER events_ai AFTER INSERT ON events WHEN {_indexed('new.')} BEGIN "
    "INSERT INTO events_fts(rowid, text) VALUES (new.rowid, new.text); END",
    f"CREATE TRIGGER events_ad AFTER DELETE ON events WHEN {_indexed('old.')} BEGIN "
    "INSERT INTO events_fts(events_fts, rowid, text) VALUES ('delete', old.rowid, old.text); END",
    "CREATE TRIGGER events_au AFTER UPDATE OF text, kind ON events BEGIN "
    "INSERT INTO events_fts(events_fts, rowid, text) "
    f"SELECT 'delete', old.rowid, old.text WHERE {_indexed('old.')}; "
    "INSERT INTO events_fts(rowid, text) "
    f"SELECT new.rowid, new.text WHERE {_indexed('new.')}; END",
)


def drop_triggers(db: sqlite3.Connection) -> None:
    for name in TRIGGERS:
        db.execute(f"DROP TRIGGER IF EXISTS {name}")


def create_triggers(db: sqlite3.Connection) -> None:
    """Replace whatever sync triggers exist with the canonical ones."""
    drop_triggers(db)
    for stmt in TRIGGER_SQL:
        db.execute(stmt)


def rebuild(db: sqlite3.Connection) -> None:
    db.execute("INSERT INTO events_fts(events_fts) VALUES ('rebuild')")


def optimize(db: sqlite3.Connection) -> None:
    """Merge the index segments that incremental inserts leave behind."""
    db.execute("INSERT INTO events_fts(events_fts) VALUES ('optimize')")


def check(db: sqlite3.Connection) -> None:
    """Raise unless the index matches its content. The plain 'integrity-check'
    only checks the index against itself; rank=1 also compares it with the
    content view (missing, stale and ghost rows all fail, SQLite 3.53)."""
    db.execute("INSERT INTO events_fts(events_fts, rank) VALUES ('integrity-check', 1)")
