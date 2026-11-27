from __future__ import annotations

import json
import re
import sqlite3
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..authorship import is_injected_user_text
from ..paths import AGY_DIR
from .common import (
    DiscoveredSource,
    EventRow,
    ParsedSource,
    RunConfigRow,
    RunEdgeRow,
    RunRow,
    SessionRow,
    SourceRecord,
    ToolCallRow,
    file_touches_from_tool,
    json_loads_maybe,
    mcp_server_from_name,
    merge_tool_call,
    parse_timestamp,
    slug_from_path,
    stable_hash,
    stable_id,
    tool_source_from_name,
    utf8_len,
)

PARSER_NAME = "agy"
PARSER_VERSION = "2026-11-27.1"
CLIENT = "antigravity-cli"

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_META_TAG_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.DOTALL,
)
_EXIT_CODE_RE = re.compile(r"Command exited with code (-?\d+)\.")
_TOOL_RESULT_TYPES = frozenset({
    "GENERIC",
    "RUN_COMMAND",
    "GREP_SEARCH",
    "VIEW_FILE",
    "LIST_DIRECTORY",
    "ASK_QUESTION",
})
_AUX_WORKSPACE_SEGMENTS = frozenset({
    "lane-out",
    "lane-tmp",
    "cpu-slots",
    "uv",
})

# Small mtime-keyed caches so indexing 100+ agy transcripts reads sidecars once.
_SUMMARY_CACHE: dict[Path, tuple[tuple[int, int, int, int], dict[str, dict[str, Any]], dict[str, list[str]]]] = {}
_HISTORY_CACHE: dict[Path, tuple[tuple[int, int], set[str]]] = {}


def parser_identity() -> tuple[str, str]:
    return PARSER_NAME, PARSER_VERSION


def discover_sources(root: Path | None = None) -> list[DiscoveredSource]:
    """Discover Antigravity CLI (`agy`) conversation transcripts.

    Layout: ~/.gemini/antigravity-cli/brain/<conversation-uuid>/.system_generated/logs/transcript.jsonl
    """
    base = (root or (AGY_DIR / "brain")).expanduser()
    if not base.exists():
        return []
    sources: list[DiscoveredSource] = []
    for path in sorted(base.glob("*/.system_generated/logs/transcript.jsonl")):
        sources.append(DiscoveredSource(vendor="agy", source_kind="transcript_jsonl", path=path))
    return sources


def _app_data_dir_for_transcript(path: Path) -> Path | None:
    if len(path.parents) >= 5 and path.parents[3].name == "brain":
        return path.parents[4]
    return None


