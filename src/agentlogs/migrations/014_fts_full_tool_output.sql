-- agentlogs migration 014 — index full tool output.
--
-- The operator lifted the live tool-output cap on 2026-12-02 (textcap.py), so
-- the index reads every tool_result row, not only those under the old 2176-
-- character cap. fts.py holds the same statements; tests/agentlogs/test_fts.py
-- keeps them equal. The rebuild reads the whole events table once.

DROP TRIGGER IF EXISTS events_ai;
DROP TRIGGER IF EXISTS events_ad;
DROP TRIGGER IF EXISTS events_au;
DROP TABLE IF EXISTS events_fts;
DROP VIEW IF EXISTS events_fts_content;

CREATE VIEW events_fts_content AS SELECT rowid AS id, text FROM events WHERE (kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call', 'tool_result'));

CREATE VIRTUAL TABLE events_fts USING fts5(text, content='events_fts_content', content_rowid='id', tokenize='porter unicode61');

CREATE TRIGGER events_ai AFTER INSERT ON events WHEN (new.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call', 'tool_result')) BEGIN INSERT INTO events_fts(rowid, text) VALUES (new.rowid, new.text); END;

CREATE TRIGGER events_ad AFTER DELETE ON events WHEN (old.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call', 'tool_result')) BEGIN INSERT INTO events_fts(events_fts, rowid, text) VALUES ('delete', old.rowid, old.text); END;

CREATE TRIGGER events_au AFTER UPDATE OF text, kind ON events BEGIN INSERT INTO events_fts(events_fts, rowid, text) SELECT 'delete', old.rowid, old.text WHERE (old.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call', 'tool_result')); INSERT INTO events_fts(rowid, text) SELECT new.rowid, new.text WHERE (new.kind IN ('user_message', 'assistant_message', 'reasoning', 'error', 'tool_call', 'tool_result')); END;

INSERT INTO events_fts(events_fts) VALUES ('rebuild');

PRAGMA user_version = 14;
