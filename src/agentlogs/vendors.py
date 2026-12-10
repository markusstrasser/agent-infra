"""Canonical vendor storage, archival, role-tracking, and local-store registry.

One definition shared by:
- scripts/archive_raw_logs.py   (raw_log_vendors)
- scripts/compress_archive.py   (archive_vendor_names)
- scripts/doctor.py             (role_tracked_vendors)
- src/agentlogs/stores.py       (maintain_stores)

Adding a new agent harness means adding one VendorSpec here (plus an adapter in
src/agentlogs/adapters/ if indexed into agentlogs.db). Local store bloat rules
use three composable primitives — SqliteColumnCapRule, SqliteRetentionRule, and
DirAgePruneRule — so heterogeneous harnesses share one audited retention engine.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .paths import AGY_DIR, CODEX_DIR, CURSOR_DIR, OPENCODE_DIR, PROJECTS_DIR


@dataclass(frozen=True)
class RawLogSpec:
    """On-disk raw transcript glob(s) matching the vendor adapter's discovery set."""

    base_dir: Path
    glob: str
    extra_globs: tuple[str, ...] = ()

    @property
    def globs(self) -> tuple[str, ...]:
        return (self.glob, *self.extra_globs)


@dataclass(frozen=True)
class SqliteColumnCapRule:
    """Truncate oversized text columns in place, then disk-gated VACUUM."""

    name: str
    db_path: Path
    table: str
    columns: tuple[str, ...]
    max_chars: int = 10_000


@dataclass(frozen=True)
class SqliteRetentionRule:
    """Prune rows older than a retention cutoff, optionally archiving the DB first.

    When `archive_before_prune=True`, the full DB is snapshotted, verified with
    `PRAGMA integrity_check`, and compressed to `<dest>/<archive_subdir>/`
    BEFORE any DELETE runs. Missing mount or failed verification aborts the
    prune (fail closed).
    """

    name: str
    db_path: Path
    count_sql: str
    delete_sqls: tuple[str, ...]
    # Bytes of row payload the delete would free (:cutoff bound), for the dry-run
    # estimate. Required so a new rule cannot silently report "save 0 MB".
    estimate_sql: str
    cutoff_unit: Literal["s", "ms"] = "ms"
    archive_before_prune: bool = False
    archive_subdir: str = ""
    use_foreign_keys: bool = True
    default_keep_days: int | None = None


@dataclass(frozen=True)
class DirAgePruneRule:
    """Prune stale scratch/snapshot directories whose full subtree mtime < cutoff."""

    name: str
    base_dir: Path
    glob: str
    default_keep_days: int = 14
    prune_empty_parents: bool = True


StoreRule = SqliteColumnCapRule | SqliteRetentionRule | DirAgePruneRule


@dataclass(frozen=True)
class VendorSpec:
    name: str
    raw_log: RawLogSpec | None = None
    tracks_session_role: bool = False
    stores: tuple[StoreRule, ...] = ()


