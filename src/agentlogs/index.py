"""Ingest session transcripts into agentlogs.db.

Replaces scripts/runlog.py command_import. Adapter contract unchanged; the
writer is rebuilt against the agentlogs schema:

  - No tool_calls.result_json write (column dropped — see Phase 0 findings)
  - Token counts (input/cached/output/reasoning/total) promoted from
    events.payload_json JSON into structured runs columns at ingest
  - events.payload_json trimmed: text/kind/role/tool_call_id already live in
    dedicated columns; payload carries only vendor-specific metadata that
    doesn't have a column home
  - events/tool_calls/file_touches tagged with import_id FK so re-imports under
    a new parser version can DELETE WHERE import_id IN (…)
  - session_uuid populated (canonical cross-vendor key)
  - indexer_runs row written per index invocation
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

DEFAULT_SOURCE_TIMEOUT_S = 180.0


class _SourceWatchdog:
    """sqlite3 progress handler that aborts a single source's DB work once it
    exceeds a wall-clock budget.

    Why a progress handler and not SIGALRM: the failure that motivated this
    (PID 1897, 18h CPU) was a single `executemany` stuck inside a C-level
    `sqlite3_step` B-tree walk. A Python signal handler only runs between
    bytecodes, so SIGALRM cannot preempt a blocked C call — it would never
    fire. `set_progress_handler` is invoked by SQLite itself every N VM ops and
    can abort the operation at the C level (raising OperationalError), which the
    per-source try/except then turns into a 'failed source, continue' instead of
    an unbounded hang that holds the indexer lock for days.
    """

    def __init__(self, budget_s: float = DEFAULT_SOURCE_TIMEOUT_S):
        self.default_budget_s = budget_s
        self.deadline: float | None = None

    def arm(self, budget_s: float | None = None) -> None:
        self.deadline = time.monotonic() + (budget_s if budget_s is not None else self.default_budget_s)

    def disarm(self) -> None:
        self.deadline = None

    def __call__(self) -> int:  # progress-handler callback
        if self.deadline is not None and time.monotonic() > self.deadline:
            return 1  # non-zero → SQLite aborts the in-flight statement
        return 0

def _scaled_source_timeout_s(path: Path, base_s: float) -> float:
    """Scale per-source DB budget by transcript size.

    Witnessed 2026-06-21: four 43–78MB jsonls hit the flat 180s watchdog every
    run during events executemany on a 4.6GB DB (failures exactly 180s apart).
    Parse is seconds; write scales with event count ≈ file size. Cap below the
    launchd --max-run-seconds budget so one mega-source can't monopolize the run.
    """
    size_mb = path.stat().st_size / (1024 * 1024)
    scaled = 120.0 + size_mb * 12.0
    return min(1200.0, max(base_s, scaled))


from .adapters import ADAPTERS
from .adapters.common import DiscoveredSource, json_dumps

SCHEMA_VERSION = "agentlogs.v1"

# Keys from events.payload that carry token-usage metrics. Different vendors
# nest these differently; each adapter module is responsible for producing a
# payload dict that includes one of these keys when applicable.
_TOKEN_KEY_CANDIDATES = (
    "total_token_usage",    # Gemini
    "token_usage",          # Codex
    "usage",                # Claude
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _db_text(value: Any | None) -> str | None:
    if value is None:
        return None
    return str(value).encode("utf-8", "backslashreplace").decode("utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Token-count extraction from event payloads
# ---------------------------------------------------------------------------

_TOKEN_FIELD_MAP = {
    # column                 -> source-key aliases (first match wins per dict)
    "input_tokens":     ("input", "input_tokens", "prompt_tokens"),
    # cache_read: cheap re-read of a cached prefix (Anthropic cache_read_input_tokens,
    # OpenAI/codex cached_input_tokens, Antigravity cache_read_tokens). Distinct from cache_write below.
    "cached_tokens":    ("cached", "cached_input_tokens", "cached_tokens", "cache_read_input_tokens", "cache_read_tokens"),
    # cache_write: first-time write of a cacheable prefix (Anthropic only). Billed at
    # ~1.25x input, so it must NOT be folded into cached_tokens (~0.1x) or input.
    "cache_write_tokens": ("cache_creation_input_tokens", "cache_write_tokens"),
    "output_tokens":    ("output", "output_tokens", "completion_tokens"),
    "reasoning_tokens": ("thoughts", "reasoning_output_tokens", "reasoning_tokens"),
    "total_tokens":     ("total", "total_tokens"),
}

_TOKEN_ATOM_KEYS = frozenset(
    k for aliases in _TOKEN_FIELD_MAP.values() for k in aliases
)

# Payload keys whose value is a CUMULATIVE running total for the whole run/session
# (each event re-states the running sum), as opposed to a per-call delta. Summing
# these across a run's events is the classic N²-style inflation bug — they must be
# combined by taking the per-field MAX (the final snapshot), not the sum. Codex and
# Gemini both emit token usage under this key; codex also carries a `last_token_usage`
# delta, but the wrapped cumulative dict is what `_find_token_dict` returns first.
_CUMULATIVE_TOKEN_KEYS = frozenset({"total_token_usage"})


def _is_token_dict(d: dict) -> bool:
    """A dict is a token dict if at least 2 of its keys are token atoms AND
    at least half of its values are numeric."""
    matching_keys = [k for k in d.keys() if k in _TOKEN_ATOM_KEYS]
    if len(matching_keys) < 2:
        return False
    numeric_matches = sum(
        1 for k in matching_keys if isinstance(d.get(k), (int, float))
    )
    return numeric_matches >= 2


def _find_token_dict(payload: Any) -> tuple[dict[str, Any], bool] | None:
    """Recursively find a token-usage dict.

    Returns ``(token_dict, is_cumulative)`` or ``None``. ``is_cumulative`` is
    True when the dict was matched under a _CUMULATIVE_TOKEN_KEYS wrapper (a
    running-total snapshot that must be MAX-combined, not summed).

    Matches (a) nested under any _TOKEN_KEY_CANDIDATES, or (b) a bare dict where
    ≥2 keys are token atoms with numeric values (covers Gemini's top-level
    payload).
    """
    if isinstance(payload, dict):
        for key in _TOKEN_KEY_CANDIDATES:
            if key in payload and isinstance(payload[key], dict):
                return payload[key], key in _CUMULATIVE_TOKEN_KEYS
        if _is_token_dict(payload):
            return payload, False
        for value in payload.values():
            found = _find_token_dict(value)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_token_dict(item)
            if found:
                return found
    return None


def _extract_token_fields(token_dict: dict) -> dict[str, int]:
    """Map a raw token dict onto our column names (first alias match per column)."""
    out: dict[str, int] = {}
    for column, candidate_keys in _TOKEN_FIELD_MAP.items():
        for key in candidate_keys:
            if key in token_dict and isinstance(token_dict[key], (int, float)):
                out[column] = int(token_dict[key])
                break
    return out


def aggregate_tokens(events: Iterable) -> dict[str, int]:
    """Combine token counts across a run's events into per-column totals.

    Delta-style usage dicts (Claude per-message `usage`, codex `last_token_usage`)
    are SUMMED. Cumulative running-total snapshots (codex/Gemini `total_token_usage`,
    re-stated on every event) are MAX-combined per field so a run that emits N
    snapshots is not counted N times. See `_CUMULATIVE_TOKEN_KEYS`.
    """
    summed = {key: 0 for key in _TOKEN_FIELD_MAP}
    cumulative = {key: 0 for key in _TOKEN_FIELD_MAP}
    saw_summed = False
    saw_cumulative = False
    for event in events:
        found = _find_token_dict(event.payload) if event.payload else None
        if not found:
            continue
        token_dict, is_cumulative = found
        fields = _extract_token_fields(token_dict)
        if not fields:
            continue
        if is_cumulative:
            for column, value in fields.items():
                cumulative[column] = max(cumulative[column], value)
            saw_cumulative = True
        else:
            for column, value in fields.items():
                summed[column] += value
            saw_summed = True
    if not (saw_summed or saw_cumulative):
        return {}
    return {key: summed[key] + cumulative[key] for key in _TOKEN_FIELD_MAP}


# ---------------------------------------------------------------------------
# Payload trimming
# ---------------------------------------------------------------------------

_REDUNDANT_PAYLOAD_KEYS = frozenset({
    "text", "content",        # already in events.text
    "role",                   # already in events.role
    "tool_call_id",           # already in events.tool_call_id
    "seq",                    # already in events.seq
    "ts", "timestamp",        # already in events.ts
    "results",                # verbatim tool_result array — recoverable from source JSONL via record_refs (740MB, never read)
})

# Event kinds whose payload carries zero analytical value — drop it entirely.
# status_update = spinner text / queue-operation / remote-control banners; only ever
# written, never read by any query/view/CLI (measured 2026-06-14: 86K rows / 360MB write-only).
_PAYLOADLESS_KINDS = frozenset({"status_update"})

# Kinds whose payload is an envelope around content that already lives in events.text
# (or in the structured tool_calls table): tool_result = {stdout,stderr,flags} dup of
# text; error = call_id/passthrough metadata (text always carries the message, 0/33,717
# empty 2026-07-14); reasoning = codex encrypted_content, cryptographically unreadable;
# tool_call = args dup of tool_calls rows. Consumer audit 2026-07-14: zero readers of
# events.payload_json for any kind (only writers + compact itself). Drop ONLY when text
# is non-empty — for the rare text-empty tool_result (2,312 rows, image/structured
# results) the payload is the sole DB copy and is kept. Raw JSONL is source of truth
# either way. Shared with the `agentlogs compact` backfill — one definition.
TEXT_BACKED_PAYLOADLESS_KINDS = frozenset({"tool_result", "error", "reasoning", "tool_call"})


# Inline binary (image/PDF bytes as base64) in kept payloads: 1.6GB of a 11.9GB
# DB on 2026-12-01, mostly text-empty Claude tool_result payloads
# (toolUseResult.file.base64, toolUseResult.media[][].source.data). Not
# searchable, and the raw JSONL keeps the bytes. Any long string made only of
# base64 characters is replaced with a size marker; prose never matches
# (spaces and punctuation). Shared with the `agentlogs compact` backfill.
INLINE_BINARY_MIN_CHARS = 4096
_BASE64_CHARS = re.compile(r"[A-Za-z0-9+/=\r\n]+")


def strip_inline_binary(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {k: strip_inline_binary(v) for k, v in payload.items()}
    if isinstance(payload, list):
        return [strip_inline_binary(v) for v in payload]
    if (
        isinstance(payload, str)
        and len(payload) >= INLINE_BINARY_MIN_CHARS
        and _BASE64_CHARS.fullmatch(payload)
    ):
        return f"[{len(payload):,} base64 chars elided by agentlogs; raw JSONL keeps the bytes]"
    return payload


def trim_payload(payload: Any, kind: str | None = None, text: str | None = None) -> Any | None:
    """Drop payload that's redundant with dedicated columns or recoverable from the
    source JSONL (record_refs). Returns None when nothing of analytical value remains.

    - For payloadless kinds (status_update), drop the whole payload — pure metadata bloat.
    - For text-backed kinds, drop the whole payload when text carries the content.
    - Otherwise drop the redundant top-level keys (text/content/results/... live elsewhere).
    """
    if kind in _PAYLOADLESS_KINDS:
        return None
    if kind in TEXT_BACKED_PAYLOADLESS_KINDS and text:
        return None
    payload = strip_inline_binary(payload)
    if not isinstance(payload, dict):
        return payload
    kept = {k: v for k, v in payload.items() if k not in _REDUNDANT_PAYLOAD_KEYS}
    return kept if kept else None


# ---------------------------------------------------------------------------
# Upserts (writer functions — aligned with agentlogs schema)
# ---------------------------------------------------------------------------

def _upsert_source(db: sqlite3.Connection, source: DiscoveredSource, sha: str) -> int:
    stat = source.path.stat()
    db.execute(
        """
        INSERT INTO sources (vendor, source_kind, path, sha256, discovered_at, file_mtime, size_bytes)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            vendor = excluded.vendor,
            source_kind = excluded.source_kind,
            sha256 = excluded.sha256,
            discovered_at = excluded.discovered_at,
            file_mtime = excluded.file_mtime,
            size_bytes = excluded.size_bytes
        """,
        (
            _db_text(source.vendor),
            _db_text(source.source_kind),
            _db_text(str(source.path)),
            sha,
            _utc_now(),
            stat.st_mtime,
            stat.st_size,
        ),
    )
    row = db.execute("SELECT source_id FROM sources WHERE path = ?", (str(source.path),)).fetchone()
    return int(row[0])


def _successful_import_exists(db, *, source_id, sha, parser_name, parser_version):
    row = db.execute(
        """
        SELECT 1 FROM imports
        WHERE source_id = ? AND source_sha256 = ?
          AND parser_name = ? AND parser_version = ?
          AND schema_version = ? AND success = 1
        """,
        (source_id, sha, parser_name, parser_version, SCHEMA_VERSION),
    ).fetchone()
    return row is not None


def _write_import(db, *, source_id, sha, parser_name, parser_version, success, error) -> int:
    """Record an import attempt. UPSERT on the UNIQUE 5-tuple — re-imports
    (force=True or repeat-failure) overwrite the prior row.

    Without UPSERT, --force re-import or repeat parse-failure trips the
    UNIQUE(source_id, source_sha256, parser_name, parser_version,
    schema_version) constraint defined in 001_initial.sql.
    """
    db.execute(
        """
        INSERT INTO imports (source_id, source_sha256, parser_name, parser_version,
                             schema_version, imported_at, success, error_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id, source_sha256, parser_name, parser_version, schema_version)
        DO UPDATE SET
            imported_at = excluded.imported_at,
            success = excluded.success,
            error_json = excluded.error_json
        """,
        (source_id, sha, parser_name, parser_version, SCHEMA_VERSION,
         _utc_now(), 1 if success else 0, json_dumps(error) if error else None),
    )
    row = db.execute(
        """
        SELECT import_id FROM imports
        WHERE source_id = ? AND source_sha256 = ?
          AND parser_name = ? AND parser_version = ? AND schema_version = ?
        """,
        (source_id, sha, parser_name, parser_version, SCHEMA_VERSION),
    ).fetchone()
    return int(row[0])


def _cleanup_source_data(
    db: sqlite3.Connection,
    source_id: int,
    *,
    parser_name: str,
    parser_version: str,
    force: bool,
) -> None:
    """Delete prior-import rows that should be replaced.

    Three cases:
      - Parser version differs from prior import → wipe prior version's rows
        (schema may have changed; old rows are stale).
      - force=True → wipe ALL prior rows for this source (user-requested clean
        re-import).
      - Same parser version, no force (the WatchPaths case: source SHA changed
        because the JSONL got appended-to) → DO NOT wipe. UPSERT on
        events.event_id / tool_calls.tool_call_id / file_touches unique-index
        handles append cleanly without O(N) churn per fire.
    """
    if force:
        import_ids = [row[0] for row in db.execute(
            "SELECT import_id FROM imports WHERE source_id = ?", (source_id,)
        )]
    else:
        import_ids = [row[0] for row in db.execute(
            """
            SELECT import_id FROM imports
            WHERE source_id = ?
              AND NOT (parser_name = ? AND parser_version = ? AND schema_version = ?)
            """,
            (source_id, parser_name, parser_version, SCHEMA_VERSION),
        )]
    if not import_ids:
        return
    # Chunk DELETEs so the sqlite progress handler can fire between batches and
    # abort a pathological wipe without one multi-minute statement holding the
    # run until SIGALRM (exit 75). Whole call is still one outer transaction.
    _CHUNK = 32
    for off in range(0, len(import_ids), _CHUNK):
        chunk = import_ids[off : off + _CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        db.execute(f"DELETE FROM file_touches WHERE import_id IN ({placeholders})", chunk)
        db.execute(f"DELETE FROM tool_calls WHERE import_id IN ({placeholders})", chunk)
        db.execute(f"DELETE FROM events WHERE import_id IN ({placeholders})", chunk)
    # Source records have source-stable identity in schema v10. After wiping
    # structured rows for a force/parser-version refresh, remove only canonical
    # records no surviving consumer points to. The FK columns are indexed by
    # migration 010, so this is source-bounded rather than a full-table scan.
    db.execute(
        "DELETE FROM record_refs WHERE source_id = ? "
        "AND NOT EXISTS(SELECT 1 FROM events e "
        "               WHERE e.record_ref_id=record_refs.record_ref_id) "
        "AND NOT EXISTS(SELECT 1 FROM tool_calls t "
        "               WHERE t.start_record_ref_id=record_refs.record_ref_id) "
        "AND NOT EXISTS(SELECT 1 FROM tool_calls t "
        "               WHERE t.end_record_ref_id=record_refs.record_ref_id) "
        "AND NOT EXISTS(SELECT 1 FROM file_touches f "
        "               WHERE f.record_ref_id=record_refs.record_ref_id)",
        (source_id,),
    )


def _ensure_session_pk(db: sqlite3.Connection, sr) -> int:
    if sr.vendor_session_id:
        row = db.execute(
            "SELECT session_pk FROM sessions WHERE vendor=? AND client=? AND vendor_session_id=?",
            (sr.vendor, sr.client, sr.vendor_session_id),
        ).fetchone()
        if row:
            db.execute(
                "UPDATE sessions SET project_root=COALESCE(?, project_root), "
                "project_slug=COALESCE(?, project_slug), session_uuid=COALESCE(session_uuid, ?), "
                # a source with no origin evidence (role None) keeps the stored role
                "session_role=COALESCE(?, session_role) "
                "WHERE session_pk=?",
                (sr.project_root, sr.project_slug, sr.vendor_session_id, sr.role, row[0]),
            )
            return int(row[0])
    if sr.synthetic_session_key:
        row = db.execute(
            "SELECT session_pk FROM sessions WHERE vendor=? AND client=? AND synthetic_session_key=?",
            (sr.vendor, sr.client, sr.synthetic_session_key),
        ).fetchone()
        if row:
            return int(row[0])

    # Namespace by vendor so cross-vendor ID collisions can't trip the
    # UNIQUE(session_uuid) constraint. UUID-shaped IDs are 128-bit and
    # collisions are astronomical, but Gemini's path-derived synthetic keys
    # could theoretically collide with another vendor's vendor_session_id.
    raw_id = sr.vendor_session_id or sr.synthetic_session_key
    session_uuid = f"{sr.vendor}:{raw_id}" if raw_id else None
    cursor = db.execute(
        """
        INSERT INTO sessions (vendor, client, vendor_session_id, synthetic_session_key,
                              session_uuid, project_root, project_slug, session_role)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (sr.vendor, _db_text(sr.client), _db_text(sr.vendor_session_id),
         sr.synthetic_session_key, _db_text(session_uuid),
         _db_text(sr.project_root), _db_text(sr.project_slug), sr.role),
    )
    return int(cursor.lastrowid)  # type: ignore[arg-type]


