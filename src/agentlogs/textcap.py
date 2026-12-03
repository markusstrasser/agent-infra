"""Single definition of the stored-text caps.

Two functions:

- cap_event_text, which ingest and the compact backfill both call, caps
  injected context (below): head 4 KB + tail 3 KB. Tool output is stored
  verbatim in the live store.
- cap_history_text, which the history merge (history.py) calls, also caps
  tool output (kind tool_result) to head 1 KB + tail 1 KB. Sessions past the
  live window keep their full tool output only in the raw JSONL on 2TBPNY.

Tool output was capped in the live store too on 2026-12-01 (2.4 GB of 3.3 GB
of event text). The operator lifted that on 2026-12-02: the middle of an old
tool output is where an agent finds a renamed column or a path it saw once,
and search over the uncompressed log is what the store is for (hatchery.build
"The bitter lesson for agent memory", 2026-12-02). The live window holds
about 2.4 GB more for it.

The rest of this note is about injected context.

Codex/llmx dispatches paste entire files into the prompt (`llmx -f doc.md …`),
and the codex adapter stored each prompt verbatim as event `text`. Measured
2026-07-14: 53,771 `message` rows averaging 50KB = 2.6GB — a third copy of
files that already exist on disk AND in the raw JSONL (archived to
/Volumes/2TBPNY, which stays source of truth per the state-externalization
lens). Genuine typed `user` text across the same DB is 39MB.

We keep the HEAD (system prompt / leading file) and the TAIL — llmx passes the
real instruction as the trailing positional arg, so the tail is the part a
forensic read actually wants — and elide the middle.

INGEST AND BACKFILL MUST CAP IDENTICALLY. If they diverged, a backfilled row
would differ from a freshly-ingested one and the same prompt would render two
ways depending on when it was indexed. Hence one definition, two loaders
(epistemic principle: a shared invariant has ONE definition; consumers load it,
never re-state it).

Reversible: re-index from the raw JSONL restores full text.
"""
from __future__ import annotations

HEAD_CHARS = 4096
TAIL_CHARS = 3072

# WHAT MAY BE CAPPED: only INJECTED CONTEXT — developer messages and user-role
# harness envelopes explicitly labeled meta_injected. Assistant messages are
# the model's own OUTPUT, the work product agentlogs exists to search, and are
# never capped: they are 5,442 over-cap rows worth 266MB against 3,101MB for the
# injected kinds (2026-07-14), so exempting them costs 8% of the reclaim and
# keeps 100% of the authored content.
#
# Genuine operator messages are never capped. Codex historically conflated its
# injected startup envelope with role=user; authorship.py now labels that
# envelope before this policy is applied.
CAPPED_ROLES = frozenset({"developer"})
CAPPED_KINDS = frozenset({"developer_message"})
CAPPED_VENDOR_KINDS = frozenset({"meta_injected"})

# Stable substring in the elision marker. Idempotency comes from the length
# guard in cap_text (a capped row is shorter than its threshold), so a tool
# output that quotes this phrase is still capped.
SENTINEL = "elided by agentlogs text cap"

# Rows at or below this stay verbatim. Head+tail+marker, so capping never
# *grows* a row, and a capped row (marker < 128 chars) is never a candidate
# again.
CAP_CHARS = HEAD_CHARS + TAIL_CHARS + 128

TOOL_OUTPUT_KINDS = frozenset({"tool_result"})
TOOL_HEAD_CHARS = 1024
TOOL_TAIL_CHARS = 1024
TOOL_CAP_CHARS = TOOL_HEAD_CHARS + TOOL_TAIL_CHARS + 128


def cap_text(text: str | None, head: int = HEAD_CHARS, tail: int = TAIL_CHARS) -> str | None:
    """Cap a row to head + marker + tail. Idempotent."""
    if not text or len(text) <= head + tail + 128:
        return text
    elided = len(text) - head - tail
    return (
        f"{text[:head]}"
        f"\n\n[… {elided:,} chars {SENTINEL}; full text in raw JSONL …]\n\n"
        f"{text[-tail:]}"
    )


def cap_event_text(kind: str | None, vendor_kind: str | None, role: str | None,
                   text: str | None) -> str | None:
    """The text the live store keeps for one event."""
    if kind in CAPPED_KINDS or vendor_kind in CAPPED_VENDOR_KINDS or role in CAPPED_ROLES:
        return cap_text(text)
    return text


def cap_history_text(kind: str | None, vendor_kind: str | None, role: str | None,
                     text: str | None) -> str | None:
    """The text the history store keeps for one event: the live policy plus
    the tool-output cap."""
    if kind in TOOL_OUTPUT_KINDS:
        return cap_text(text, TOOL_HEAD_CHARS, TOOL_TAIL_CHARS)
    return cap_event_text(kind, vendor_kind, role, text)


def _sql_set(values: frozenset[str]) -> str:
    return ", ".join(f"'{v}'" for v in sorted(values))


# Rows cap_event_text would shorten, for the backfill. LENGTH counts
# characters, as len() does.
BACKFILL_WHERE = (
    f"(kind IN ({_sql_set(CAPPED_KINDS)})"
    f" OR vendor_kind IN ({_sql_set(CAPPED_VENDOR_KINDS)})"
    f" OR role IN ({_sql_set(CAPPED_ROLES)}))"
    f" AND kind NOT IN ({_sql_set(TOOL_OUTPUT_KINDS)}) AND LENGTH(text) > {CAP_CHARS}"
)
