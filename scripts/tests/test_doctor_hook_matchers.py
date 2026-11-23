"""doctor hook-matchers: a bare MCP server prefix in an exact-name matcher matches no tool."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import doctor


def test_bare_prefix_in_exact_name_matcher_is_dead() -> None:
    assert doctor.dead_mcp_matcher_entries("mcp__exa|mcp__brave-search|WebSearch") == ["mcp__exa", "mcp__brave-search"]


def test_regex_and_full_tool_names_are_live() -> None:
    assert doctor.dead_mcp_matcher_entries("mcp__exa__.*|mcp__claude_ai_Exa__.*|WebSearch") == []
    assert doctor.dead_mcp_matcher_entries("mcp__claude_ai_Exa__web_search_exa|mcp__fmp__get_quote|Write|Edit") == []
    assert doctor.dead_mcp_matcher_entries("") == []


def test_check_names_the_file_event_and_entry(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "mcp__duckdb|Bash", "hooks": []}]}}))
    (check,) = doctor.check_hook_matchers([settings])
    assert check.status == "fail" and "PreToolUse: mcp__duckdb" in check.message
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "mcp__duckdb__.*|Bash", "hooks": []}]}}))
    (check,) = doctor.check_hook_matchers([settings])
    assert check.status == "pass"


def test_live_settings_are_clean() -> None:
    (check,) = doctor.check_hook_matchers()
    assert check.status == "pass", check.message
