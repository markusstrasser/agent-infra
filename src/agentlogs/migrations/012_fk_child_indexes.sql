-- agentlogs migration 012 — index the remaining FK child columns.
--
-- With PRAGMA foreign_keys=ON, deleting or re-keying a parent row makes SQLite
-- look up its child rows by the FK column. Without an index leading with that
-- column the lookup is a full scan of the child table, once per parent row
-- (the same trap as migration 005). On 2026-12-01 a parser-version re-import
-- ran _cleanup_source_data's DELETE FROM tool_calls with ~1k rows per source;
-- each delete scanned all 148k file_touches for the ON DELETE CASCADE, so the
-- re-import managed about three Claude sources per ten minutes (sampled: all
-- time in sqlite3BtreeNext under that DELETE).
--
-- tests/agentlogs/test_schema.py asserts every FK child column has a leading
-- index, so a new FK without one fails there.

CREATE INDEX IF NOT EXISTS idx_file_touches_tool_call ON file_touches(tool_call_id);
CREATE INDEX IF NOT EXISTS idx_run_edges_dst_run ON run_edges(dst_run_id);
CREATE INDEX IF NOT EXISTS idx_runs_primary_source ON runs(primary_source_id);

ANALYZE file_touches;
ANALYZE run_edges;
ANALYZE runs;

PRAGMA user_version = 12;
