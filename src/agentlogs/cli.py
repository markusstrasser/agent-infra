"""`agentlogs` CLI — single entry point for the unified agent log store.

Subcommands:
  index     Discover + ingest new sources (respects single-writer lock)
  search    FTS over events, grouped by session or flat
  show      Pretty-print a session transcript
  recent    List recent sessions
  query     Run a named analytical SQL query
  sql       Run your own read-only SQL (live store, or --history)
  describe  Schema, samples and search syntax, generated from the store
  history   Merge snapshots / pre-prune sessions into the history store
  stats     DB size, per-vendor counts, indexer health
  who       Code line/range → the session/model that authored it (blame + agentlogs)
  whence    A session → the code it produced (v_session_commits)
  dispatch  Run a session through an analysis prompt via llmx
  lifecycle-reindex  Rebuild the RSI-lifecycle edge table from decisions/research
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .adapters import ADAPTERS
from .db import DEFAULT_DB_PATH, connect
from .sqlro import connect_ro

# Live-window retention: sessions older than this leave agentlogs.db for the
# history store, which keeps only the head and tail of each tool output.
LIVE_WINDOW_DAYS = 14

ALL_VENDORS = tuple(ADAPTERS)


def _make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agentlogs",
        description=__doc__.splitlines()[0] if __doc__ else "",
    )
    p.add_argument("--db", default=None,
                   help=f"Path to agentlogs.db (default: {DEFAULT_DB_PATH})")
    p.add_argument("--version", action="version", version=f"agentlogs {__version__}")

    sub = p.add_subparsers(dest="cmd", required=True)

    # index
    s_index = sub.add_parser("index", help="Ingest new sessions from all vendors")
    s_index.add_argument("--vendor", action="append", choices=list(ALL_VENDORS),
                         help="Limit to one or more vendors (default: all)")
    s_index.add_argument("--limit-sources", type=int, default=None,
                         help="Cap sources per vendor (useful for smoke tests)")
    s_index.add_argument("--force", action="store_true",
                         help="Re-import even if source sha+parser_version already succeeded")
    s_index.add_argument("--no-lock", action="store_true",
                         help="Skip single-writer lock (debug only)")
    s_index.add_argument("--max-run-seconds", type=float, default=600.0,
                         help="Total wall-clock budget for the whole run. Checked "
                              "between sources (defers the rest to the next run); a "
                              "hard SIGALRM backstop at +60s covers an in-source hang. "
                              "0 disables. Default 600 (10 min).")
    s_index.add_argument("--source-timeout", type=float, default=180.0,
                         help="Per-source DB-work budget in seconds (sqlite progress-handler "
                              "watchdog). A source exceeding it is aborted + marked failed rather "
                              "than hanging the indexer (and its lock) indefinitely. Default 180.")
    s_index.add_argument("--since-days", type=float, default=None,
                         help="Only index sources modified within the last N days (rolling recency "
                              "window). Keeps runs cheap and avoids re-touching legacy sources. "
                              "Default: all history.")
    s_index.add_argument("--bulk", action="store_true",
                         help="Drop FTS triggers during indexing and rebuild the FTS index at the "
                              "end. Major speedup for large first-pass / catch-up runs (FTS triggers "
                              "fire per-event-row and dominate write time on big batches). Safe: "
                              "FTS5 'rebuild' regenerates from the events table content.")

    # search
    s_search = sub.add_parser("search", help="FTS search across events/sessions")
    s_search.add_argument(
        "query",
        help="literal search text; punctuation and paths are treated as terms, not FTS syntax "
             "(pass --fts for FTS5 syntax)",
    )
    s_search.add_argument("--fts", action="store_true",
                          help='pass the query to FTS5 as written: "phrase", a OR b, NOT, '
                               "prefix*, NEAR(a b, 5)")
    s_search.add_argument("--all", action="store_true",
                          help="also search the history store (sessions past the "
                               f"{LIVE_WINDOW_DAYS}-day live window; on 2TBPNY)")
    s_search.add_argument("--mode", choices=["session", "event"], default="session")
    s_search.add_argument("--vendor")
    s_search.add_argument("--project")
    s_search.add_argument("--since")
    s_search.add_argument("--until")
    s_search.add_argument("--kind")
    s_search.add_argument("--limit", type=int, default=50)
    s_search.add_argument("--format", choices=["table", "json"], default="table")

    # show
    s_show = sub.add_parser("show", help="Render a session transcript")
    s_show.add_argument("session", help="session_uuid or session_pk")
    s_show.add_argument("--format", choices=["text", "json"], default="text")

    # recent
    s_recent = sub.add_parser("recent", help="List recent sessions")
    s_recent.add_argument("--vendor")
    s_recent.add_argument("--project")
    s_recent.add_argument("--role", choices=["operator", "dispatch", "subagent", "undetermined"],
                          help="filter by who started the session (operator = a person; "
                               "dispatch = a program: claude -p, codex exec, cursor-agent -p; "
                               "subagent = an agent's spawn; undetermined = no origin evidence)")
    s_recent.add_argument("-n", "--limit", type=int, default=20)
    s_recent.add_argument("--format", choices=["table", "json"], default="table")

    # query
    s_query = sub.add_parser("query", help="Run a named analytical query")
    s_query.add_argument("name", nargs="?", help="Query name (omit to list)")
    s_query.add_argument("--param", action="append", default=[],
                         help="Parameter in key=value form (repeatable)")
    s_query.add_argument("--format", choices=["table", "json"], default="table")

    # sql / describe
    s_sql = sub.add_parser("sql", help="Run read-only SQL against the store (see `describe`)")
    s_sql.add_argument("statement", help="one SQL statement; the connection is read-only")
    s_sql.add_argument("--history", action="store_true", help="run against the history store")
    s_sql.add_argument("--limit", type=int, default=200, help="max rows printed (0 = all)")
    s_sql.add_argument("--format", choices=["table", "json"], default="table")
    s_desc = sub.add_parser("describe", help="Schema, sample rows and search syntax for agents")
    s_desc.add_argument("--history", action="store_true", help="describe the history store")

    # history
    s_hist = sub.add_parser("history", help="Maintain the history store (sessions past the live window)")
    hsub = s_hist.add_subparsers(dest="history_cmd", required=True)
    h_merge = hsub.add_parser("merge", help="Merge decompressed snapshots, newest first")
    h_merge.add_argument("sources", nargs="+", help="agentlogs .db files (not .zst)")
    h_merge.add_argument("--bulk", action="store_true",
                         help="drop FTS triggers and rebuild the index once at the end")
    h_append = hsub.add_parser("append", help="Merge live sessions about to be pruned; "
                                              "fails unless all landed")
    h_append.add_argument("--keep-days", type=int, default=LIVE_WINDOW_DAYS)
    hsub.add_parser("stats", help="History store size and session range")
    for h in (h_merge, h_append):
        h.add_argument("--history-db", default=None,
                       help="history store path (default: $AGENTLOGS_HISTORY_DB or 2TBPNY)")

    # stats
    sub.add_parser("stats", help="Per-vendor counts + indexer health + DB size")

    # explicit v9 -> v10 provenance repair (never runs during ordinary connect)
    s_repair = sub.add_parser(
        "repair-provenance",
        help="Canonicalize legacy per-import record refs (dry-run by default)",
    )
    s_repair.add_argument("--yes", dest="apply", action="store_true")
    s_repair.add_argument("--wait-seconds", type=float, default=1800.0)

    s_authorship = sub.add_parser(
        "authorship-reindex",
        help="Label harness-injected user-role envelopes (dry-run by default)",
    )
    s_authorship.add_argument("--yes", dest="apply", action="store_true")

    s_roles = sub.add_parser(
        "session-roles",
        help="Fill undetermined session roles from origin stamps (dry-run by default)",
    )
    s_roles.add_argument("--yes", dest="apply", action="store_true")
    s_roles.add_argument("--archive-root", type=Path,
                         help="raw-transcript archive holding claude/<project>/<id>.jsonl copies "
                              "of transcripts gone from ~/.claude/projects")

    # git-import
    s_git = sub.add_parser("git-import",
                           help="Import git commits with Session-ID attribution")
    s_git.add_argument("--days", type=int, default=30,
                       help="Lookback window (default: 30)")
    s_git.add_argument("--project", action="append",
                       help="Project(s) to import (default: agent-infra, intel, "
                            "phenome, genomics, skills)")

    # who — code line → session/model that authored it
    s_who = sub.add_parser("who", help="Which session/model authored a code line/range")
    s_who.add_argument("file", help="path[:LINE | :START-END] (e.g. src/agentlogs/db.py:25-40)")
    s_who.add_argument("--history", action="store_true",
                       help="Show EVERY session in the range's lineage (git log -L), "
                            "not just blame's last-touch. Requires a line range.")
    s_who.add_argument("--format", choices=["table", "json"], default="table")

    # whence — session → the code it produced
    s_whence = sub.add_parser("whence", help="What code a session produced")
    s_whence.add_argument("session", help="session_uuid / vendor_session_id")
    s_whence.add_argument("--format", choices=["table", "json"], default="table")

    # dispatch
    s_disp = sub.add_parser("dispatch", help="Analyze a session via llmx")
    s_disp.add_argument("session", help="session_uuid or session_pk")
    s_disp.add_argument("--prompt", help="Inline prompt text")
    s_disp.add_argument("--prompt-file", type=Path, help="Prompt from file")
    s_disp.add_argument("--model", default="gemini-3.1-pro-preview")
    s_disp.add_argument("--timeout", type=int, default=300)

    # prune ---------------------------------------------------------------
    s_prune = sub.add_parser(
        "prune",
        help="Delete sessions older than --keep-days and reclaim space (dry-run by default)",
    )
    s_prune.add_argument("--keep-days", type=int, default=LIVE_WINDOW_DAYS,
                         help=f"Retain sessions newer than this many days (default: {LIVE_WINDOW_DAYS})")
    s_prune.add_argument("--yes", "--apply", dest="apply", action="store_true",
                         help="Execute the prune (default: dry-run preview, deletes nothing)")
    s_prune.add_argument("--no-lock", action="store_true",
                         help="Skip the single-writer indexer lock (debug only)")
    s_prune.add_argument("--wait-seconds", type=float, default=30.0,
                         help="Block up to this long for the indexer lock before giving up "
                              "(default: 30; automation behind the 2h indexer should pass ~1800)")
    s_prune.add_argument("--check-room", action="store_true",
                         help="Only check that the prune transaction fits beside the DB: "
                              "exit 3 with the reason when --yes would refuse, else 0")

    s_compact = sub.add_parser(
        "compact",
        help="Apply the ingest storage policy to older rows: NULL payloads, cap "
             "injected context and tool output, VACUUM (dry-run default)",
    )
    s_compact.add_argument("--yes", "--apply", dest="apply", action="store_true",
                           help="Execute the UPDATEs + VACUUM")
    s_compact.add_argument("--no-lock", action="store_true",
                           help="Skip the single-writer indexer lock (debug only)")
    s_compact.add_argument("--wait-seconds", type=float, default=30.0,
                           help="Block up to this long for the indexer lock (default: 30)")

    s_snapshot = sub.add_parser(
        "snapshot",
        help="Write a consistent standalone SQLite snapshot under the indexer lock",
    )
    s_snapshot.add_argument("dest", type=Path, help="Output SQLite snapshot path")
    s_snapshot.add_argument("--no-lock", action="store_true",
                            help="Skip the single-writer indexer lock (debug only)")
    s_snapshot.add_argument("--wait-seconds", type=float, default=1800.0,
                            help="Block up to this long for the indexer lock (default: 1800)")
    s_snapshot.add_argument("--verify", action="store_true",
                            help="Run PRAGMA integrity_check on the finished snapshot (outside the lock)")

    s_maintain = sub.add_parser(
        "maintain-stores",
        help="Run unified local-store retention and bloat cleanup across all registered vendors",
    )
    s_maintain.add_argument("--yes", "--apply", dest="apply", action="store_true",
                            help="Execute maintenance (default: dry-run)")
    s_maintain.add_argument("--dest", type=Path, default=Path("/Volumes/2TBPNY/agentlogs-archive"),
                            help="Archive root for archive-before-prune snapshots")
    s_maintain.add_argument("--keep-days", type=int, default=LIVE_WINDOW_DAYS,
                            help=f"Retention window in days for vendor SQLite stores (default: {LIVE_WINDOW_DAYS})")
    s_maintain.add_argument("--snapshot-keep-days", type=int, default=14,
                            help="Retention window in days for vendor snapshot/undo dirs (default: 14)")
    s_maintain.add_argument("--vendor", action="append",
                            help="Limit to one or more vendors (repeatable; default: all)")

    # lifecycle-reindex — rebuild the RSI-lifecycle edge table -------------
    s_lc = sub.add_parser(
        "lifecycle-reindex",
        help="Rebuild lifecycle_edges from decisions/ ∪ research/ ∪ predictions",
    )
    s_lc.add_argument("--repo-root", type=Path, default=None,
                      help="agent-infra repo root holding decisions/, research/, "
                           "predictions.jsonl, scripts/lifecycle_relations.json "
                           "(default: git rev-parse --show-toplevel from cwd)")
    s_lc.add_argument("--format", choices=["table", "json"], default="table")

    return p


def _resolve_db_path(args) -> Path:
    return Path(args.db) if args.db else DEFAULT_DB_PATH


def _print_table(rows: list, columns: list[str] | None = None) -> None:
    if not rows:
        print("(no results)", file=sys.stderr)
        return
    if columns is None:
        columns = list(rows[0].keys()) if hasattr(rows[0], "keys") else None
    if columns is None:
        for row in rows:
            print(row)
        return
    widths = [len(c) for c in columns]
    render_rows: list[list[str]] = []
    for row in rows:
        values = [str(row[col] if row[col] is not None else "") for col in columns]
        render_rows.append(values)
        for i, v in enumerate(values):
            widths[i] = max(widths[i], len(v[:80]))
    print("  ".join(c.ljust(widths[i]) for i, c in enumerate(columns)))
    print("  ".join("-" * widths[i] for i in range(len(columns))))
    for values in render_rows:
        print("  ".join(values[i][:80].ljust(widths[i]) for i in range(len(values))))


def cmd_index(args) -> int:
    from . import fts
    from . import index as ix
    from .gateway import IndexerLockBusy, write_gateway

    vendors = args.vendor or list(ALL_VENDORS)

    def _run_all(db, reap: bool = False) -> int:
        if reap:
            # Under the exclusive lock, any 'running' row is a dead holder from a
            # prior crash/hard-deadline exit — finalize it so it stops tripping
            # doctor's stuck-holder warning.
            reaped = ix.reap_orphaned_runs(db)
            if reaped:
                print(f"[reap] finalized {reaped} orphaned 'running' indexer_runs row(s)")
        bulk = bool(getattr(args, "bulk", False))
        if bulk:
            # Drop FTS triggers — bulk-load mode rebuilds at the end.
            fts.drop_triggers(db)
            print("[bulk] dropped FTS triggers — will rebuild after indexing")
        prev_alarm = None  # set when the hard-deadline itimer is armed; disarmed in finally
        try:
            total_imported = total_skipped = total_failed = 0
            vendor_errors = 0
            since_ts = None
            if getattr(args, "since_days", None) is not None:
                import time as _time
                since_ts = _time.time() - args.since_days * 86400
            # Total wall-clock budget shared across all vendors (absolute
            # monotonic deadline). index_vendor checks it between sources and
            # defers the rest to the next run when exceeded.
            import time as _time2
            max_run_s = getattr(args, "max_run_seconds", 600.0) or 0.0
            run_deadline = (_time2.monotonic() + max_run_s) if max_run_s > 0 else None
            if max_run_s > 0:
                # Hard backstop for a hang INSIDE one source (pure-Python parse,
                # which the sqlite progress handler can't interrupt): SIGALRM
                # hard-exits so the flock + RAM are released. WAL rolls back any
                # open txn on next open; the run resumes next cycle. exit 75 and
                # no launchd KeepAlive => no crash-loop.
                import os as _os
                import signal as _signal
                def _hard_deadline(_sig, _frm):
                    _os.write(2, b"[agentlogs] HARD run deadline exceeded -- exiting 75\n")
                    _os._exit(75)
                try:
                    prev_alarm = _signal.signal(_signal.SIGALRM, _hard_deadline)
                    _signal.setitimer(_signal.ITIMER_REAL, max_run_s + 60.0)
                except (ValueError, OSError):
                    pass  # not main thread / unsupported — soft deadline still applies
            # Fairness: index the most-behind vendor first so one vendor's big
            # backlog (claude, 1754 sessions) can't monopolize the shared
            # run_deadline and starve another. Codex went dark 06-09→06-13 exactly
            # this way (claude indexed first, ate the budget; same class as the
            # May-4 incident). Order by each vendor's newest session, oldest-first;
            # vendors with no sessions yet sort first (most behind).
            run_vendors = vendors
            if len(vendors) > 1:
                placeholders = ",".join("?" * len(vendors))
                newest = dict(db.execute(
                    f"SELECT vendor, MAX(start_ts) FROM sessions "
                    f"WHERE vendor IN ({placeholders}) GROUP BY vendor",
                    vendors,
                ).fetchall())
                run_vendors = sorted(vendors, key=lambda v: (newest.get(v) or ""))
            for v in run_vendors:
                stats = ix.index_vendor(
                    db, v, limit_sources=args.limit_sources, force=args.force,
                    source_timeout_s=getattr(args, "source_timeout", 180.0),
                    since_ts=since_ts, deadline=run_deadline,
                )
                # index_vendor catches outer exceptions and writes
                # indexer_runs.status='error'; check for those vendor-level
                # fatals so the CLI exits non-zero.
                latest = db.execute(
                    "SELECT status FROM indexer_runs "
                    "WHERE vendor = ? ORDER BY run_id DESC LIMIT 1",
                    (v,),
                ).fetchone()
                if latest and latest["status"] == "error":
                    vendor_errors += 1
                print(
                    f"{v}: discovered={stats.sources_discovered} "
                    f"imported={stats.sources_imported} skipped={stats.sources_skipped} "
                    f"failed={stats.sources_failed} events={stats.events_written}"
                    + (" [VENDOR ERROR]" if (latest and latest["status"] == "error") else "")
                )
                total_imported += stats.sources_imported
                total_skipped += stats.sources_skipped
                total_failed += stats.sources_failed
            # Per-source watchdog timeouts are expected on pathological sources;
            # vendor-level errors (discovery/lock fatals) are the real failure.
            # Exit 0 when any source imported so launchd doesn't stay red while
            # mega-transcripts drain across runs (witnessed: 4×78MB @ 180s each).
            return 1 if vendor_errors else (1 if total_failed and not total_imported else 0)
        finally:
            if prev_alarm is not None:
                # Disarm the backstop once indexing ends: a live itimer outlives
                # this call and _exit(75)s any in-process caller minutes later
                # (pytest died mid-suite this way, 2026-10-22).
                import signal as _signal
                _signal.setitimer(_signal.ITIMER_REAL, 0)
                _signal.signal(_signal.SIGALRM, prev_alarm)
            if bulk:
                # Rebuild FTS index from events table content, then recreate
                # triggers so subsequent (non-bulk) indexing keeps FTS in sync.
                print("[bulk] rebuilding events_fts...")
                fts.rebuild(db)
                fts.create_triggers(db)
                print("[bulk] FTS rebuilt + triggers restored")

    try:
        with write_gateway(_resolve_db_path(args), no_lock=args.no_lock) as db:
            return _run_all(db, reap=not args.no_lock)
    except IndexerLockBusy:
        print("another indexer is running; exiting cleanly", file=sys.stderr)
        return 0


def _history_ro():
    """Read-only history connection, or None with a [DEGRADED] line."""
    from .history import DEFAULT_HISTORY_DB
    from .sqlro import connect_ro

    if not DEFAULT_HISTORY_DB.exists():
        print(f"[DEGRADED] history store not found at {DEFAULT_HISTORY_DB} (2TBPNY mounted?); "
              f"only the live {LIVE_WINDOW_DAYS}-day window was read", file=sys.stderr)
        return None
    return connect_ro(DEFAULT_HISTORY_DB)


def _search_dbs(args) -> list:
    dbs = [connect_ro(_resolve_db_path(args))]
    if getattr(args, "all", False):
        hist = _history_ro()
        if hist is not None:
            dbs.append(hist)
    return dbs


def cmd_search(args) -> int:
    from . import search as se

    dbs = _search_dbs(args)
    try:
        if args.mode == "session":
            hits, seen = [], set()
            for db in dbs:  # live first: its copy of a session wins
                for h in se.search_sessions(
                    db, args.query,
                    vendor=args.vendor, project=args.project,
                    since=args.since, until=args.until, limit=args.limit, raw_fts=args.fts,
                ):
                    key = h.session_uuid or (id(db), h.session_pk)
                    if key not in seen:
                        seen.add(key)
                        hits.append(h)
            hits = hits[: args.limit]
            if args.format == "json":
                print(json.dumps([asdict(h) for h in hits], indent=2, default=str))
            else:
                if not hits:
                    print("(no hits)", file=sys.stderr)
                    return 0
                for h in hits:
                    print(
                        f"{h.session_uuid or h.session_pk}  "
                        f"{h.vendor:<8}  {h.project_slug or '-':<16}  "
                        f"{h.matching_events:>3} hits  {h.start_ts or '-'}"
                    )
                    if h.snippet:
                        print(f"  {h.snippet}")
        else:
            from .fts import SEARCHABLE_KINDS
            if args.kind and args.kind not in SEARCHABLE_KINDS:
                print(f"kind {args.kind!r} is not in the search index; indexed kinds: "
                      f"{', '.join(sorted(SEARCHABLE_KINDS))}", file=sys.stderr)
                return 2
            hits, seen = [], set()
            for db in dbs:
                for h in se.search_events(
                    db, args.query,
                    vendor=args.vendor, project=args.project,
                    since=args.since, until=args.until, kind=args.kind,
                    limit=args.limit, raw_fts=args.fts,
                ):
                    if h.event_id not in seen:
                        seen.add(h.event_id)
                        hits.append(h)
            hits = sorted(hits, key=lambda h: h.ts or "", reverse=True)[: args.limit]
            if args.format == "json":
                print(json.dumps([asdict(h) for h in hits], indent=2, default=str))
            else:
                for h in hits:
                    print(f"[{h.ts or '-'}] {h.vendor}/{h.project_slug or '-'} "
                          f"{h.kind}: {h.snippet}")
        return 0
    except sqlite3.OperationalError as exc:
        if args.fts and "fts5" in str(exc).lower():
            print(f"bad FTS5 query: {exc}", file=sys.stderr)
            return 2
        raise
    finally:
        for db in dbs:
            db.close()


def cmd_show(args) -> int:
    from . import search as se
    from . import show as sh

    db = connect_ro(_resolve_db_path(args))
    try:
        row = se.get_session(db, args.session)
        if not row and not args.db:
            # past the live window: the history store holds it
            hist = _history_ro()
            if hist is not None:
                row = se.get_session(hist, args.session)
                if row:
                    db.close()
                    db = hist
                else:
                    hist.close()
        if not row:
            print(f"session not found: {args.session}", file=sys.stderr)
            return 2
        if args.format == "json":
            print(sh.render_json(db, row["session_pk"]))
        else:
            print(sh.render_text(db, row["session_pk"]))
        return 0
    finally:
        db.close()


def cmd_recent(args) -> int:
    from . import search as se

    db = connect_ro(_resolve_db_path(args))
    try:
        rows = se.recent_sessions(
            db, vendor=args.vendor, project=args.project,
            role=getattr(args, "role", None), limit=args.limit,
        )
        if args.format == "json":
            print(json.dumps([dict(r) for r in rows], indent=2, default=str))
        else:
            _print_table(
                rows,
                ["session_uuid", "vendor", "project_slug", "start_ts",
                 "duration_min", "model", "role", "first_message"],
            )
        return 0
    finally:
        db.close()


def cmd_query(args) -> int:
    from . import query as q

    if not args.name:
        for name in q.list_queries():
            qparams = q.query_params(name)
            suffix = f"  params: {', '.join(qparams)}" if qparams else ""
            print(f"  {name}{suffix}")
        return 0

    db = connect_ro(_resolve_db_path(args))
    try:
        params: dict[str, object] = {}
        for kv in args.param:
            if "=" not in kv:
                print(f"bad --param {kv!r} (expected key=value)", file=sys.stderr)
                return 2
            k, _, v = kv.partition("=")
            # Coerce numeric-looking values so :limit / :offset bind as INTEGER.
            try:
                params[k] = int(v)
            except ValueError:
                try:
                    params[k] = float(v)
                except ValueError:
                    params[k] = v
        rows = q.run_query(db, args.name, **params)
        if args.format == "json":
            print(json.dumps([dict(r) for r in rows], indent=2, default=str))
        else:
            _print_table(rows)
        return 0
    finally:
        db.close()


def cmd_sql(args) -> int:
    from . import sqlro
    from .history import DEFAULT_HISTORY_DB

    path = DEFAULT_HISTORY_DB if args.history else _resolve_db_path(args)
    if not Path(path).exists():
        print(f"store not found: {path}", file=sys.stderr)
        return 2
    db = sqlro.connect_ro(path)
    try:
        try:
            rows = sqlro.run_sql(db, args.statement, args.limit or None)
        except sqlite3.Error as exc:
            print(f"sql error: {exc}", file=sys.stderr)
            return 2
        if args.format == "json":
            print(json.dumps([dict(r) for r in rows], indent=2, default=str))
        else:
            _print_table(rows)
        return 0
    finally:
        db.close()


def cmd_describe(args) -> int:
    from . import sqlro
    from .history import DEFAULT_HISTORY_DB

    path = DEFAULT_HISTORY_DB if args.history else _resolve_db_path(args)
    if not Path(path).exists():
        print(f"store not found: {path}", file=sys.stderr)
        return 2
    db = sqlro.connect_ro(path)
    try:
        print(f"store: {path}")
        print(sqlro.describe(db))
        return 0
    finally:
        db.close()


def cmd_history(args) -> int:
    from . import history as hi

    if args.history_cmd == "stats":
        if not hi.DEFAULT_HISTORY_DB.exists():
            print(f"history store not found: {hi.DEFAULT_HISTORY_DB}", file=sys.stderr)
            return 2
        from .sqlro import connect_ro
        db = connect_ro(hi.DEFAULT_HISTORY_DB)
        try:
            n, lo, top = db.execute("SELECT COUNT(*), MIN(start_ts), MAX(start_ts) FROM sessions").fetchone()
            size = hi.DEFAULT_HISTORY_DB.stat().st_size / 1e9
            print(f"{hi.DEFAULT_HISTORY_DB}: {n} sessions, {lo} .. {top}, {size:.2f} GB")
            return 0
        finally:
            db.close()
    path = Path(args.history_db) if args.history_db else hi.DEFAULT_HISTORY_DB
    if not path.parent.exists():
        print(f"FAIL: history volume not mounted: {path.parent}", file=sys.stderr)
        return 1
    db = connect(path)
    try:
        if args.history_cmd == "merge":
            for src in args.sources:
                if src.endswith(".zst"):
                    print(f"decompress first: {src}", file=sys.stderr)
                    return 2
            for src in args.sources:
                hi.merge_source(db, src, bulk=args.bulk)
            if args.bulk:
                hi._log("rebuilding the search index")
                hi.finish_bulk(db)
            return 0
        try:
            hi.append_live(db, _resolve_db_path(args), args.keep_days)
        except RuntimeError as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            return 1
        return 0
    finally:
        db.close()


def cmd_stats(args) -> int:
    from dataclasses import asdict
    from . import health as h

    db_path = _resolve_db_path(args)
    db = connect(db_path)
    try:
        size_mb = h.db_size_bytes(db_path) / 1024 / 1024
        print(f"DB: {db_path}  ({size_mb:.1f} MB)")
        print()
        stats = h.vendor_stats(db)
        _print_table(
            [asdict(vs) for vs in stats],
            ["vendor", "sessions", "runs", "events", "tool_calls",
             "last_session_at", "last_index_success_at",
             "last_parse_error_at", "parse_errors_7d", "orphaned_7d"],
        )
        if any(vs.orphaned_7d for vs in stats):
            print()
            print("note: orphaned_7d = indexer runs reaped after a --max-run-seconds "
                  "hard-deadline exit (crash recovery, not a parse failure). "
                  "Only parse_errors_7d indicates a broken adapter.")
        return 0
    finally:
        db.close()


def cmd_dispatch(args) -> int:
    from . import dispatch as dp
    from . import search as se

    prompt: str | None = args.prompt
    if args.prompt_file:
        prompt = args.prompt_file.read_text(encoding="utf-8")
    if not prompt:
        print("--prompt or --prompt-file required", file=sys.stderr)
        return 2

    db = connect(_resolve_db_path(args))
    try:
        row = se.get_session(db, args.session)
        if not row:
            print(f"session not found: {args.session}", file=sys.stderr)
            return 2
        return dp.dispatch_session(
            db, row["session_pk"],
            prompt=prompt, model=args.model, timeout_s=args.timeout,
        )
    finally:
        db.close()


def cmd_git_import(args) -> int:
    from .git_import import import_git_commits
    from .gateway import IndexerLockBusy, write_gateway

    try:
        with write_gateway(_resolve_db_path(args)) as db:
            count = import_git_commits(
                db, projects=args.project, days=args.days,
            )
            print(f"Imported {count} commits across "
                  f"{len(args.project) if args.project else 5} projects "
                  f"({args.days}d window)")
            rows = db.execute(
                "SELECT COUNT(*) FROM v_fix_chains WHERE fix1_date >= "
                "date('now', ?)", (f"-{args.days} days",),
            ).fetchone()
            if rows and rows[0]:
                print(f"Fix-of-fix chains in window: {rows[0]}")
            return 0
    except IndexerLockBusy:
        print("another indexer/import is running; exiting cleanly", file=sys.stderr)
        return 0


def _fmt_who_row(h) -> dict:
    # Prefer the RAW trailer id (h.session_id) — it matches the trailer and is what
    # `whence`/`show` accept. session_uuid is `vendor:raw`-namespaced; strip the prefix.
    sid = h.session_id or (h.session_uuid or "").split(":", 1)[-1] or "unknown"
    return {
        "lines": f"{h.start}-{h.end}" if h.end != h.start else str(h.start),
        "commit": h.sha[:8],
        "date": (h.authored_at or "")[:10],
        "session": sid[:8] if sid != "unknown" else "unknown",
        "model": h.model or ("unknown" if h.note == "pre-index" else "-"),
        "effort": "n/a",
        "scope": h.scope or "-",
        "subject": (h.subject or "")[:48],
        "note": h.note or "",
    }


def cmd_who(args) -> int:
    from . import provenance as pv

    db = connect_ro(_resolve_db_path(args))
    try:
        fn = pv.history if args.history else pv.who
        try:
            rel, hunks = fn(db, args.file)
        except (FileNotFoundError, ValueError) as e:
            print(f"who: {e}", file=sys.stderr)
            return 2
        rows = [_fmt_who_row(h) for h in hunks]
        if args.format == "json":
            print(json.dumps(rows, indent=2, default=str))
            return 0
        mode = "lineage (oldest→newest)" if args.history else "last-authored"
        print(f"{rel}  [{mode}]")
        _print_table(
            rows,
            ["lines", "commit", "date", "session", "model", "effort", "scope", "subject", "note"],
        )
        return 0
    finally:
        db.close()


def cmd_whence(args) -> int:
    from . import provenance as pv

    db = connect_ro(_resolve_db_path(args))
    try:
        sess, rows = pv.whence(db, args.session)
        if args.format == "json":
            print(json.dumps(
                {"session": dict(sess) if sess else None,
                 "commits": [dict(r) for r in rows]},
                indent=2, default=str))
            return 0
        if sess is None and not rows:
            print(f"no session or commits for {args.session!r}", file=sys.stderr)
            return 2
        if sess is not None:
            print(f"session {sess['session_uuid']}  {sess['vendor']}  "
                  f"model={sess['model'] or 'unknown'}  "
                  f"start={sess['start_ts'] or '-'}  "
                  f"dur={sess['duration_min'] or '-'}min  "
                  f"lines={sess['transcript_lines'] or '-'}")
        print(f"produced {len(rows)} commit(s):")
        _print_table(
            rows,
            ["authored_at", "hash", "project", "files",
             "insertions", "deletions", "subject"],
        )
        return 0
    finally:
        db.close()


def cmd_prune(args) -> int:
    from . import prune as pr
    from .gateway import IndexerLockBusy, write_gateway

    try:
        with write_gateway(
            _resolve_db_path(args),
            no_lock=args.no_lock,
            timeout_s=getattr(args, "wait_seconds", 30.0),
        ) as db:
            if args.check_room:
                over = pr.plan_prune(db, args.keep_days).sessions
                refused = pr.prune_refused(db) if over else None
                if refused:
                    print(refused, file=sys.stderr)
                    return 3
                print(f"room ok: {over:,} sessions over retention")
                return 0
            if not args.apply:
                plan = pr.plan_prune(db, args.keep_days)
                print(f"[dry-run] keep_days={plan.keep_days}  cutoff={plan.cutoff}")
                print(f"  would delete: sessions={plan.sessions:,} runs={plan.runs:,} "
                      f"events={plan.events:,} tool_calls={plan.tool_calls:,} "
                      f"file_touches={plan.file_touches:,} record_refs≈{plan.record_refs:,}")
                print(f"  db size now: {plan.size_before_mb:,.0f} MB "
                      f"(VACUUM reclaims free pages on --yes)")
                print("  re-run with --yes to execute")
                return 0
            plan = pr.apply_prune(db, args.keep_days)
            reclaimed = plan.size_before_mb - (plan.size_after_mb or plan.size_before_mb)
            print(f"[pruned] keep_days={plan.keep_days}  cutoff={plan.cutoff}")
            print(f"  deleted: sessions={plan.sessions:,} runs={plan.runs:,} "
                  f"events={plan.events:,} tool_calls={plan.tool_calls:,} "
                  f"file_touches={plan.file_touches:,} record_refs={plan.record_refs:,}")
            print(f"  db size: {plan.size_before_mb:,.0f} MB -> "
                  f"{plan.size_after_mb:,.0f} MB (reclaimed {reclaimed:,.0f} MB)")
            if plan.vacuum_skipped:
                print(f"  {plan.vacuum_skipped}")
            return 0
    except pr.NoRoomError as e:
        # Same class as the lock skip below: nothing was pruned, so exit 3.
        print(f"{e} (exit 3)", file=sys.stderr)
        return 3
    except IndexerLockBusy:
        # Skipped work is NOT done work: exit 3 so automation can't read a
        # lock-contended no-op as a successful prune (false-all-clear class,
        # caught live 2026-07-05 — archive recipe printed success over a skip).
        print("another indexer/prune is running; NOT pruned (exit 3) — "
              "retry or raise --wait-seconds", file=sys.stderr)
        return 3


def cmd_repair_provenance(args) -> int:
    from .locks import IndexerLockBusy, indexer_lock
    from .paths import AGENTLOGS_LOCK
    from .provenance_repair import apply_repair, open_unmigrated, plan_repair

    try:
        with indexer_lock(AGENTLOGS_LOCK, timeout_s=args.wait_seconds):
            db = open_unmigrated(_resolve_db_path(args))
            try:
                if not args.apply:
                    plan = plan_repair(db)
                    print("[dry-run] legacy per-import provenance")
                    print(f"  record_refs={plan.record_refs:,} "
                          f"pointer_upper_bound={plan.pointer_upper_bound:,}")
                    print(f"  db size now: {plan.size_before_mb:,.0f} MB")
                    print("  re-run with --yes on a verified database clone")
                    return 0
                result = apply_repair(db, log=lambda message: print(message, flush=True))
                print("[repaired] source-stable provenance")
                print(f"  record_refs: {result.record_refs_before:,} -> "
                      f"{result.record_refs_after:,}")
                print(f"  db size: {result.size_before_mb:,.0f} MB -> "
                      f"{result.size_after_mb:,.0f} MB")
                print(f"  elapsed: {result.elapsed_s:,.1f}s")
                return 0
            finally:
                db.close()
    except IndexerLockBusy:
        print("another agentlogs writer is running; NOT repaired (exit 3)", file=sys.stderr)
        return 3


def cmd_authorship_reindex(args) -> int:
    from . import authorship_reindex as ar
    from .gateway import IndexerLockBusy, write_gateway

    try:
        with write_gateway(_resolve_db_path(args)) as db:
            plan = ar.apply_reindex(db) if args.apply else ar.plan_reindex(db)
            tag = "labeled" if args.apply else "dry-run"
            print(f"[{tag}] meta_injected rows={plan.rows:,} sessions={plan.sessions:,}")
            if not args.apply:
                print("  re-run with --yes to label and refresh first_message")
            return 0
    except IndexerLockBusy:
        print("another agentlogs writer is running; NOT relabeled (exit 3)", file=sys.stderr)
        return 3


def cmd_session_roles(args) -> int:
    from . import session_roles as sr
    from .gateway import IndexerLockBusy, write_gateway

    try:
        with write_gateway(_resolve_db_path(args)) as db:
            fill = sr.apply_roles if args.apply else sr.plan_roles
            plan = fill(db, args.archive_root)
            tag = "filled" if args.apply else "dry-run"
            for (vendor, role), n in sorted(plan.roles.items()):
                print(f"[{tag}] {vendor:<7} {role:<9} {n:>6,}")
            for (vendor, why), n in sorted(plan.undetermined.items()):
                print(f"[{tag}] {vendor:<7} {'NULL':<9} {n:>6,}  {why}")
            if not args.apply:
                print("  re-run with --yes to write")
            return 0
    except IndexerLockBusy:
        print("another agentlogs writer is running; NOT filled (exit 3)", file=sys.stderr)
        return 3


def cmd_compact(args) -> int:
    from . import compact as cp
    from .gateway import IndexerLockBusy, write_gateway

    try:
        with write_gateway(
            _resolve_db_path(args),
            no_lock=args.no_lock,
            timeout_s=getattr(args, "wait_seconds", 30.0),
        ) as db:
            plan = cp.apply_compact(db) if args.apply else cp.plan_compact(db)
            tag = "compact" if args.apply else "dry-run"
            print(f"[{tag}] payloads: {plan.payload_rows:,} rows, "
                  f"{plan.payload_bytes / 2**20:,.0f} MB")
            print(f"[{tag}] capped text: {plan.text_rows:,} rows, "
                  f"saves {plan.text_bytes_saved / 2**20:,.0f} MB")
            if not args.apply:
                print(f"  db size now: {plan.size_before_mb:,.0f} MB; re-run with --yes to execute")
                print("  full text stays in the raw JSONL. A re-index re-applies the caps; "
                      "to store more, raise the limits in textcap.py first.")
                return 0
            reclaimed = plan.size_before_mb - (plan.size_after_mb or plan.size_before_mb)
            print(f"  db size: {plan.size_before_mb:,.0f} MB -> "
                  f"{plan.size_after_mb:,.0f} MB (reclaimed {reclaimed:,.0f} MB)")
            if plan.vacuum_skipped:
                print(f"  {plan.vacuum_skipped}; rerun compact once there is room")
            return 0
    except IndexerLockBusy:
        # Skipped work is not done work (same contract as prune).
        print("another indexer/compact is running; NOT compacted (exit 3) - "
              "retry or raise --wait-seconds", file=sys.stderr)
        return 3


def cmd_lifecycle_reindex(args) -> int:
    from . import lifecycle as lc

    repo_root = args.repo_root or lc.default_repo_root()
    db = connect(_resolve_db_path(args))
    try:
        manifest = lc.build_edges(db, repo_root)
    finally:
        db.close()

    if args.format == "json":
        print(json.dumps(manifest, indent=2))
        return 0

    nc = manifest["nodes_by_source"]
    n_unknown = len(manifest["unknown_strings"])
    print("lifecycle-reindex (agentlogs-native; lifecycle_edges rebuilt)")
    print(f"  nodes: {manifest['nodes_total']} total — "
          f"decisions={nc['decision']} research={nc['research']} "
          f"predictions={nc['prediction']}")
    print(f"  edges: {manifest['edges_total']} total — "
          f"traversable={manifest['edges_traversable']} "
          f"weak={manifest['edges_weak']} dangling={manifest['edges_dangling']}")
    print(f"  unknown relation strings (vocab gaps): {n_unknown}"
          + (f" -> {sorted(manifest['unknown_strings'])}" if n_unknown else ""))
    return 0


def cmd_snapshot(args) -> int:
    from . import snapshot as snap

    try:
        res = snap.snapshot_db(
            _resolve_db_path(args),
            args.dest,
            timeout_s=args.wait_seconds,
            no_lock=args.no_lock,
            verify=args.verify,
        )
    except snap.IndexerLockBusy:
        print(
            "another indexer/writer is running; NOT snapshotted (exit 3) — "
            "retry or raise --wait-seconds",
            file=sys.stderr,
        )
        return 3
    mb = res.bytes_written / 1_048_576
    suffix = f", integrity=ok in {res.verify_elapsed_s:.1f}s" if res.verified else ""
    print(f"[snapshot] {res.dst_path} ({mb:,.1f} MB in {res.elapsed_s:.1f}s{suffix})")
    return 0


def cmd_maintain_stores(args) -> int:
    from .stores import maintain_stores

    results = maintain_stores(
        dest=args.dest,
        keep_days=args.keep_days,
        snapshot_keep_days=args.snapshot_keep_days,
        apply=args.apply,
        vendors=set(args.vendor) if args.vendor else None,
    )
    refused = 0
    total_saved = 0
    for r in results:
        before_mb = r.bytes_before / 1_048_576
        after_mb = r.bytes_after / 1_048_576
        saved_mb = r.bytes_saved / 1_048_576
        total_saved += r.bytes_saved
        extra = f" | {r.note}" if r.note else ""
        if r.archive_path:
            extra += f" | archive={r.archive_path}"
        print(
            f"[{r.status:<8}] {r.rule_name:<32} items={r.items:<7,} "
            f"{before_mb:7.1f}MB -> {after_mb:7.1f}MB (save {saved_mb:6.1f}MB){extra}"
        )
        if r.status == "refused":
            refused += 1
    tag = "reclaimed" if args.apply else "estimated"
    print(f"maintain-stores ({'apply' if args.apply else 'dry-run'}): {tag} {total_saved / 1_048_576:,.1f} MB")
    return 3 if refused else 0


_COMMANDS = {
    "index": cmd_index,
    "repair-provenance": cmd_repair_provenance,
    "authorship-reindex": cmd_authorship_reindex,
    "session-roles": cmd_session_roles,
    "prune": cmd_prune,
    "compact": cmd_compact,
    "snapshot": cmd_snapshot,
    "maintain-stores": cmd_maintain_stores,
    "search": cmd_search,
    "show": cmd_show,
    "recent": cmd_recent,
    "query": cmd_query,
    "stats": cmd_stats,
    "dispatch": cmd_dispatch,
    "git-import": cmd_git_import,
    "who": cmd_who,
    "whence": cmd_whence,
    "lifecycle-reindex": cmd_lifecycle_reindex,
    "sql": cmd_sql,
    "describe": cmd_describe,
    "history": cmd_history,
}


def main(argv: list[str] | None = None) -> int:
    parser = _make_parser()
    args = parser.parse_args(argv)
    return _COMMANDS[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
