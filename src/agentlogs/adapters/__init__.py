"""Vendor-specific parsers for session transcripts.

Each adapter module exports:
  - PARSER_NAME, PARSER_VERSION
  - parser_identity() -> (name, version)
  - discover_sources(root: Path | None) -> list[DiscoveredSource]
  - parse_source(source: DiscoveredSource) -> ParsedSource
"""

from __future__ import annotations

from . import agy, claude, codex, cursor, gemini, kimi

ADAPTERS = {
    "agy": agy,
    "claude": claude,
    "codex": codex,
    "cursor": cursor,
    "gemini": gemini,
    "kimi": kimi,
}

__all__ = ["ADAPTERS", "agy", "claude", "codex", "cursor", "gemini", "kimi"]