def _stat_pair(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _load_summary_store(
    app_data_dir: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]] | None:
    if app_data_dir is None:
        return None
    db_path = app_data_dir / "conversation_summaries.db"
    if not db_path.is_file():
        return None
    wal_path = app_data_dir / "conversation_summaries.db-wal"
    sig = (*_stat_pair(db_path), *_stat_pair(wal_path))
    cached = _SUMMARY_CACHE.get(db_path)
    if cached is not None and cached[0] == sig:
        return cached[1], cached[2]

    summaries: dict[str, dict[str, Any]] = {}
    children_by_parent: dict[str, list[str]] = {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        rows = conn.execute(
            """
            SELECT conversation_id, workspace_uris, parent_conversation_id,
                   nesting_depth, agent_name, title, status
            FROM conversation_summaries
            """
        ).fetchall()
        for cid, workspace_uris, parent_id, nesting_depth, agent_name, title, status in rows:
            if not cid:
                continue
            parent = parent_id or None
            summaries[cid] = {
                "workspace_uris": workspace_uris,
                "parent_conversation_id": parent,
                "nesting_depth": int(nesting_depth or 0),
                "agent_name": agent_name or None,
                "title": title or None,
                "status": status or None,
            }
            if parent:
                children_by_parent.setdefault(parent, []).append(cid)
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()

    _SUMMARY_CACHE[db_path] = (sig, summaries, children_by_parent)
    return summaries, children_by_parent


def _load_history_ids(app_data_dir: Path | None) -> set[str] | None:
    if app_data_dir is None:
        return None
    hist_path = app_data_dir / "history.jsonl"
    if not hist_path.is_file():
        return None
    sig = _stat_pair(hist_path)
    cached = _HISTORY_CACHE.get(hist_path)
    if cached is not None and cached[0] == sig:
        return cached[1]

    ids: set[str] = set()
    try:
        with hist_path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                cid = obj.get("conversationId")
                if isinstance(cid, str) and cid:
                    ids.add(cid)
    except OSError:
        return None

    _HISTORY_CACHE[hist_path] = (sig, ids)
    return ids


def session_role(
    path: Path,
    session_id: str,
    *,
    summary: dict[str, Any] | None = None,
    has_summary_store: bool = False,
    history_ids: set[str] | None = None,
) -> str | None:
    """Authoritative sessions.session_role for an Antigravity CLI conversation.

    - Subagents have parent_conversation_id or nesting_depth > 0 in conversation_summaries.db.
    - Interactive operator sessions stamp their conversationId into history.jsonl.
    - Non-subagent sessions absent from history.jsonl (when sidecars are present) are
      headless `agy -p` dispatches (lanes, llmx, probes).
    - Without sidecars (e.g. an isolated archived transcript), return None rather than guess.
    """
    if summary is None and not has_summary_store and history_ids is None:
        app_dir = _app_data_dir_for_transcript(path)
        store = _load_summary_store(app_dir)
        if store is not None:
            has_summary_store = True
            summary = store[0].get(session_id)
        history_ids = _load_history_ids(app_dir)

    if summary is not None:
        if summary.get("parent_conversation_id") or int(summary.get("nesting_depth") or 0) > 0:
            return "subagent"
    if history_ids is not None and session_id in history_ids:
        return "operator"
    if summary is not None or history_ids is not None or has_summary_store:
        return "dispatch"
    return None


def _uri_to_path(uri: str) -> str:
    if uri.startswith("file://"):
        return unquote(urlparse(uri).path)
    return uri


def _is_aux_workspace(path_str: str) -> bool:
    p = Path(path_str)
    if p.name in _AUX_WORKSPACE_SEGMENTS:
        return True
    if any(part in _AUX_WORKSPACE_SEGMENTS for part in p.parts[-2:]):
        return True
    return False


def _workspace_root_from_summary(
    summary: dict[str, Any] | None,
    summaries: dict[str, dict[str, Any]] | None,
) -> str | None:
    if not summary:
        return None
    raw_uris = summary.get("workspace_uris")
    uris: list[str] = []
    if isinstance(raw_uris, str) and raw_uris.strip():
        parsed = json_loads_maybe(raw_uris)
        if isinstance(parsed, list):
            uris = [str(u) for u in parsed if u]
    elif isinstance(raw_uris, list):
        uris = [str(u) for u in raw_uris if u]

    paths = [_uri_to_path(u) for u in uris if u]
    if not paths:
        parent_id = summary.get("parent_conversation_id")
        if parent_id and summaries and parent_id in summaries:
            return _workspace_root_from_summary(summaries[parent_id], None)
        return None

    non_aux = [p for p in paths if not _is_aux_workspace(p)]
    candidates = non_aux or paths

    chosen = next((p for p in candidates if "/Projects/" in p), candidates[-1])

    # Subagent worktree dirs live under antigravity-cli/worktrees/<parent-uuid>/subagent-*;
    # attribute to the parent conversation's workspace when available.
    if "/antigravity-cli/worktrees/" in chosen:
        parent_id = summary.get("parent_conversation_id")
        if parent_id and summaries and parent_id in summaries:
            parent_root = _workspace_root_from_summary(summaries[parent_id], None)
            if parent_root:
                return parent_root
    return chosen


def _unwrap_user_request(text: str) -> str:
    match = _USER_REQUEST_RE.search(text)
    if match:
        return match.group(1).strip()
    cleaned = _META_TAG_RE.sub("", text).strip()
    return cleaned or text.strip()


def _decode_tool_args(raw_args: Any) -> Any:
    if isinstance(raw_args, dict):
        return {k: json_loads_maybe(v) for k, v in raw_args.items()}
    return json_loads_maybe(raw_args)


def _tool_source_and_mcp(tool_name: str, args: Any) -> tuple[str, str | None]:
    if tool_name == "call_mcp_tool" and isinstance(args, dict):
        server = args.get("ServerName") or args.get("server_name")
        return "mcp", (str(server) if server else None)
    return tool_source_from_name(tool_name), mcp_server_from_name(tool_name)


def _extract_exit_code(text: str) -> int | None:
    match = _EXIT_CODE_RE.search(text)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _file_mtime(path: Path) -> str:
    ts = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_source(source: DiscoveredSource) -> ParsedSource:
    path = source.path
    bundle = ParsedSource()
    tool_calls: dict[str, ToolCallRow] = {}
    pending_tool_ids: deque[str] = deque()

    session_id = path.parents[2].name if len(path.parents) >= 3 else path.stem
    run_id = f"agy:{session_id}"

    app_dir = _app_data_dir_for_transcript(path)
    summary_store = _load_summary_store(app_dir)
    summaries = summary_store[0] if summary_store else None
    children_by_parent = summary_store[1] if summary_store else None
    summary = summaries.get(session_id) if summaries else None
    history_ids = _load_history_ids(app_dir)

    project_root = _workspace_root_from_summary(summary, summaries)
    project_slug = slug_from_path(project_root)

    started_at: str | None = None
    ended_at: str | None = None
    model_resolved: str | None = None

    with path.open(encoding="utf-8", errors="replace") as handle:
        byte_start = 0
        for line_no, raw_line in enumerate(handle, 1):
            byte_end = byte_start + utf8_len(raw_line)
            raw = raw_line.strip()
            if not raw:
                byte_start = byte_end
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                byte_start = byte_end
                continue

            step_index = obj.get("step_index")
            step_key = step_index if step_index is not None else f"line:{line_no}"
            raw_key = f"agy:{session_id}:step:{step_key}"
            ts = parse_timestamp(obj.get("created_at"))
            if ts:
                started_at = ts if started_at is None else min(started_at, ts)
                ended_at = ts if ended_at is None else max(ended_at, ts)

            bundle.records.append(
                SourceRecord(
                    raw_record_key=raw_key,
                    raw_record_hash=stable_hash(raw),
                    line_no=line_no,
                    byte_start=byte_start,
                    byte_end=byte_end,
                    ts_raw=ts,
                )
            )
            byte_start = byte_end

            step_type = str(obj.get("type") or "")
            step_status = str(obj.get("status") or "")

            if step_type == "USER_INPUT":
                content = str(obj.get("content") or "")
                text = _unwrap_user_request(content)
                if text:
                    bundle.events.append(
                        EventRow(
                            event_id=stable_id("evt_", run_id, raw_key, "user"),
                            run_id=run_id,
                            seq=len(bundle.events) + 1,
                            ts=ts,
                            kind="user_message",
                            vendor_kind="meta_injected" if is_injected_user_text(text) else "USER_INPUT",
                            role="user",
                            text=text,
                            payload={"source": obj.get("source"), "step_index": step_index},
                            record_key=raw_key,
                        )
                    )
                continue

            if step_type == "PLANNER_RESPONSE":
                model = obj.get("model")
                if isinstance(model, str) and model:
                    model_resolved = model

                thinking = str(obj.get("thinking") or "").strip()
                if thinking:
                    bundle.events.append(
                        EventRow(
                            event_id=stable_id("evt_", run_id, raw_key, "reasoning"),
                            run_id=run_id,
                            seq=len(bundle.events) + 1,
                            ts=ts,
                            kind="reasoning",
                            vendor_kind="thinking",
                            role="assistant",
                            text=thinking,
                            payload=None,
                            record_key=raw_key,
                        )
                    )

                content = str(obj.get("content") or "").strip()
                if content:
                    bundle.events.append(
                        EventRow(
                            event_id=stable_id("evt_", run_id, raw_key, "assistant"),
                            run_id=run_id,
                            seq=len(bundle.events) + 1,
                            ts=ts,
                            kind="assistant_message",
                            vendor_kind="PLANNER_RESPONSE",
                            role="assistant",
                            text=content,
                            payload={"model": model} if model else None,
                            record_key=raw_key,
                        )
                    )

                for call_idx, call in enumerate(obj.get("tool_calls") or []):
                    if not isinstance(call, dict):
                        continue
                    tool_name = str(call.get("name") or "unknown")
                    args = _decode_tool_args(call.get("args"))
                    tool_source, mcp_server = _tool_source_and_mcp(tool_name, args)
                    native_id = f"{step_key}:{call_idx}"
                    tool_call_id = f"agy:{session_id}:{native_id}"
                    tool_calls[tool_call_id] = merge_tool_call(
                        tool_calls.get(tool_call_id),
                        ToolCallRow(
                            tool_call_id=tool_call_id,
                            run_id=run_id,
                            tool_name=tool_name,
                            tool_source=tool_source,
                            mcp_server=mcp_server,
                            ts_start=ts,
                            args=args,
                            status="started",
                            correlation_id=native_id,
                            start_record_key=raw_key,
                        ),
                    )
                    pending_tool_ids.append(tool_call_id)
                    bundle.file_touches.extend(
                        file_touches_from_tool(
                            run_id=run_id,
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            args=args,
                            record_key=raw_key,
                        )
                    )
                    bundle.events.append(
                        EventRow(
                            event_id=stable_id("evt_", run_id, raw_key, call_idx, "tool_call"),
                            run_id=run_id,
                            seq=len(bundle.events) + 1,
                            ts=ts,
                            kind="tool_call",
                            vendor_kind="tool_call",
                            vendor_event_id=native_id,
                            role="assistant",
                            text=tool_name,
                            payload=None,
                            record_key=raw_key,
                            correlation_id=native_id,
                            tool_call_id=tool_call_id,
                        )
                    )

                _emit_usage_event(bundle, obj, run_id, raw_key, ts)
                continue

            if step_type in _TOOL_RESULT_TYPES:
                content = str(obj.get("content") or "")
                err_text = str(obj.get("error") or "")
                text = content or err_text
                is_error = step_status == "ERROR" or bool(err_text) or "Encountered error in" in content
                exit_code = _extract_exit_code(content) if content else None
                if exit_code is not None and exit_code != 0:
                    is_error = True

                tool_call_id = pending_tool_ids.popleft() if pending_tool_ids else None
                if tool_call_id and tool_call_id in tool_calls:
                    prev = tool_calls[tool_call_id]
                    tool_calls[tool_call_id] = merge_tool_call(
                        prev,
                        ToolCallRow(
                            tool_call_id=tool_call_id,
                            run_id=run_id,
                            tool_name=prev.tool_name,
                            ts_end=ts,
                            status="error" if is_error else "success",
                            exit_code=exit_code,
                            end_record_key=raw_key,
                        ),
                    )
                bundle.events.append(
                    EventRow(
                        event_id=stable_id("evt_", run_id, raw_key, "tool_result"),
                        run_id=run_id,
                        seq=len(bundle.events) + 1,
                        ts=ts,
                        kind="tool_result",
                        vendor_kind=step_type,
                        role="tool",
                        text=text,
                        payload=None if text else {"status": step_status, "type": step_type},
                        record_key=raw_key,
                        tool_call_id=tool_call_id,
                    )
                )
                if is_error:
                    bundle.events.append(
                        EventRow(
                            event_id=stable_id("evt_", run_id, raw_key, "error"),
                            run_id=run_id,
                            seq=len(bundle.events) + 1,
                            ts=ts,
                            kind="error",
                            vendor_kind=f"{step_type}_error",
                            role="tool",
                            text=err_text or text,
                            payload=None,
                            record_key=raw_key,
                            tool_call_id=tool_call_id,
                        )
                    )
                continue

            if step_type == "ERROR_MESSAGE":
                err_text = str(obj.get("error") or obj.get("content") or "").strip()
                bundle.events.append(
                    EventRow(
                        event_id=stable_id("evt_", run_id, raw_key, "error"),
                        run_id=run_id,
                        seq=len(bundle.events) + 1,
                        ts=ts,
                        kind="error",
                        vendor_kind="ERROR_MESSAGE",
                        role="system",
                        text=err_text,
                        payload=None,
                        record_key=raw_key,
                    )
                )
                continue

            if step_type == "CHECKPOINT":
                bundle.events.append(
                    EventRow(
                        event_id=stable_id("evt_", run_id, raw_key, "checkpoint"),
                        run_id=run_id,
                        seq=len(bundle.events) + 1,
                        ts=ts,
                        kind="status_update",
                        vendor_kind="CHECKPOINT",
                        role="system",
                        text=str(obj.get("content") or "")[:400],
                        payload=None,
                        record_key=raw_key,
                    )
                )
                _emit_usage_event(bundle, obj, run_id, raw_key, ts)
                continue

            if step_type == "SYSTEM_MESSAGE":
                content = str(obj.get("content") or "")
                # Skip repetitive harness work-efficiently nudges; keep initial subagent
                # instructions and substantive system messages.
                if "Reminder: work efficiently." in content and step_index != 0:
                    continue
                if content.strip():
                    bundle.events.append(
                        EventRow(
                            event_id=stable_id("evt_", run_id, raw_key, "system"),
                            run_id=run_id,
                            seq=len(bundle.events) + 1,
                            ts=ts,
                            kind="status_update",
                            vendor_kind="SYSTEM_MESSAGE",
                            role="system",
                            text=content.strip(),
                            payload=None,
                            record_key=raw_key,
                        )
                    )

    if started_at is None:
        mtime = _file_mtime(path)
        started_at = mtime
        ended_at = mtime

    role = session_role(
        path,
        session_id,
        summary=summary,
        has_summary_store=summary_store is not None,
        history_ids=history_ids,
    )
    session = SessionRow(
        vendor="agy",
        client=CLIENT,
        vendor_session_id=session_id,
        project_root=project_root,
        project_slug=project_slug,
        role=role,
    )
    bundle.sessions.append(session)

    mcp_servers = sorted({row.mcp_server for row in tool_calls.values() if row.mcp_server})
    status = "error" if any(event.kind == "error" for event in bundle.events) else "completed"

    bundle.runs.append(
        RunRow(
            run_id=run_id,
            session_lookup_key=session.lookup_key,
            vendor="agy",
            client=CLIENT,
            transport="cli",
            protocol="transcript_jsonl",
            provider_name="google",
            cwd=project_root,
            started_at=started_at,
            ended_at=ended_at,
            status=status,
            model_resolved=model_resolved,
            mcp_set_hash=stable_hash(mcp_servers),
            completeness="full",
        )
    )
    bundle.run_configs.append(
        RunConfigRow(
            run_id=run_id,
            tools=sorted({str(row.tool_name) for row in tool_calls.values()}),
            mcp_servers=mcp_servers,
            metadata={
                "source_kind": source.source_kind,
                "title": summary.get("title") if summary else None,
                "agent_name": summary.get("agent_name") if summary else None,
                "parent_conversation_id": summary.get("parent_conversation_id") if summary else None,
                "nesting_depth": summary.get("nesting_depth") if summary else 0,
            },
        )
    )

    # Order-independent parent<->subagent edges (same pattern as claude.py).
    parent_id = summary.get("parent_conversation_id") if summary else None
    if parent_id:
        bundle.run_edges.append(
            RunEdgeRow(
                src_run_id=f"agy:{parent_id}",
                dst_run_id=run_id,
                edge_type="spawned_by",
                inference_method="agy_conversation_summary",
                confidence=1.0,
            )
        )
    if children_by_parent and session_id in children_by_parent:
        for child_id in sorted(children_by_parent[session_id]):
            bundle.run_edges.append(
                RunEdgeRow(
                    src_run_id=run_id,
                    dst_run_id=f"agy:{child_id}",
                    edge_type="spawned_by",
                    inference_method="agy_conversation_summary",
                    confidence=1.0,
                )
            )

    bundle.tool_calls.extend(tool_calls.values())
    for index, event in enumerate(bundle.events, 1):
        event.seq = index
    return bundle


def _emit_usage_event(
    bundle: ParsedSource,
    obj: dict[str, Any],
    run_id: str,
    raw_key: str,
    ts: str | None,
) -> None:
    usage: dict[str, int] = {}
    for key in ("input_tokens", "cache_read_tokens", "output_tokens"):
        val = obj.get(key)
        if isinstance(val, int):
            usage[key] = val
    if len(usage) < 2:
        return
    bundle.events.append(
        EventRow(
            event_id=stable_id("evt_", run_id, raw_key, "tokens"),
            run_id=run_id,
            seq=len(bundle.events) + 1,
            ts=ts,
            kind="token_usage",
            vendor_kind="usage",
            role="system",
            text=json.dumps(usage, sort_keys=True),
            payload={"usage": usage},
            record_key=raw_key,
        )
    )
