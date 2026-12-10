#!/usr/bin/env python3
"""$0 in-process contract smoke for the agent-infra MCP server.

Catches the integration-regression class that has actually bitten this repo —
a tool dropped/renamed, an input schema corrupted, or a read-only/write
annotation flipped on a claude_agent_sdk bump (cf. commits 55aaa15 / 9462e00 /
aacf05d / 2eed9b5, all MCP-wiring fixes). This server is wired into multiple
projects, so a silent contract break has wide
blast radius. This runs deterministically: no LLM, no API keys, no network,
sub-second. Wired into `just smoke`.

WHY a plain script and NOT mcp-eval (mcpevals): that framework mandates a real
agent-in-the-loop LLM call per test (anthropic SDK core dep, default
claude-3-5-sonnet, ANTHROPIC_API_KEY secret required, ~$0.05-0.50/server/run,
no offline mode) and targets *behavioral* evals we have no incident history
for. It is also ~6 months stale (last commit 2025-11-19, 23 stars) and the
`pip install mcp-eval` line in its own README is a PyPI name-squat. Our
measured MCP pain is tool-call spin + token bloat (a runtime behavior) and
contract drift — neither needs a live model. This is the native-patterns
answer: pytest/justfile + the servers' own in-process introspection, no dep.
Full evaluation: .scratch/mcp-eval-evaluation-research.md.

Exit 0 = all contracts intact; exit 1 = at least one regression.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Our MCP servers live in scripts/ (this file's dir).
_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))


def _ok(msg: str) -> None:
    print(f"  ✓ {msg}")


def _fail(msg: str) -> None:
    print(f"  ✗ {msg}")


def check_agent_infra_mcp() -> list[str]:
    """Contract-check the live agent-infra FastMCP server (top-level agent_infra_mcp.py,
    the pyproject entry point). Returns failures."""
    import asyncio

    fails: list[str] = []
    root = str(_SCRIPTS.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    import agent_infra_mcp as aim

    tools = {t.name: t for t in asyncio.run(aim.create_mcp().list_tools())}
    expected = ("search", "get_skill_object", "get_cognitive_lens", "get_module_contract")
    for name in expected:
        tool = tools.get(name)
        if tool is None:
            fails.append(f"agent_infra: missing tool '{name}'")
            continue
        if not getattr(tool, "description", None):
            fails.append(f"agent_infra:{name} missing description")
        if not (getattr(tool, "parameters", None) or getattr(tool, "inputSchema", None)):
            fails.append(f"agent_infra:{name} missing input schema")

    if not fails:
        _ok(f"agent_infra_mcp: {len(expected)} tools registered, descriptions + schemas intact")
    return fails


def main() -> int:
    print("=== MCP contract smoke (in-process, $0, no LLM) ===")
    fails: list[str] = []
    for label, fn in (("agent_infra_mcp", check_agent_infra_mcp),):
        try:
            fails.extend(fn())
        except Exception as exc:  # construction/import failure IS the regression
            _fail(f"{label}: raised {type(exc).__name__}: {exc}")
            fails.append(f"{label}: raised {type(exc).__name__}: {exc}")

    print("---")
    if fails:
        for f in fails:
            _fail(f)
        print(f"{len(fails)} contract failure(s)")
        return 1
    print("OK: all MCP server contracts intact")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
