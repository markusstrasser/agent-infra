#!/usr/bin/env python3
"""Export answer-bearing agentlogs turns for prior-context retrieval.

Each real user/assistant turn is an independently retrievable record. Session-level
retrieval is recovered by ``metadata.parent_id`` deduplication in emb. This preserves
late decisions and avoids embedding system/tool noise or truncating a whole session.

Reads the live store and, when 2TBPNY is mounted, the history store (sessions past
the 14-day live window; agentlogs.history). A session in both is exported once, from
the live store.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Iterator

from agentlogs.authorship import is_injected_user_text
from agentlogs.history import DEFAULT_HISTORY_DB as HISTORY_DB


DEFAULT_DB = Path.home() / ".claude" / "agentlogs.db"
MESSAGE_VENDOR_KINDS = {None, "message", "user", "assistant"}
def normalize(text: str) -> str:
    return " ".join(text.split())


def is_retrievable_turn(role: str | None, vendor_kind: str | None, text: str | None) -> bool:
    if role not in {"user", "assistant"} or vendor_kind not in MESSAGE_VENDOR_KINDS:
        return False
    stripped = (text or "").strip()
    return bool(stripped) and not is_injected_user_text(stripped)


def iter_turn_records(
    con: sqlite3.Connection,
    *,
    operator_only: bool = True,
    vendor: str | None = None,
    project: str | None = None,
    min_lines: int = 40,
    limit: int = 0,
    skip_sessions: set[str] | None = None,
) -> Iterator[dict]:
    where = ["s.session_uuid IS NOT NULL", "s.transcript_lines >= ?"]
    params: list[object] = [min_lines]
    if operator_only:
        where.append("s.session_role = 'operator'")
    if vendor:
        where.append("s.vendor = ?")
        params.append(vendor)
    if project:
        where.append("s.project_slug = ?")
        params.append(project)
    sql = f"""
        SELECT s.session_pk, s.session_uuid, s.vendor_session_id, s.vendor,
               s.project_slug, s.start_ts, s.transcript_lines
        FROM sessions s
        WHERE {' AND '.join(where)}
        ORDER BY s.start_ts DESC, s.session_pk DESC
    """
    if limit:
        sql += " LIMIT ?"
        params.append(limit)

    # A Claude subagent transcript shares its parent's session row; its run (the dst of
    # a spawned_by edge) is an agent's work, not an operator turn.
    main_runs = (
        " AND NOT EXISTS (SELECT 1 FROM run_edges re"
        " WHERE re.dst_run_id = r.run_id AND re.edge_type = 'spawned_by')"
        if operator_only else ""
    )
    for session in con.execute(sql, params):
        if skip_sessions is not None:
            if session["session_uuid"] in skip_sessions:
                continue
            skip_sessions.add(session["session_uuid"])
        events = con.execute(
            f"""
            SELECT e.event_id, e.seq, e.role, e.vendor_kind, e.text
            FROM events e
            JOIN runs r ON r.run_id = e.run_id
            WHERE r.session_pk = ? AND e.text IS NOT NULL AND e.text != ''{main_runs}
            ORDER BY r.run_id, e.seq
            """,
            (session["session_pk"],),
        )
        for event in events:
            if not is_retrievable_turn(event["role"], event["vendor_kind"], event["text"]):
                continue
            text = normalize(event["text"])
            role = event["role"]
            session_uuid = session["session_uuid"]
            yield {
                "id": f"{session_uuid}:{event['event_id']}",
                "text": text,
                "source": "agentlogs",
                "title": f"{session['project_slug'] or 'unknown'} · {session['vendor']} · {role}",
                "date": (session["start_ts"] or "")[:10],
                "metadata": {
                    "parent_id": session_uuid,
                    "session_uuid": session_uuid,
                    "vendor_session_id": session["vendor_session_id"],
                    "session_pk": session["session_pk"],
                    "project": session["project_slug"],
                    "vendor": session["vendor"],
                    "role": role,
                    "event_id": event["event_id"],
                    "event_seq": event["seq"],
                    "transcript_lines": session["transcript_lines"],
                },
            }


def write_jsonl_atomic(path: Path, records: Iterator[dict]) -> tuple[int, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    count = 0
    sessions: set[str] = set()
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                count += 1
                sessions.add(record["metadata"]["session_uuid"])
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return count, len(sessions)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--db", type=Path, action="append", default=None,
                        help="store to read (repeatable; default: live, plus history when present)")
    parser.add_argument("--limit", type=int, default=0, help="0 = all matching sessions")
    parser.add_argument("--min-lines", type=int, default=40)
    parser.add_argument("--vendor")
    parser.add_argument("--project")
    parser.add_argument("--include-subagents", action="store_true",
                        help="every session role and run (default: operator sessions, main runs)")
    args = parser.parse_args()

    dbs = args.db or [DEFAULT_DB] + ([HISTORY_DB] if HISTORY_DB.exists() else [])
    if not args.db and not HISTORY_DB.exists():
        print(f"[DEGRADED] history store absent ({HISTORY_DB}); exporting the live window only",
              file=sys.stderr)
    cons = []
    for db in dbs:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        cons.append(con)
    seen: set[str] = set()

    def records() -> Iterator[dict]:
        for con in cons:  # live first, so its copy of a session wins
            yield from iter_turn_records(
                con,
                operator_only=not args.include_subagents,
                vendor=args.vendor,
                project=args.project,
                min_lines=args.min_lines,
                limit=args.limit,
                skip_sessions=seen,
            )

    try:
        count, sessions = write_jsonl_atomic(args.out, records())
    finally:
        for con in cons:
            con.close()
    print(json.dumps({"records": count, "sessions": sessions, "dbs": [str(d) for d in dbs],
                      "out": str(args.out)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
