"""Claude tool-result status comes from the structured is_error flag.

Until 2026-12-01 the adapter called a result an error when its text contained
"error" anywhere, and wrote the whole text again as an `error` event. In a raw
JSONL check, 146 of 153 such rows were successes (file reads, diffs). That
inflated tool_failure_rate_by_tool, top_error_classes_by_vendor and the DB.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agentlogs.adapters import claude as claude_adapter  # noqa: E402
from agentlogs.adapters.common import DiscoveredSource  # noqa: E402

SID = "5f1a33fc-0000-4000-8000-000000000001"
TS = "2026-12-01T12:00:00.000Z"


def _tool_use(tool_id: str) -> dict:
    return {"type": "assistant", "uuid": f"a-{tool_id}", "timestamp": TS, "sessionId": SID,
            "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [
                {"type": "tool_use", "id": tool_id, "name": "Read", "input": {"file_path": "/x.rs"}}]}}


def _tool_result(tool_id: str, text: str, is_error: bool | None) -> dict:
    item = {"type": "tool_result", "tool_use_id": tool_id, "content": text}
    if is_error is not None:
        item["is_error"] = is_error
    return {"type": "user", "uuid": f"u-{tool_id}", "timestamp": TS, "sessionId": SID,
            "message": {"role": "user", "content": [item]},
            "toolUseResult": {"type": "text", "file": {"filePath": "/x.rs", "content": text}}}


def _parse(tmp_path: Path, records: list[dict]):
    path = tmp_path / f"{SID}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records))
    return claude_adapter.parse_source(
        DiscoveredSource(vendor="claude", source_kind="transcript_jsonl", path=path))


def test_success_mentioning_error_is_success(tmp_path: Path) -> None:
    text = "1\tfn handle_error(e: Error) -> Result<(), Error> {"
    bundle = _parse(tmp_path, [_tool_use("t1"), _tool_result("t1", text, None),
                               _tool_use("t2"), _tool_result("t2", text, False)])
    status = {tc.tool_call_id: tc.status for tc in bundle.tool_calls}
    assert status == {"claude:t1": "success", "claude:t2": "success"}
    assert not [e for e in bundle.events if e.kind == "error"]


def test_is_error_result_is_error(tmp_path: Path) -> None:
    bundle = _parse(tmp_path, [_tool_use("t3"), _tool_result("t3", "File does not exist.", True)])
    assert {tc.tool_call_id: tc.status for tc in bundle.tool_calls} == {"claude:t3": "error"}
    errors = [e for e in bundle.events if e.kind == "error"]
    assert [e.vendor_kind for e in errors] == ["tool_result_error"]
