from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from agentlogs.adapters import agy as agy_adapter


def _init_summaries_db(app_dir: Path, rows: list[tuple]) -> None:
    app_dir.mkdir(parents=True, exist_ok=True)
    db_path = app_dir / "conversation_summaries.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            preview TEXT NOT NULL DEFAULT "",
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time DATETIME NOT NULL DEFAULT "",
            workspace_uris TEXT NOT NULL DEFAULT "[]",
            status TEXT NOT NULL DEFAULT "",
            source TEXT NOT NULL DEFAULT "",
            project_id TEXT NOT NULL DEFAULT "",
            agent_name TEXT NOT NULL DEFAULT "",
            parent_conversation_id TEXT NOT NULL DEFAULT "",
            nesting_depth INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.executemany(
        """
        INSERT INTO conversation_summaries (
            conversation_id, title, workspace_uris, agent_name,
            parent_conversation_id, nesting_depth, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()


def _write_transcript(app_dir: Path, cid: str, lines: list[dict]) -> Path:
    path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return path


def test_discover_agy_sources(tmp_path: Path) -> None:
    app_dir = tmp_path / "antigravity-cli"
    cid = "e52d2031-06c2-45cd-bdc5-f95884b95946"
    tpath = _write_transcript(app_dir, cid, [])
    # transcript_full.jsonl and chunks must not be discovered
    (tpath.parent / "transcript_full.jsonl").write_text("{}\n")
    (tpath.parent / "chunks").mkdir()
    (tpath.parent / "chunks" / "0.jsonl").write_text("{}\n")

    sources = agy_adapter.discover_sources(root=app_dir / "brain")
    assert len(sources) == 1
    assert sources[0].vendor == "agy"
    assert sources[0].path == tpath


def test_parse_and_index_agy_operator_dispatch_and_subagent(tmp_path: Path) -> None:
    import agentlogs
    from agentlogs import index as ix

    app_dir = tmp_path / "antigravity-cli"
    op_id = "11111111-1111-1111-1111-111111111111"
    sub_id = "22222222-2222-2222-2222-222222222222"
    disp_id = "33333333-3333-3333-3333-333333333333"

    _init_summaries_db(
        app_dir,
        [
            (op_id, "Check Storage", '["file:///Users/alien/Projects/agent-infra"]', "", "", 0, "CASCADE_RUN_STATUS_IDLE"),
            (sub_id, "", f'["file:///Users/alien/.gemini/antigravity-cli/worktrees/{op_id}/subagent-1"]', "research", op_id, 1, "CASCADE_RUN_STATUS_IDLE"),
            (disp_id, "", '["file:///Volumes/2TBPNY/lane-out","file:///Volumes/2TBPNY/lane-tmp","file:///Volumes/2TBPNY/lanes-g1127/checkouts/sci-stats-rv"]', "", "", 0, "CASCADE_RUN_STATUS_IDLE"),
        ],
    )
    (app_dir / "history.jsonl").write_text(
        json.dumps({"display": "check storage", "conversationId": op_id}) + "\n"
    )

    op_path = _write_transcript(
        app_dir,
        op_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-27T05:00:00Z",
                "content": "<USER_REQUEST>\nCheck 2tbpny cruft\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-27T05:00:05Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 1000,
                "cache_read_tokens": 500,
                "output_tokens": 200,
                "thinking": "Need to read config and run df.",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": '"/Users/alien/Projects/agent-infra/README.md"'}},
                    {"name": "run_command", "args": {"CommandLine": '"df -h"', "WaitMsBeforeAsync": "5000"}},
                    {"name": "call_mcp_tool", "args": {"ServerName": '"exa"', "ToolName": '"web_search_exa"', "Arguments": '{"query":"test"}'}},
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-11-27T05:00:06Z",
                "content": "README contents",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-11-27T05:00:07Z",
                "content": "Command exited with code 0.\n\nCommand output:\n1.8Ti",
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "ERROR",
                "created_at": "2026-11-27T05:00:08Z",
                "content": "Encountered error in tool execution: timeout",
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-27T05:00:10Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 300,
                "cache_read_tokens": 1200,
                "output_tokens": 50,
                "content": "Found 60 GiB of cruft.",
            },
        ],
    )
    sub_path = _write_transcript(
        app_dir,
        sub_id,
        [
            {
                "step_index": 0,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-11-27T05:01:00Z",
                "content": "Subagent task prompt",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-27T05:01:05Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 400,
                "cache_read_tokens": 0,
                "output_tokens": 40,
                "content": "Subagent result",
            },
        ],
    )
    disp_path = _write_transcript(
        app_dir,
        disp_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-27T05:02:00Z",
                "content": "<USER_REQUEST>\n# Review lane sci-stats-rv\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-27T05:02:10Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 500,
                "cache_read_tokens": 0,
                "output_tokens": 60,
                "content": "CLEAN",
            },
        ],
    )

    db = agentlogs.connect(tmp_path / "agy.db")
    # Import subagent BEFORE parent to verify order-independent edge creation.
    stats = ix.index_vendor(db, "agy", source_paths=[sub_path, op_path, disp_path])
    assert stats.sources_imported == 3
    assert stats.sources_failed == 0

    sessions = {
        r["vendor_session_id"]: dict(r)
        for r in db.execute(
            "SELECT vendor_session_id, vendor, client, project_slug, project_root, session_role, model, first_message FROM sessions"
        ).fetchall()
    }
    assert sessions[op_id]["vendor"] == "agy"
    assert sessions[op_id]["client"] == "antigravity-cli"
    assert sessions[op_id]["project_slug"] == "agent-infra"
    assert sessions[op_id]["session_role"] == "operator"
    assert sessions[op_id]["model"] == "gemini-4-neon-xhigh"
    assert sessions[op_id]["first_message"] == "Check 2tbpny cruft"

    # Subagent in worktree inherits parent workspace slug and gets subagent role.
    assert sessions[sub_id]["project_slug"] == "agent-infra"
    assert sessions[sub_id]["session_role"] == "subagent"

    # Headless lane dispatch skips aux lane-out/lane-tmp URIs and gets dispatch role.
    assert sessions[disp_id]["project_slug"] == "sci-stats-rv"
    assert sessions[disp_id]["session_role"] == "dispatch"

    # Token aggregation: per-call deltas summed, cache_read_tokens mapped to cached_tokens.
    run = db.execute(
        "SELECT input_tokens, cached_tokens, output_tokens FROM runs WHERE run_id = ?",
        (f"agy:{op_id}",),
    ).fetchone()
    assert (run["input_tokens"], run["cached_tokens"], run["output_tokens"]) == (1300, 1700, 250)

    # Tool calls decoded cleanly, exit_code parsed, MCP server resolved, file touch extracted.
    tcs = {
        r["tool_name"]: dict(r)
        for r in db.execute(
            "SELECT tool_name, tool_source, mcp_server, args_json, status, exit_code FROM tool_calls WHERE run_id = ?",
            (f"agy:{op_id}",),
        ).fetchall()
    }
    assert json.loads(tcs["read_file"]["args_json"]) == {"Path": "/Users/alien/Projects/agent-infra/README.md"}
    assert tcs["run_command"]["exit_code"] == 0
    assert tcs["run_command"]["status"] == "success"
    assert tcs["call_mcp_tool"]["tool_source"] == "mcp"
    assert tcs["call_mcp_tool"]["mcp_server"] == "exa"
    assert tcs["call_mcp_tool"]["status"] == "error"

    touches = [
        (r["path"], r["op"])
        for r in db.execute("SELECT path, op FROM file_touches WHERE run_id = ?", (f"agy:{op_id}",)).fetchall()
    ]
    assert ("/Users/alien/Projects/agent-infra/README.md", "read") in touches

    # Order-independent parent -> child edge recorded.
    edge = db.execute(
        "SELECT src_run_id, dst_run_id, edge_type FROM run_edges WHERE src_run_id = ? AND dst_run_id = ?",
        (f"agy:{op_id}", f"agy:{sub_id}"),
    ).fetchone()
    assert edge is not None
    assert edge["edge_type"] == "spawned_by"
    db.close()
