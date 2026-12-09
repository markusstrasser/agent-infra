---
paths:
  - "research/**"
  - "decisions/**"
---

<!-- Gov-ID: rule:checkable-claims-carry-probes
goal: stop "breaking/blocked/unavailable" verdicts about CHECKABLE facts from being trusted second-hand and blocking real work
verifier: null
blast_radius: local
-->

# Checkable claims carry their probe

When an audit, research memo, or decision asserts a **checkable** fact — an API
surface exists/changed/was removed, a version "breaks", a file/flag/tool is
present/absent, a join field exists — include the **probe that measures it** inline
(the command + its output), not just the verdict.

A downstream consumer must **re-run the probe before acting on a "skip"/"blocked"
verdict**, and treat "breaking if used" as *scope the break* (probe the actual delta),
never *don't touch*.

**Why:** a checkable claim is the cheapest thing to verify and the most expensive to
get wrong second-hand. Distinct from semantic claims (judgment, taste) — those can't
be probed and this rule doesn't apply to them.

Dated evidence: `docs/checkable-claims-evidence.md`.