def _upsert_run(db, run_row, session_pk: int, source_id: int, token_totals: dict) -> None:
    db.execute(
        """
        INSERT INTO runs (
            run_id, session_pk, vendor, client, transport, protocol, provider_name, base_url, cwd,
            started_at, ended_at, status, model_requested, model_resolved, approval_mode, sandbox_mode,
            instruction_hash, config_hash, mcp_set_hash, git_head, primary_source_id,
            completeness, completeness_notes,
            input_tokens, cached_tokens, cache_write_tokens, output_tokens, reasoning_tokens, total_tokens
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id) DO UPDATE SET
            session_pk = excluded.session_pk,
            transport = COALESCE(excluded.transport, runs.transport),
            protocol = COALESCE(excluded.protocol, runs.protocol),
            provider_name = COALESCE(excluded.provider_name, runs.provider_name),
            base_url = COALESCE(excluded.base_url, runs.base_url),
            cwd = COALESCE(excluded.cwd, runs.cwd),
            started_at = COALESCE(excluded.started_at, runs.started_at),
            ended_at = COALESCE(excluded.ended_at, runs.ended_at),
            status = COALESCE(excluded.status, runs.status),
            model_requested = COALESCE(excluded.model_requested, runs.model_requested),
            model_resolved = COALESCE(excluded.model_resolved, runs.model_resolved),
            approval_mode = COALESCE(excluded.approval_mode, runs.approval_mode),
            sandbox_mode = COALESCE(excluded.sandbox_mode, runs.sandbox_mode),
            instruction_hash = COALESCE(excluded.instruction_hash, runs.instruction_hash),
            config_hash = COALESCE(excluded.config_hash, runs.config_hash),
            mcp_set_hash = COALESCE(excluded.mcp_set_hash, runs.mcp_set_hash),
            git_head = COALESCE(excluded.git_head, runs.git_head),
            completeness = CASE
                WHEN runs.completeness = 'full' OR excluded.completeness = 'full' THEN 'full'
                ELSE COALESCE(excluded.completeness, runs.completeness)
            END,
            completeness_notes = CASE
                WHEN runs.completeness = 'full' OR excluded.completeness = 'full' THEN NULL
                ELSE COALESCE(excluded.completeness_notes, runs.completeness_notes)
            END,
            primary_source_id = COALESCE(runs.primary_source_id, excluded.primary_source_id),
            input_tokens     = COALESCE(excluded.input_tokens,     runs.input_tokens),
            cached_tokens    = COALESCE(excluded.cached_tokens,    runs.cached_tokens),
            cache_write_tokens = COALESCE(excluded.cache_write_tokens, runs.cache_write_tokens),
            output_tokens    = COALESCE(excluded.output_tokens,    runs.output_tokens),
            reasoning_tokens = COALESCE(excluded.reasoning_tokens, runs.reasoning_tokens),
            total_tokens     = COALESCE(excluded.total_tokens,     runs.total_tokens)
        """,
        (
            run_row.run_id, session_pk, _db_text(run_row.vendor), _db_text(run_row.client),
            _db_text(run_row.transport), _db_text(run_row.protocol), _db_text(run_row.provider_name),
            _db_text(run_row.base_url), _db_text(run_row.cwd),
            _db_text(run_row.started_at), _db_text(run_row.ended_at), _db_text(run_row.status),
            _db_text(run_row.model_requested), _db_text(run_row.model_resolved),
            _db_text(run_row.approval_mode), _db_text(run_row.sandbox_mode),
            _db_text(run_row.instruction_hash), _db_text(run_row.config_hash),
            _db_text(run_row.mcp_set_hash), _db_text(run_row.git_head),
            source_id, _db_text(run_row.completeness), _db_text(run_row.completeness_notes),
            token_totals.get("input_tokens"), token_totals.get("cached_tokens"),
            token_totals.get("cache_write_tokens"),
            token_totals.get("output_tokens"), token_totals.get("reasoning_tokens"),
            token_totals.get("total_tokens"),
        ),
    )


