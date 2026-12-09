---
title: Context Budget Principles
date: 2026-04-05
paths:
  - ".claude/**"
  - "**/CLAUDE.md"
  - "**/AGENTS.md"
  - "memory/**"
  - "docs/context-budget-baselines.md"
  - "scripts/context-budget.py"
---

# Context Budget Principles

<!-- Gov-ID: rule:context-budget-principles
goal: keep agent-readable files token-efficient
verifier: evals/graders/governance/context_budget.py
blast_radius: local
-->

Markdown organization rules for agent-readable files. Derived from measured data
and the Gloaguen et al. AGENTS.md study (wiki summaries: -0.5-3% success, +20% cost).

## 1. Auto-Load vs Discoverable

| Load behavior | Content type | Examples |
|---------------|-------------|----------|
| Auto-load (no path scope) | Behavioral rules, tool gotchas, conventions | `invariants.md`, `native-patterns.md` |
| Path-scoped | Domain indexes, checklists | `research-index.md`, `doc-format.md` |
| Discoverable (not in rules/) | Research memos, reference data | `research/*.md` |

Never auto-load verbose descriptions of things the agent can inspect directly.

## 2. Layering Convention

| Layer | Contains | Dedup owner |
|-------|----------|-------------|
| Global `CLAUDE.md` | Universal behavioral rules | Human |
| Project `CLAUDE.md` | Domain identity, architecture, constitution | Human |
| Global `rules/` | Operational gotchas (env, routing, git) | Human |
| Project `rules/` | Domain-specific indexes, checklists | Agent (governed) |

## 3. Measured Baselines

Dated always-loaded size measurements live in `docs/context-budget-baselines.md`; re-measure with the command there and append. Every subagent spawn pays the always-loaded set — budget new content against it.

Context-rot grounding (Chroma 2025, pre-frontier but mechanism-robust): performance
degrades non-uniformly with input length; topically-close-but-stale text (distractors)
hurts MORE than irrelevant bulk. So prune for staleness first, size second — a wrong
one-liner is worse than a long correct one.
