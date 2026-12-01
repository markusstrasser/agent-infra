-- agentlogs migration 013 — index searchable text only.
--
-- events_fts indexed every events.text row: 3.3 GB of text in a 1.45 GB index
-- on 2026-12-01, most of it full tool output. The index now reads a view:
-- messages, reasoning, errors, tool names, and tool output as stored under
-- the textcap cap (first and last 1 KB). fts.py holds the same statements;
-- tests/agentlogs/test_fts.py keeps them equal.
--
-- The old UPDATE trigger fired on any column, so NULLing payload_json
-- rewrote the index entry of every touched row; the new one fires only on
-- text or kind.

DROP TRIGGER IF EXISTS events_ai;
DROP TRIGGER IF EXISTS events_ad;
DROP TRIGGER IF EXISTS events_au;
DROP TABLE IF EXISTS events_fts;

CREATE VIEW events_fts_content AS SELECT rowid AS id, text FROM events WHERE (kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call') OR (kind IN ('tool_result') AND length(text) <= 2176));

CREATE VIRTUAL TABLE events_fts USING fts5(text, content='events_fts_content', content_rowid='id', tokenize='porter unicode61');

CREATE TRIGGER events_ai AFTER INSERT ON events WHEN (new.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call') OR (new.kind IN ('tool_result') AND length(new.text) <= 2176)) BEGIN INSERT INTO events_fts(rowid, text) VALUES (new.rowid, new.text); END;

CREATE TRIGGER events_ad AFTER DELETE ON events WHEN (old.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call') OR (old.kind IN ('tool_result') AND length(old.text) <= 2176)) BEGIN INSERT INTO events_fts(events_fts, rowid, text) VALUES ('delete', old.rowid, old.text); END;

CREATE TRIGGER events_au AFTER UPDATE OF text, kind ON events BEGIN INSERT INTO events_fts(events_fts, rowid, text) SELECT 'delete', old.rowid, old.text WHERE (old.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call') OR (old.kind IN ('tool_result') AND length(old.text) <= 2176)); INSERT INTO events_fts(rowid, text) SELECT new.rowid, new.text WHERE (new.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call') OR (new.kind IN ('tool_result') AND length(new.text) <= 2176)); END;

INSERT INTO events_fts(events_fts) VALUES ('rebuild');

PRAGMA user_version = 13;