def _upsert_event(db, row, record_ref_id, import_id):
    # (run_id, seq) is the stable identity within a run. event_id is derived from
    # stable_id(raw_key, ...) and CAN SHIFT between re-parses (continuation append
    # reorders raw_keys, line_no drift, …). Conflict target is the composite
    # unique index, NOT the PK.
    #
    # STICKY event_id (2026-07-29): never reassign event_id on (run_id, seq)
    # conflict. Updating event_id = excluded.event_id when that id already lives
    # on another (run_id, seq) row trips events.event_id PK → IntegrityError →
    # per-row fallback thrash under the 2h launchd deadline (continuation-append
    # codex sources every run). Mutable payload fields still refresh; identity
    # stays put. New seqs INSERT cleanly for true appends.
    trimmed = trim_payload(row.payload, row.kind, row.text)
    db.execute(
        """
        INSERT INTO events (
            event_id, run_id, import_id, seq, ts, kind, vendor_kind, vendor_event_id,
            role, text, payload_json, record_ref_id, parent_event_id, correlation_id, tool_call_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id, seq) DO UPDATE SET
            import_id = excluded.import_id,
            ts = COALESCE(excluded.ts, events.ts),
            kind = excluded.kind,
            vendor_kind = COALESCE(excluded.vendor_kind, events.vendor_kind),
            vendor_event_id = COALESCE(excluded.vendor_event_id, events.vendor_event_id),
            role = COALESCE(excluded.role, events.role),
            text = COALESCE(excluded.text, events.text),
            payload_json = excluded.payload_json,
            record_ref_id = COALESCE(excluded.record_ref_id, events.record_ref_id),
            parent_event_id = COALESCE(excluded.parent_event_id, events.parent_event_id),
            correlation_id = COALESCE(excluded.correlation_id, events.correlation_id),
            tool_call_id = COALESCE(excluded.tool_call_id, events.tool_call_id)
        """,
        (
            _db_text(row.event_id), _db_text(row.run_id), import_id, row.seq,
            _db_text(row.ts), _db_text(row.kind),
            _db_text(row.vendor_kind), _db_text(row.vendor_event_id),
            _db_text(row.role), _db_text(row.text),
            _db_text(json_dumps(trimmed)) if trimmed is not None else None,
            record_ref_id,
            _db_text(row.parent_event_id), _db_text(row.correlation_id),
            _db_text(row.tool_call_id),
        ),
    )


