# Context Budget — Measured Baselines

Relocated verbatim from `.claude/rules/context-budget-principles.md` §8 on 2026-10-13 (/doctor: dated
snapshots do not need to load every session). Append new measurements here.


2026-07-13 (global-layer re-slim after 6 months of accretion — the global non-scoped set had
crept 23.6K→~68K chars: CLAUDE.md 40.3K, wakeup-cadence 19.4K. Cut CLAUDE.md 40.3K→31.4K
(narratives → decision/memo anchors), wakeup-cadence 19.4K→9.2K, folded
context-budget-orchestration.md into subagent_usage, relocated remote-ssh-ops.md to
genomics+hutter, compressed eval-token-costs. Global non-scoped set 68K→49.4K chars.
Per-repo canary drop: agent-infra 40.3K→34.4K tok · intel 38.7K→32.9K · genomics 37.5K→31.9K ·
phenome 36.2K→30.3K. All 4 still slightly OVER the 30K ceiling — the residual is project
CLAUDE.md (human-owned constitution) + project rules, not the global layer.):

| Component (agent-infra session) | Chars | ≈Tokens |
|---|---|---|
| Global CLAUDE.md + non-scoped global rules | 49.4K | 12.4K |
| Project CLAUDE.md + non-scoped project rules | ~37K | ~9.4K |
| MEMORY.md index | 5.6K | 1.4K |
| **Total always-loaded** | **~92K** | **~34.4K** |

2026-06-13 (post context-rot slim — global CLAUDE.md 8.1K→3.9K tok, vetoed-decisions
11.8K→4.4K chars, MEMORY.md 10.3K→5.6K chars, 3 rules path-scoped, 1 deleted):

| Component (agent-infra session) | Chars | ≈Tokens |
|---|---|---|
| Global CLAUDE.md + non-scoped global rules | 23.6K | 5.9K |
| Project CLAUDE.md + non-scoped project rules | 37.4K | 9.4K |
| MEMORY.md index | 5.6K | 1.4K |
| **Total always-loaded** | **66.6K** | **~16.7K** |

Measure: sum `wc -c` over CLAUDE.md + rules without `paths:` frontmatter + MEMORY.md.
Every subagent spawn pays this too — budget new always-loaded content against it.
Historical (2026-04-05): Agent-Infra 18.7K / Selve 21K / Genomics 32.9K tokens always-loaded.

## 2026-11-23: wider trim, first tranche (`scripts/context-budget.py`, tokens)

| Project | Always loaded before | After | Max loaded after |
|---|---|---|---|
| agent-infra | 18,646 | 18,156 | 28,968 |
| genomics | 25,283 | 24,794 | 49,038 |
| intel | 29,555 | 29,046 | 109,494 |

The whole change is global rules (always, 8 files): 4,643 → 4,153. Dates, prices and measurements moved from `llmx-routing.md` and `wakeup-cadence.md` to `~/.claude/references/*-evidence.md`. Dead tool names and one expired plan pointer were fixed in intel, genomics and agent-infra at no measurable size.

What remains is mostly judgment content, which this tranche did not touch: intel's path-scoped rules are 78K tokens across 40 files, and its always-loaded set carries a 6.3K CLAUDE.md, 4.8K of overviews and 2.8K of `stance-stability.md`; genomics always loads a 4.5K veto index and a 4.5K MEMORY.md.

## 2026-11-23: second tranche, agent scaffolding only (tokens)

Scope set by the operator: agent and coding scaffolding older than three months or unused; domain rules and skills are out of scope (a skill unused because its project was idle is no evidence against it).

| Project | Always loaded | Max loaded before | After |
|---|---|---|---|
| agent-infra | 18,208 | 28,968 | 29,020 |
| genomics | 24,794 | 49,038 | 49,038 |
| intel | 29,083 | 109,494 | 105,744 |

Always-loaded did not move; this tranche cut per-call and on-edit cost instead.

- `worktree-cd-guard` note: once per session and target, then every 30 minutes (skills@93e92cc). It was sent 25,059 times in 90 days (`~/.claude/hook-triggers.jsonl`), about 60 tokens each, to sessions that prefix every command with the same `cd`. The subshell rewrite still happens on every call.
- intel `llm-discipline-audit.md` 19,825 → 7,004 bytes and `subagent-skeleton-first.md` 10,419 → 8,181 bytes; the audit log and incident history moved verbatim to intel `docs/rules/_registry/` (intel@c68dbd39).
- Unregistered tool names (Brave, paper-search, parallel) left hook lists, matchers and seven skills; three hook scripts nothing wired were deleted.

Instrument notes for the next pass. The transcript scan for hook attachments does not measure hook use: it showed 3 runs for the prompt clock that fires on every prompt, because dispatcher-run and silent hooks never appear under their own filename. `hook-triggers.jsonl` (2026-03-03 on) covers only hooks that log to it, 50 of 160 files, under labels that are not filenames. Recent blocks or rewrites mean the model still makes the mistake, so the hook stays whatever its age.

Correction, same day: `hook-triggers.jsonl` rows before 2026-11-23 17:15 +0800 include hook-test fixtures (skills@6b72fc2 redirected the suite's log). `archive-guard` shows 22 blocks since 2026-10-21 and is wired nowhere; every row is the test command `git mv research/memo.md archive/memo.md`. Weekly counts that are multiples of a small fixed number (6, 12, 18, 24 for the protected-data guards) are suite runs, so the decay report's RISING and DECAYED labels on those guards say nothing about agent behaviour before that date. The `worktree-cd-guard` change was checked live: two identical calls in one session logged `rewrite` with a note, then `rewrite-quiet`.

Correction, same day, to skills@14e25c9's message ("448 of 459 dup-read fires" were the removed second-read warning): that split was never measured. 448 is all dup-read warns in the week, removed tier and kept 3x tier together. In Claude transcripts modified in the last 7 days, 25 of 32 dup-read advisories were the removed tier, 6 the 3x warning and 1 the block (scratchpad `dupread_split.py`). The log's 453 warns are real fires, not fixtures, and most are repeated reads of bgrun `.done` marker files (115, 99, 44, 44, 44, 41 on six markers); those sessions' transcripts are not under `~/.claude/projects`, so their tier is unknown.
