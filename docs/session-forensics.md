# Session Forensics

<!-- Gov-ID: rule:session-forensics
goal: where session logs and dbs live
verifier: null
blast_radius: local
-->

- Clean-room repro: `claude --safe-mode` (or `CLAUDE_CODE_SAFE_MODE=1`, ≥2.1.169) disables ALL CLAUDE.md/plugins/skills/hooks/MCP — first move for "is the harness causing this?"; pairs with single-variable harness commits
- Codex hook ground truth: `~/.codex/log/hook_shim_invocations.jsonl` (one JSONL line per shim-wrapped hook fire; codex#25875-class no-fire regressions become a grep)
- Chat histories: `~/.claude/projects/-Users-alien-Projects-*/UUID.jsonl`
- Compaction log: `~/.claude/compact-log.jsonl`
- Session receipts: `~/.claude/session-receipts.jsonl`
- agentlogs labels harness-injected user lines at ingest: Claude uses `compact_summary` / `meta_injected` from native flags and `agentlogs.authorship.claude_line_author` (task notifications, peer relays, local-command echoes); Codex and Cursor envelopes match the canonical prefixes in `agentlogs.authorship`. Label-never-drop — forensics sees everything; taste/prior-context miners filter on the label. Raw-JSONL miners load `scripts/common/transcript_text.py` instead of re-implementing the predicate (drift-tested vs the skills-repo copy; its operator predicate loads `agentlogs.authorship` by path)
- "The operator's sessions" = `sessions.session_role = 'operator'` (migration 011; `dispatch` = claude -p / codex exec / cursor-agent -p, `subagent`, NULL = no origin evidence). Never `is_subagent = 0`: that column is gone, and it passed ~2,500 scripted sessions while hiding every operator session that used the Agent tool. Claude Code keeps transcripts 365 days (`cleanupPeriodDays`, since 2026-09-27; it was 30), and the on-demand archive (`just agentlogs-archive`) moves raw files idle >14 days to 2TBPNY, where `agentlogs session-roles --yes --archive-root /Volumes/2TBPNY/agentlogs-archive` reads them. 208 Claude sessions from 2026-08-17..28 lost their transcripts under the old 30-day cleanup and stay NULL (162 more NULL rows are empty sessions). `doctor` warns when new sessions get no role
- Session/run/tool-call DB: `~/.claude/agentlogs.db` (cross-vendor; 5 adapters wired: Claude, Codex, Cursor, Gemini, Kimi — but only Claude+Codex+Cursor have live data; Gemini/Kimi data is pre-21d-retention so it was indexed then pruned, and the import-ledger blocks re-import of those old files — new Gemini/Kimi sessions would index normally)
- **`tool_calls`/`events` in agentlogs.db cover only the prune window** (`agentlogs prune --keep-days`, ~6 weeks observed 2026-10-11); `runs` go back further. Any "has X ever been used" question (command usage, tool adoption) must scan the raw JSONL: `~/.claude/projects`, `~/.codex/sessions` AND `/Volumes/2TBPNY/agentlogs-archive/{claude,codex,cursor}` (~1.3M commands). The 6-week DB window called cloc/htmlq unused; the archive showed real use
- Session/run CLI: `uv run agentlogs recent|search|stats|query <name>` — the live tool
- agentlogs ships inside the agent-infra package (no own dist). The venv's editable install serves it from `src/` through the `.pth`, so edits are live with no reinstall. A `site-packages/agentlogs` copy is a stale shadow: a pyproject `force-include` recreated one on every reinstall until 2026-09-27. `tests/agentlogs/test_import_path.py` and the archive recipe fail on it
- **Embed-once semantic layer** (angle-agnostic; query any NEW angle for free, no per-angle LLM re-read — validated 2026-06-17, `research/2026-06-17-embed-once-validated-recurring-mistakes.md`): `scripts/export_sessions_for_emb.py --out s.jsonl` → `emb embed s.jsonl -o idx/ --chunk` → `emb search idx/ "angle"` (free) / `emb read idx/ "angle" --top-k 200` (cheap LLM-on-hits). For recurring-pattern clustering: embed the signal texts + `emb pairs idx/ --threshold 0.80`. NOTE: bulk LLM passes use subscription/`--flex`, never metered Composer.
- **Turn-level prior context** (answer retrieval, not corpus mining): `scripts/prior-context-index build` exports real user/assistant turns into an atomic cached `emb` generation; `scripts/prior-context-index search "what decision did we make?" --project <slug>` returns session-deduplicated `agentlogs show …` handles. Manual/advisory. The 2026-07-10 rediscovery-control window closed 2026-07-24 with both bands passing (`decisions/2026-07-25-over-caution-ablation-closed.md`), and a hook shadow ran from 2026-08-01 (`decisions/2026-08-01-prior-context-turn-retrieval-shadow.md`) until skills@f0139be removed it on 2026-11-04 (its log had lost its reader; each call leaked a ~3.5 GB child). Not wired into any hook now.
- Run `just hook-telemetry` for current error sources

> NOTE: `runlogs.db` / `runlog.py` / `meta/runlog.md` are **dead** — runlogs.db has been
> 0 bytes since 2026-04 and runlog.py no longer exists; the live store is `agentlogs.db`.
> `reasoning-audit.py`, `ops.py` (+ its `session_store.py`), and `token-baseline.py` were
> deleted 2026-06-13 (no live callers). No live script still reads the dead DB:
> `agent_surface.py` was already repointed to `agentlogs.db` (tool_calls/runs/sessions
> schema) — the old "reads runlogs.db" note was stale.