def _upsert_tool_call(db, row, start_ref_id, end_ref_id, import_id):
    # Note: result_json intentionally not stored (column dropped — duplicated by tool_result event)
    db.execute(
        """
        INSERT INTO tool_calls (
            tool_call_id, run_id, import_id, tool_name, tool_source, mcp_server,
            ts_start, ts_end, args_json, status, exit_code, correlation_id,
            start_record_ref_id, end_record_ref_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tool_call_id) DO UPDATE SET
            run_id = excluded.run_id,
            import_id = excluded.import_id,
            tool_name = COALESCE(excluded.tool_name, tool_calls.tool_name),
            tool_source = COALESCE(excluded.tool_source, tool_calls.tool_source),
            mcp_server = COALESCE(excluded.mcp_server, tool_calls.mcp_server),
            ts_start = COALESCE(excluded.ts_start, tool_calls.ts_start),
            ts_end = COALESCE(excluded.ts_end, tool_calls.ts_end),
            args_json = COALESCE(excluded.args_json, tool_calls.args_json),
            status = COALESCE(excluded.status, tool_calls.status),
            exit_code = COALESCE(excluded.exit_code, tool_calls.exit_code),
            correlation_id = COALESCE(excluded.correlation_id, tool_calls.correlation_id),
            start_record_ref_id = COALESCE(excluded.start_record_ref_id, tool_calls.start_record_ref_id),
            end_record_ref_id = COALESCE(excluded.end_record_ref_id, tool_calls.end_record_ref_id)
        """,
        (
            _db_text(row.tool_call_id), _db_text(row.run_id), import_id,
            _db_text(row.tool_name), _db_text(row.tool_source), _db_text(row.mcp_server),
            _db_text(row.ts_start), _db_text(row.ts_end),
            _db_text(json_dumps(row.args)),
            _db_text(row.status), row.exit_code, _db_text(row.correlation_id),
            start_ref_id, end_ref_id,
        ),
    )