def default_vendor_specs(
    *,
    projects_dir: Path | None = None,
    codex_dir: Path | None = None,
    cursor_dir: Path | None = None,
    agy_dir: Path | None = None,
    opencode_dir: Path | None = None,
) -> tuple[VendorSpec, ...]:
    """Return the canonical registry of supported agent harnesses."""
    p_projects = projects_dir or PROJECTS_DIR
    p_codex = codex_dir or CODEX_DIR
    p_cursor = cursor_dir or CURSOR_DIR
    p_agy = agy_dir or AGY_DIR
    p_opencode = opencode_dir or OPENCODE_DIR

    codex_state5_cap = SqliteColumnCapRule(
        name="codex:state_5.threads_cap",
        db_path=p_codex / "state_5.sqlite",
        table="threads",
        columns=("title", "first_user_message", "preview"),
        max_chars=10_000,
    )

    # Codex thread_history_1.sqlite mirrors rollout items in SQLite (~6 GB);
    # raw rollouts >14d are already archived in agentlogs-archive/codex/ and
    # indexed in the agentlogs archive series. Prune threads whose latest item
    # is older than the retention window (default 30d).
    codex_thread_history_prune = SqliteRetentionRule(
        name="codex:thread_history_1.prune",
        db_path=p_codex / "thread_history_1.sqlite",
        count_sql=(
            "SELECT COUNT(*) FROM ("
            "  SELECT thread_id FROM thread_items "
            "  GROUP BY thread_id HAVING MAX(created_at_ms) < :cutoff"
            ")"
        ),
        delete_sqls=(
            "DROP TABLE IF EXISTS temp._prune_threads",
            "CREATE TEMP TABLE _prune_threads (thread_id TEXT PRIMARY KEY)",
            (
                "INSERT INTO _prune_threads (thread_id) "
                "SELECT thread_id FROM thread_items "
                "GROUP BY thread_id HAVING MAX(created_at_ms) < :cutoff"
            ),
            "DELETE FROM thread_items WHERE thread_id IN (SELECT thread_id FROM _prune_threads)",
            "DELETE FROM thread_turns WHERE thread_id IN (SELECT thread_id FROM _prune_threads)",
            "DELETE FROM thread_history_projection_state WHERE thread_id IN (SELECT thread_id FROM _prune_threads)",
            "DELETE FROM thread_realtime_items WHERE thread_id IN (SELECT thread_id FROM _prune_threads)",
            "DROP TABLE IF EXISTS temp._prune_threads",
        ),
        estimate_sql=(
            "WITH doomed AS ("
            "  SELECT thread_id FROM thread_items "
            "  GROUP BY thread_id HAVING MAX(created_at_ms) < :cutoff"
            ") SELECT "
            "  (SELECT COALESCE(SUM(LENGTH(CAST(item_json AS BLOB))), 0) FROM thread_items "
            "   WHERE thread_id IN (SELECT thread_id FROM doomed)) "
            "+ (SELECT COALESCE(SUM(LENGTH(CAST(item_json AS BLOB))), 0) FROM thread_realtime_items "
            "   WHERE thread_id IN (SELECT thread_id FROM doomed))"
        ),
        cutoff_unit="ms",
        archive_before_prune=False,
        archive_subdir="codex",
        use_foreign_keys=False,
    )

    # OpenCode stores full session_v2 + session_message + session_part inside
    # opencode.db (not yet indexed in agentlogs.db), so ALWAYS archive a verified
    # snapshot to 2TBPNY/agentlogs-archive/opencode/ before pruning old rows.
    # Preserves parent sessions of surviving newer sessions.
    opencode_db_prune = SqliteRetentionRule(
        name="opencode:opencode.db.prune",
        db_path=p_opencode / "opencode.db",
        count_sql=(
            "SELECT "
            "  (SELECT COUNT(*) FROM session_v2 "
            "   WHERE time_updated < :cutoff "
            "     AND id NOT IN ("
            "       SELECT DISTINCT parent_id FROM session_v2 "
            "       WHERE parent_id IS NOT NULL AND time_updated >= :cutoff"
            "     )) "
            "+ (SELECT COUNT(*) FROM session WHERE time_updated < :cutoff)"
        ),
        delete_sqls=(
            (
                "DELETE FROM session_v2 "
                "WHERE time_updated < :cutoff "
                "  AND id NOT IN ("
                "    SELECT DISTINCT parent_id FROM session_v2 "
                "    WHERE parent_id IS NOT NULL AND time_updated >= :cutoff"
                "  )"
            ),
            "DELETE FROM session WHERE time_updated < :cutoff",
            (
                "DELETE FROM blob "
                "WHERE NOT EXISTS (SELECT 1 FROM blob_ref WHERE blob_ref.hash = blob.hash)"
            ),
        ),
        estimate_sql=(
            "WITH doomed AS ("
            "  SELECT id FROM session_v2 WHERE time_updated < :cutoff "
            "    AND id NOT IN ("
            "      SELECT DISTINCT parent_id FROM session_v2 "
            "      WHERE parent_id IS NOT NULL AND time_updated >= :cutoff)"
            "), legacy AS (SELECT id FROM session WHERE time_updated < :cutoff) "
            "SELECT "
            "  (SELECT COALESCE(SUM(LENGTH(CAST(data AS BLOB))), 0) FROM session_message "
            "   WHERE session_id IN (SELECT id FROM doomed)) "
            "+ (SELECT COALESCE(SUM(LENGTH(CAST(data AS BLOB))), 0) FROM session_part "
            "   WHERE session_id IN (SELECT id FROM doomed)) "
            "+ (SELECT COALESCE(SUM(LENGTH(CAST(data AS BLOB))), 0) FROM message "
            "   WHERE session_id IN (SELECT id FROM legacy)) "
            "+ (SELECT COALESCE(SUM(LENGTH(CAST(data AS BLOB))), 0) FROM part "
            "   WHERE session_id IN (SELECT id FROM legacy)) "
            "+ (SELECT COALESCE(SUM(LENGTH(data)), 0) FROM blob "
            "   WHERE hash IN (SELECT hash FROM blob_ref WHERE session_id IN (SELECT id FROM doomed)) "
            "     AND hash NOT IN (SELECT hash FROM blob_ref "
            "                      WHERE session_id NOT IN (SELECT id FROM doomed)))"
        ),
        cutoff_unit="ms",
        archive_before_prune=True,
        archive_subdir="opencode",
        use_foreign_keys=True,
    )

    # OpenCode per-turn git undo snapshots live under snapshot/<project>/<hash>.
    opencode_snapshots_prune = DirAgePruneRule(
        name="opencode:snapshot_dirs.prune",
        base_dir=p_opencode / "snapshot",
        glob="*/*",
        default_keep_days=14,
        prune_empty_parents=True,
    )

    return (
        VendorSpec(
            name="claude",
            raw_log=RawLogSpec(p_projects, "**/*.jsonl"),
            tracks_session_role=True,
        ),
        VendorSpec(
            name="codex",
            raw_log=RawLogSpec(
                p_codex / "sessions",
                "**/*.jsonl",
                extra_globs=("**/*.jsonl.zst",),
            ),
            tracks_session_role=True,
            stores=(codex_state5_cap, codex_thread_history_prune),
        ),
        VendorSpec(
            name="cursor",
            raw_log=RawLogSpec(p_cursor / "projects", "*/agent-transcripts/*/*.jsonl"),
            tracks_session_role=True,
        ),
        VendorSpec(
            name="agy",
            raw_log=RawLogSpec(p_agy / "brain", "*/.system_generated/logs/transcript*.jsonl"),
            tracks_session_role=True,
        ),
        VendorSpec(
            name="opencode",
            raw_log=None,
            tracks_session_role=False,
            stores=(opencode_db_prune, opencode_snapshots_prune),
        ),
        VendorSpec(name="gemini"),
        VendorSpec(name="kimi"),
    )


def raw_log_vendors() -> dict[str, tuple[Path, tuple[str, ...]]]:
    """Vendor -> (base_dir, globs) mapping for file-based raw log archival."""
    return {
        spec.name: (spec.raw_log.base_dir, spec.raw_log.globs)
        for spec in default_vendor_specs()
        if spec.raw_log is not None
    }


def archive_vendor_names() -> tuple[str, ...]:
    """Vendors whose raw logs live under agentlogs-archive/<vendor>/."""
    return tuple(
        spec.name for spec in default_vendor_specs() if spec.raw_log is not None
    )


def role_tracked_vendors() -> tuple[str, ...]:
    """Vendors checked for non-NULL session_role by doctor.py."""
    return tuple(
        spec.name for spec in default_vendor_specs() if spec.tracks_session_role
    )


__all__ = [
    "DirAgePruneRule",
    "RawLogSpec",
    "SqliteColumnCapRule",
    "SqliteRetentionRule",
    "StoreRule",
    "VendorSpec",
    "archive_vendor_names",
    "default_vendor_specs",
    "raw_log_vendors",
    "role_tracked_vendors",
]