def _insert_file_touch(db, row, record_ref_id, import_id):
    db.execute(
        """
        INSERT OR IGNORE INTO file_touches (run_id, tool_call_id, import_id, path, op, record_ref_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (_db_text(row.run_id), _db_text(row.tool_call_id), import_id,
         _db_text(row.path), _db_text(row.op), record_ref_id),
    )


def _upsert_run_config(db, row):
    db.execute(
        """
        INSERT INTO run_configs (run_id, instruction_ref, tools_json, mcp_servers_json, metadata_json)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(run_id) DO UPDATE SET
            instruction_ref = COALESCE(excluded.instruction_ref, run_configs.instruction_ref),
            tools_json = COALESCE(excluded.tools_json, run_configs.tools_json),
            mcp_servers_json = COALESCE(excluded.mcp_servers_json, run_configs.mcp_servers_json),
            metadata_json = COALESCE(excluded.metadata_json, run_configs.metadata_json)
        """,
        (_db_text(row.run_id), _db_text(row.instruction_ref),
         _db_text(json_dumps(row.tools)), _db_text(json_dumps(row.mcp_servers)),
         _db_text(json_dumps(row.metadata))),
    )


def _upsert_run_edge(db, row):
    a = db.execute("SELECT 1 FROM runs WHERE run_id=?", (row.src_run_id,)).fetchone()
    b = db.execute("SELECT 1 FROM runs WHERE run_id=?", (row.dst_run_id,)).fetchone()
    if a is None or b is None:
        return
    db.execute(
        """
        INSERT INTO run_edges (src_run_id, dst_run_id, edge_type, inference_method, confidence)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(src_run_id, dst_run_id, edge_type) DO UPDATE SET
            inference_method = excluded.inference_method,
            confidence = excluded.confidence
        """,
        (_db_text(row.src_run_id), _db_text(row.dst_run_id), _db_text(row.edge_type),
         _db_text(row.inference_method), row.confidence),
    )


# ---------------------------------------------------------------------------
# indexer_runs lifecycle
# ---------------------------------------------------------------------------

@dataclass
class IndexerStats:
    sources_discovered: int = 0
    sources_imported: int = 0
    sources_skipped: int = 0
    sources_failed: int = 0
    events_written: int = 0


def _start_indexer_run(db: sqlite3.Connection, vendor: str) -> int:
    cursor = db.execute(
        "INSERT INTO indexer_runs (started_at, vendor, status) VALUES (?, ?, 'running')",
        (_utc_now(), vendor),
    )
    return int(cursor.lastrowid)  # type: ignore[arg-type]


def _finish_indexer_run(db, run_id: int, stats: IndexerStats, error: Exception | None) -> None:
    db.execute(
        """
        UPDATE indexer_runs SET
            ended_at = ?,
            sources_discovered = ?,
            sources_imported = ?,
            sources_skipped = ?,
            sources_failed = ?,
            events_written = ?,
            status = ?,
            error_class = ?,
            error_message = ?
        WHERE run_id = ?
        """,
        (_utc_now(), stats.sources_discovered, stats.sources_imported,
         stats.sources_skipped, stats.sources_failed, stats.events_written,
         "error" if error else "success",
         type(error).__name__ if error else None,
         str(error)[:2000] if error else None,
         run_id),
    )


def reap_orphaned_runs(db: sqlite3.Connection) -> int:
    """Finalize stale 'running' indexer_runs rows as orphaned errors. Returns count.

    Safe ONLY under the exclusive indexer lock: holding the lock means no other
    indexer is alive, so every 'running' row is a dead holder from a prior crash
    or the SIGALRM hard-deadline _os._exit(75) — which releases the flock but
    cannot finalize its row. Left unreaped they sit 'running' forever and trip
    doctor's stuck-holder warning, training everyone to ignore the one time it
    is a live hang. (Witnessed: the Codex-went-dark 06-08→06-12 window left 65.)
    """
    cur = db.execute(
        "UPDATE indexer_runs SET status='error', ended_at=?, "
        "error_class='OrphanedRun', "
        "error_message='reaped: running row with no live lock holder "
        "(prior crash or hard-deadline exit)' "
        "WHERE status='running'",
        (_utc_now(),),
    )
    return cur.rowcount


# ---------------------------------------------------------------------------
# Top-level ingest
# ---------------------------------------------------------------------------

def index_vendor(
    db: sqlite3.Connection,
    vendor: str,
    *,
    limit_sources: int | None = None,
    source_paths: list[Path] | None = None,
    force: bool = False,
    source_timeout_s: float = DEFAULT_SOURCE_TIMEOUT_S,
    since_ts: float | None = None,
    deadline: float | None = None,
) -> IndexerStats:
    """Ingest one vendor's sources into the given DB connection.

    Returns stats including sources_imported / sources_skipped / events_written.
    Writes an indexer_runs row (success or error).

    Two layered time bounds keep one run from pinning the lock + RAM for hours
    (witnessed: an 80-min run on a 14 GB DB blocking everything, 2026-06-10):
      - `source_timeout_s` bounds each source's DB work via a sqlite progress
        handler (_SourceWatchdog) — one pathological source aborts, not the run.
      - `deadline` (absolute time.monotonic() value, shared across vendors by the
        caller) caps TOTAL wall-clock: checked between sources, the loop stops
        cleanly and defers the rest to the next run. The per-source watchdog
        alone left a 40-source × 180s = 2 h worst case; this closes it. A hard
        SIGALRM backstop in cmd_index covers a hang INSIDE a single source
        (pure-Python parse, which the sqlite progress handler can't interrupt).
    """
    adapter = ADAPTERS[vendor]
    parser_name, parser_version = adapter.parser_identity()
    stats = IndexerStats()
    watchdog = _SourceWatchdog(source_timeout_s)
    # Fire roughly every 50k VM ops — frequent enough to honor a seconds-scale
    # budget, coarse enough to add no measurable overhead to normal writes.
    db.set_progress_handler(watchdog, 50_000)
    run_row_id = _start_indexer_run(db, vendor)
    error: Exception | None = None
    try:
        if source_paths is not None:
            sources = [
                DiscoveredSource(
                    vendor=vendor,
                    source_kind="transcript_jsonl",
                    path=Path(p).expanduser(),
                )
                for p in source_paths
            ]
        else:
            sources = adapter.discover_sources()
        if since_ts is not None:
            # Recency bound: a forward-looking RSI loop only needs a rolling recent
            # window. Skipping older files keeps runs cheap on the 11GB DB and avoids
            # re-touching never-indexed legacy sources whose re-import/continuation
            # collides on the events.event_id PK. Older already-indexed data stays put.
            sources = [s for s in sources if s.path.stat().st_mtime >= since_ts]
        # Order newest-first so a backlog drains from the most-recent end and the
        # current session is always reachable. discover_sources() returns sources
        # sorted BY PATH, and the OLD code did `sources[:limit]` BEFORE the per-source
        # skip-check — so a vendor with >limit in-window files only ever examined the
        # first `limit` paths. Once those imported, every run skipped all of them and
        # NEVER reached the rest. Witnessed 2026-06-16: cursor had 711 in-window
        # transcripts on disk but only 347 registered (364 later-sorted paths
        # permanently starved). Fix = (1) order by mtime desc; (2) apply the limit to
        # ACTUAL IMPORTS, not to the iteration window, so each run advances `limit` new
        # sources through the backlog instead of re-skipping the same head every cycle.
        sources.sort(key=lambda s: s.path.stat().st_mtime, reverse=True)
        stats.sources_discovered = len(sources)

        # Cheap pre-skip: a file already imported under THIS parser+schema whose on-disk
        # mtime is unchanged cannot have new content, so skip it WITHOUT reading+sha-ing
        # the file. Without this, applying the limit to actual-imports (below) would sha
        # every backlog file each run to discover it's unchanged — O(all sources) I/O on
        # claude's 11k-source set. One indexed query builds the map per pass.
        imported_mtime: dict[str, float] = {}
        imported_size: dict[str, int] = {}
        if not force:
            for r in db.execute(
                """
                SELECT s.path AS path, s.file_mtime AS file_mtime, s.size_bytes AS size_bytes
                FROM sources s JOIN imports i ON i.source_id = s.source_id
                WHERE s.vendor = ? AND i.parser_name = ? AND i.parser_version = ?
                  AND i.schema_version = ? AND i.success = 1 AND s.file_mtime IS NOT NULL
                """,
                (vendor, parser_name, parser_version, SCHEMA_VERSION),
            ):
                imported_mtime[r["path"]] = r["file_mtime"]
                if r["size_bytes"] is not None:
                    imported_size[r["path"]] = r["size_bytes"]

        imported_this_run = 0
        for idx, source in enumerate(sources):
            if limit_sources and imported_this_run >= limit_sources:
                # Did `limit` real imports this run; the rest (older backlog or churn)
                # waits for the next cycle. Bounds work WITHOUT starving by position.
                break
            if deadline is not None and time.monotonic() > deadline:
                print(
                    f"[agentlogs] run deadline reached during {vendor}: "
                    f"{len(sources) - idx} source(s) deferred to next run (lock released)",
                    file=sys.stderr,
                )
                break
            # Disarm first: the skip-check / sha / _upsert_source below run their
            # own sqlite statements and must NOT inherit a stale (past) deadline
            # from the previous source — that would abort them and bubble to the
            # outer except, killing the whole vendor pass.
            watchdog.disarm()
            if not source.path.exists():
                continue
            prev_mtime = imported_mtime.get(str(source.path))
            st = source.path.stat()
            if prev_mtime is not None and st.st_mtime <= prev_mtime:
                stats.sources_skipped += 1
                continue
            # mtime advanced — but session transcripts are APPEND-ONLY, so unchanged
            # SIZE means unchanged content. codex/cursor re-touch session-file mtimes
            # without appending (measured 2026-06-24: ~2105 codex files churned mtimes
            # with identical size every 2d), which defeated the mtime-only skip and
            # forced a full read+sha of each one every run — the deadline (exit 75).
            # Size is the correct content-change signal for append-only logs; skip the
            # expensive read+sha when it matches the last successful import.
            prev_size = imported_size.get(str(source.path))
            if prev_size is not None and st.st_size == prev_size:
                stats.sources_skipped += 1
                continue
            sha = _sha256_file(source.path)
            source_id = _upsert_source(db, source, sha)

            if not force and _successful_import_exists(
                db, source_id=source_id, sha=sha,
                parser_name=parser_name, parser_version=parser_version,
            ):
                stats.sources_skipped += 1
                continue

            watchdog.disarm()
            # Cap per-source DB budget by *remaining run deadline* so a long
            # cleanup/write aborts via the sqlite progress handler (caught below)
            # instead of the SIGALRM hard-exit 75 that kills the whole process mid
            # DELETE (launchd residual 2026-08-01: index.err thrash on tool_calls
            # cleanup). Leave a margin so the between-sources soft break can fire.
            _RUN_MARGIN_S = 20.0
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= _RUN_MARGIN_S:
                    print(
                        f"[agentlogs] run deadline near during {vendor}: "
                        f"{len(sources) - idx} source(s) deferred "
                        f"(remaining={remaining:.1f}s ≤ margin {_RUN_MARGIN_S}s)",
                        file=sys.stderr,
                    )
                    break
            try:
                parsed = adapter.parse_source(source)
            except Exception as exc:
                _write_import(
                    db, source_id=source_id, sha=sha,
                    parser_name=parser_name, parser_version=parser_version,
                    success=False,
                    error={"error": type(exc).__name__, "message": str(exc), "path": str(source.path)},
                )
                stats.sources_failed += 1
                continue

            source_budget = _scaled_source_timeout_s(source.path, source_timeout_s)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                source_budget = min(source_budget, max(5.0, remaining - _RUN_MARGIN_S))
            watchdog.arm(source_budget)
            try:
                db.execute("BEGIN IMMEDIATE")
                _cleanup_source_data(
                    db, source_id,
                    parser_name=parser_name, parser_version=parser_version,
                    force=force,
                )
                import_id = _write_import(
                    db, source_id=source_id, sha=sha,
                    parser_name=parser_name, parser_version=parser_version,
                    success=True, error=None,
                )
                _write_parsed(db, parsed, source_id, import_id, stats)
                db.execute("COMMIT")
                stats.sources_imported += 1
                imported_this_run += 1
            except Exception as src_exc:
                # Per-source failure: roll back this source's transaction, record
                # it as failed, and continue with the next source. Previously this
                # re-raised, which killed the entire vendor's pass on any single
                # bad source — turned one corrupt jsonl into a multi-day cascade
                # (see 2026-04-24 cleanup session, agentlogs.db.indexlock orphan).
                # Guard the ROLLBACK: a progress-handler abort (watchdog) already
                # rolls the txn back, so a blind ROLLBACK raises "no transaction
                # is active" and masks the real error.
                if db.in_transaction:
                    db.execute("ROLLBACK")
                _write_import(
                    db, source_id=source_id, sha=sha,
                    parser_name=parser_name, parser_version=parser_version,
                    success=False,
                    error={"error": type(src_exc).__name__, "message": str(src_exc),
                           "path": str(source.path)},
                )
                stats.sources_failed += 1
                traceback.print_exc()
    except Exception as exc:
        # Outer try catches errors from discovery / SHA / per-source setup —
        # i.e., things that happen BEFORE we entered the inner try. These still
        # fully abort the vendor since they're not source-local.
        error = exc
        traceback.print_exc()
    finally:
        watchdog.disarm()
        db.set_progress_handler(None, 0)  # uninstall — leave the connection clean
        _finish_indexer_run(db, run_row_id, stats, error)
    return stats


def _write_parsed(db, parsed, source_id: int, import_id: int, stats: IndexerStats) -> None:
    """Write a ParsedSource bundle under a single import_id."""
    # Record refs first — events reference them. A raw record is identified by
    # (source_id, raw_record_key), NOT by the import pass that happened to see
    # it. Only materialize records consumed by a structured row; session_meta /
    # turn_context lines without a consumer remain recoverable from raw JSONL.
    ref_map: dict[str, int] = {}
    if parsed.records:
        needed_record_keys = {
            key
            for key in (
                [ev.record_key for ev in parsed.events]
                + [tc.start_record_key for tc in parsed.tool_calls]
                + [tc.end_record_key for tc in parsed.tool_calls]
                + [ft.record_key for ft in parsed.file_touches]
            )
            if key
        }
        record_rows = [
            (source_id, r.raw_record_hash, r.raw_record_key,
             r.line_no, r.byte_start, r.byte_end, _db_text(r.ts_raw))
            for r in parsed.records
            if r.raw_record_key in needed_record_keys
        ]
        db.executemany(
            """
            INSERT INTO record_refs (source_id, raw_record_hash, raw_record_key,
                                     line_no, byte_start, byte_end, ts_raw)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, raw_record_key) DO UPDATE SET
                raw_record_hash=excluded.raw_record_hash,
                line_no=excluded.line_no,
                byte_start=excluded.byte_start,
                byte_end=excluded.byte_end,
                ts_raw=excluded.ts_raw
            WHERE record_refs.raw_record_hash IS NOT excluded.raw_record_hash
               OR record_refs.line_no IS NOT excluded.line_no
               OR record_refs.byte_start IS NOT excluded.byte_start
               OR record_refs.byte_end IS NOT excluded.byte_end
               OR record_refs.ts_raw IS NOT excluded.ts_raw
            """,
            record_rows,
        )
        # Fetch the source-stable ids needed by this parsed bundle.
        ref_map = dict(
            db.execute(
                "SELECT raw_record_key, record_ref_id FROM record_refs "
                "WHERE source_id = ?",
                (source_id,),
            )
        )

    # Sessions
    session_pks: dict[tuple[str, str, str], int] = {}
    for sr in parsed.sessions:
        session_pks[sr.lookup_key] = _ensure_session_pk(db, sr)

    # Group events by run for token aggregation
    events_by_run: dict[str, list] = {}
    for ev in parsed.events:
        events_by_run.setdefault(ev.run_id, []).append(ev)

    # Runs (with token aggregation)
    for run in parsed.runs:
        session_pk = session_pks.get(run.session_lookup_key)
        if session_pk is None:
            continue
        tokens = aggregate_tokens(events_by_run.get(run.run_id, []))
        _upsert_run(db, run, session_pk, source_id, tokens)

    # Run configs
    for rc in parsed.run_configs:
        _upsert_run_config(db, rc)

    # Events — batched executemany. Same SQL as _upsert_event but applied to N
    # rows in one round-trip. Saves the per-event Python↔SQLite overhead, which
    # dominates write time on sources with thousands of events.
    if parsed.events:
        # High-water seq (2026-07-29): append-only transcripts re-import the FULL
        # parse after a size bump. Replaying already-ingested seqs is pure cost and
        # is where residual event_id collisions still forced per-row thrash (sticky
        # event_id fixes remaps on the same seq; high-water skips old seqs entirely).
        # force=True callers that wiped prior rows via _cleanup_source_data start
        # from empty, so max_seq is null and everything writes.
        max_seq_by_run: dict[str, int] = {}
        for (rid,) in {(ev.run_id,) for ev in parsed.events}:
            row = db.execute(
                "SELECT MAX(seq) AS m FROM events WHERE run_id = ?",
                (_db_text(rid),),
            ).fetchone()
            if row is not None and row["m"] is not None:
                max_seq_by_run[rid] = int(row["m"])

        event_rows = []
        for ev in parsed.events:
            hi = max_seq_by_run.get(ev.run_id)
            if hi is not None and ev.seq <= hi:
                continue  # already ingested for this run
            record_ref_id = ref_map.get(ev.record_key) if ev.record_key else None
            trimmed = trim_payload(ev.payload, ev.kind, ev.text)
            event_rows.append((
                _db_text(ev.event_id), _db_text(ev.run_id), import_id, ev.seq,
                _db_text(ev.ts), _db_text(ev.kind),
                _db_text(ev.vendor_kind), _db_text(ev.vendor_event_id),
                _db_text(ev.role), _db_text(ev.text),
                _db_text(json_dumps(trimmed)) if trimmed is not None else None,
                record_ref_id,
                _db_text(ev.parent_event_id), _db_text(ev.correlation_id),
                _db_text(ev.tool_call_id),
            ))
        # Dedupe the batch by event_id (PK, element 0). A single source can emit
        # two events that derive the same stable_id; one collision fails the whole
        # executemany. Last-wins; dict preserves insertion order.
        event_rows = list({row[0]: row for row in event_rows}.values())
        # Drop rows whose event_id already exists (different seq / prior import).
        # Prevents bulk executemany abort → 30k-row per-row fallback on one recycled id.
        if event_rows:
            ids = [r[0] for r in event_rows]
            existing: set[str] = set()
            _ID_BATCH = 500
            for off in range(0, len(ids), _ID_BATCH):
                chunk = ids[off : off + _ID_BATCH]
                placeholders = ",".join("?" * len(chunk))
                for (eid,) in db.execute(
                    f"SELECT event_id FROM events WHERE event_id IN ({placeholders})",
                    chunk,
                ):
                    existing.add(eid)
            if existing:
                before = len(event_rows)
                event_rows = [r for r in event_rows if r[0] not in existing]
                skipped_exist = before - len(event_rows)
                if skipped_exist:
                    print(
                        f"[events] skipped {skipped_exist} new-seq row(s) whose event_id "
                        f"already exists (recycled stable_id)"
                    )
        # Sticky event_id: never reassign on (run_id, seq) conflict — see _upsert_event.
        events_sql = """
            INSERT INTO events (
                event_id, run_id, import_id, seq, ts, kind, vendor_kind, vendor_event_id,
                role, text, payload_json, record_ref_id, parent_event_id, correlation_id, tool_call_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, seq) DO UPDATE SET
                import_id = excluded.import_id,
                ts = COALESCE(excluded.ts, events.ts),
                kind = excluded.kind,
                vendor_kind = COALESCE(excluded.vendor_kind, events.vendor_kind),
                vendor_event_id = COALESCE(excluded.vendor_event_id, events.vendor_event_id),
                role = COALESCE(excluded.role, events.role),
                text = COALESCE(excluded.text, events.text),
                payload_json = excluded.payload_json,
                record_ref_id = COALESCE(excluded.record_ref_id, events.record_ref_id),
                parent_event_id = COALESCE(excluded.parent_event_id, events.parent_event_id),
                correlation_id = COALESCE(excluded.correlation_id, events.correlation_id),
                tool_call_id = COALESCE(excluded.tool_call_id, events.tool_call_id)
            """
        if not event_rows:
            pass  # pure re-touch of already-ingested content — nothing to write
        else:
            try:
                _EVENT_WRITE_BATCH = 2000
                for off in range(0, len(event_rows), _EVENT_WRITE_BATCH):
                    db.executemany(events_sql, event_rows[off : off + _EVENT_WRITE_BATCH])
                stats.events_written += len(event_rows)
            except sqlite3.IntegrityError:
                # Residual path: still keep per-row skip so one bad event can't fail
                # the source. A failed-constraint statement does not abort the txn.
                written = skipped = 0
                for r in event_rows:
                    try:
                        db.execute(events_sql, r)
                        written += 1
                    except sqlite3.IntegrityError:
                        skipped += 1
                        if skipped == 1:
                            loc = db.execute(
                                "SELECT run_id, seq FROM events WHERE event_id = ?", (r[0],)
                            ).fetchone()
                            print(f"[events] event_id collision: new (run={r[1]} seq={r[3]}) "
                                  f"id={r[0]} already at {tuple(loc) if loc else '?'} — skipping event")
                stats.events_written += written
                if skipped:
                    print(f"[events] per-row fallback: {written} written, {skipped} skipped (event_id collisions)")

    # Tool calls
    for tc in parsed.tool_calls:
        start_ref = ref_map.get(tc.start_record_key) if tc.start_record_key else None
        end_ref = ref_map.get(tc.end_record_key) if tc.end_record_key else None
        _upsert_tool_call(db, tc, start_ref, end_ref, import_id)

    # File touches
    for ft in parsed.file_touches:
        record_ref_id = ref_map.get(ft.record_key) if ft.record_key else None
        _insert_file_touch(db, ft, record_ref_id, import_id)

    # Run edges
    for re in parsed.run_edges:
        _upsert_run_edge(db, re)

    # Session denorm refresh — populate list-view / filter fields
    _refresh_session_denorm(db, [pk for pk in session_pks.values()])


def _refresh_session_denorm(db: sqlite3.Connection, session_pks: list[int]) -> None:
    """Recompute sessions.start_ts / end_ts / duration / model / first_message
    etc. from the runs/events we just wrote. Idempotent per-session."""
    if not session_pks:
        return
    placeholders = ", ".join("?" for _ in session_pks)
    db.execute(
        f"""
        UPDATE sessions AS s SET
            start_ts = (
                SELECT MIN(r.started_at) FROM runs r WHERE r.session_pk = s.session_pk
            ),
            end_ts = (
                SELECT MAX(r.ended_at) FROM runs r WHERE r.session_pk = s.session_pk
            ),
            duration_min = (
                SELECT ROUND(
                    (julianday(MAX(r.ended_at)) - julianday(MIN(r.started_at))) * 24 * 60, 1
                ) FROM runs r WHERE r.session_pk = s.session_pk
            ),
            model = (
                SELECT r.model_resolved FROM runs r
                WHERE r.session_pk = s.session_pk AND r.model_resolved IS NOT NULL
                ORDER BY r.started_at LIMIT 1
            ),
            first_message = (
                SELECT substr(e.text, 1, 200) FROM events e
                JOIN runs r ON r.run_id = e.run_id
                WHERE r.session_pk = s.session_pk AND e.kind = 'user_message'
                  -- skip harness-injected lines: a resumed session's first
                  -- user_message is otherwise the compaction preamble
                  AND (e.vendor_kind IS NULL
                       OR e.vendor_kind NOT IN ('compact_summary', 'meta_injected', 'queued_echo'))
                ORDER BY r.started_at, e.seq LIMIT 1
            ),
            transcript_lines = (
                SELECT COUNT(*) FROM events e
                JOIN runs r ON r.run_id = e.run_id
                WHERE r.session_pk = s.session_pk
            ),
            -- subagent_count: events emitted by a subagent are marked with
            -- kind 'subagent_*' or role 'subagent' by the adapters (Claude's
            -- Agent tool produces these). Cheap to derive here.
            subagent_count = (
                SELECT COUNT(DISTINCT tc.tool_call_id) FROM tool_calls tc
                JOIN runs r ON r.run_id = tc.run_id
                WHERE r.session_pk = s.session_pk
                  AND tc.tool_name IN ('Agent', 'Task', 'spawn_agent')
            ),
            indexed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        WHERE s.session_pk IN ({placeholders})
        """,
        session_pks,
    )
