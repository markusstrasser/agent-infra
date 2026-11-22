# Meta — Agent infrastructure tooling
#
# Usage: just --list

# ── Orientation ────────────────────────────────────────────────────

# Live system map: repos · loops · hooks · MCP · skills · doc freshness
# (--json machine-readable · --drift only the docs-vs-reality check)
[group('orientation')]
orient *args:
    uv run python3 scripts/orient.py {{args}}

# Typed system inventory (@system tags · launchd)
[group('orientation')]
system-inventory *args:
    uv run python3 scripts/system_inventory.py {{args}}

# Regenerate architecture.mmd from architecture.template.mmd + live inventory
[group('orientation')]
render-architecture:
    uv run python3 scripts/system_inventory.py --write

# RSI-lifecycle neighborhood of a node (decision id, research stem, or prediction id):
# traversable lifecycle edges (supersedes/branches_from/depends_on…) PLUS weak
# non-traversable relates_to + provenance, for a node. Agentlogs-native: rebuilds
# the rederivable lifecycle_edges table, then runs the lifecycle_neighbors named
# query. `just graph <id>`. Counts alone: `uv run agentlogs lifecycle-reindex`.
[group('orientation')]
graph id:
    uv run agentlogs lifecycle-reindex >/dev/null && uv run agentlogs query lifecycle_neighbors --param node={{id}}

# ── Dashboard ──────────────────────────────────────────────────────

# Live Claude sessions: state · cost · ctx% · armed /loop · last tool
[group('dashboard')]
fleet:
    bash scripts/fleet.sh

# Session cost/activity dashboard (default: last 7 days)
[group('dashboard')]
dashboard *args:
    uv run python3 scripts/dashboard.py {{args}}

# Code line → session/model that authored it (e.g. just who src/agentlogs/db.py:25-40)
[group('dashboard')]
who file *args:
    uv run agentlogs who {{file}} {{args}}

# Session → the code it produced (e.g. just whence <session_uuid>)
[group('dashboard')]
whence session *args:
    uv run agentlogs whence {{session}} {{args}}

# Dashboard for last N days
[group('dashboard')]
dashboard-days days:
    uv run python3 scripts/dashboard.py --days {{days}}

# Normalize Codex/OpenAI run receipts
[group('dashboard')]
agent-receipts *args:
    uv run python3 scripts/agent_receipts.py {{args}}

# Auto-loaded context token budget (current project or --compare all)
[group('dashboard')]
context-budget *args:
    uv run python3 scripts/context-budget.py {{args}}

# Harness cost meter — tokens/$ by vendor (observe) or live probe (cursor/llmx/pi)
# Falsifies Databricks/Pi "harness ≫ model" on our workloads. See research/2026-07-09-databricks-pi-harness.md
[group('dashboard')]
harness-cost-meter *args:
    uv run python3 scripts/harness_cost_meter.py {{args}}

# Skills index description budget (Codex ~8k char ceiling; loaded mount sets)
[group('dashboard')]
skills-budget *args:
    uv run python3 scripts/skills_budget.py {{args}}

# Sync ~/.claude/skills → ~/.agents/skills + ~/.codex/skills
[group('health')]
sync-agent-skills *args:
    uv run python3 scripts/sync_agent_skills.py {{args}}

# Four-surface governance dedup before minting rules/skills
[group('health')]
dedup-surfaces *args:
    uv run python3 scripts/dedup_surfaces.py {{args}}

# Stale agent worktrees — git never removes these on merge; claude --worktree leaks ~1G/wt
# audit: `just worktree-gc` · reclaim stale: `just worktree-gc apply --all-projects`
# unmerged trees (ahead>0) are SKIPPED by default; `--include-unmerged` drops dir only, keeps branch
[group('health')]
worktree-gc *args:
    uv run python3 scripts/worktree_gc.py {{args}}

# Validate .model-review/dispatch.json closeout partition
[group('health')]
lint-closeout-dispatch *args:
    uv run python3 scripts/lint_closeout_dispatch.py {{args}}

# Plan-close shadow log report (promotion readiness)
[group('dashboard')]
plan-close-report *args:
    uv run python3 scripts/plan_close_report.py {{args}}

# ── Hetzner fleet (cross-project idle-spend control) ───────────────

# List NON-hutter Hetzner boxes idling on the shared account + est. €
[group('hetzner')]
hetzner-idle:
    bash scripts/hetzner-idle-watch.sh

# Teardown ONE non-hutter box (snapshot-then-delete). DRY-RUN unless BUDGET_APPROVED=1.
[group('hetzner')]
hetzner-reap name *args:
    bash scripts/hetzner-reap.sh {{name}} {{args}}

# ── Health ─────────────────────────────────────────────────────────

# Fast smoke test (<1m) — indexes, frontmatter, views
[group('health')]
smoke:
    #!/usr/bin/env bash
    # Every gate runs; failures are collected and summarized at the end so one red
    # cannot hide the sections after it. 2026-09-02: four pre-existing reds surfaced
    # one per run (codex parity → codex hook compat → input-contract lint → MCP
    # startup) because `set -e` aborted the recipe at the first non-zero exit.
    set -uo pipefail
    nfail=0; failed_names=""
    gate() { local name="$1"; shift; local t0=$SECONDS rc=0; "$@" || rc=$?; echo "  ⏱ $name $((SECONDS-t0))s"; [ $rc -eq 0 ] && return 0; nfail=$((nfail+1)); failed_names="$failed_names · $name"; echo "✗ gate failed: $name"; return 1; }
    echo "=== Index check (informational) ==="
    uv run python3 scripts/generate-indexes.py --check 2>&1 | tail -5 || true
    echo "=== Governance index currency (regen from canonical if stale) ==="
    uv run python3 scripts/build_governance_index.py --check 2>&1 | tail -2 \
      && echo "OK: governance-index current" \
      || echo "STALE: run \`just governance-index\` (a canonical source changed)"
    echo "=== Research index frontmatter ==="
    gate "research-index frontmatter" bash -c 'head -1 .claude/rules/research-index.md | grep -q "^---$"' && echo "OK: frontmatter intact"
    echo "=== Routing-doc reference closure (advisory) ==="
    uv run python3 scripts/skill_reference_validator.py --repo agent-infra 2>&1 | grep -E 'dangling|missing absolute|closure OK' || true
    echo "=== agentlogs DB ==="
    gate "agentlogs sessions" bash -c 'sqlite3 -cmd ".timeout 15000" "$HOME/.claude/agentlogs.db" "SELECT COUNT(*) FROM sessions" > /dev/null 2>&1' && echo "OK: agentlogs readable"
    echo "=== Doc-vs-reality drift (advisory: live launchd jobs vs CLAUDE.md) ==="
    uv run python3 scripts/orient.py --drift 2>&1 | tail -2 || true
    echo "=== MCP server contracts (in-process, \$0, no LLM) ==="
    gate "mcp contracts" uv run python3 scripts/mcp_contract_smoke.py
    echo "=== Skill routing locked evals ==="
    gate "skill-routing cases" uv run python3 scripts/skill-routing.py --cases schemas/skill-routing-cases.json
    gate "skill-routing locked eval" uv run python3 experiments/skill-routing/eval.py --locked
    echo "=== Codex parity (.codex/ + .agents/skills mirror Claude assets) ==="
    gate "codex parity" bash -o pipefail -c 'uv run --no-project python3 scripts/codex_parity_sync.py --check 2>&1 | tail -6'
    echo "=== Skills vendor sync (~/.agents/skills mirror) ==="
    uv run python3 scripts/sync_agent_skills.py --check 2>&1 | tail -4 || true
    echo "=== Skills index budget (advisory until trim) ==="
    uv run python3 scripts/skills_budget.py 2>&1 | tail -6 || true
    echo "=== Claude hook smoke (silently-dead hook gate) ==="
    gate "hooks smoke" uv run --no-project python3 scripts/hooks_smoke.py --timeout 8
    echo "=== Codex hook compatibility ==="
    gate "codex hook compat" uv run --no-project python3 scripts/codex_hook_compat.py --timeout 8
    echo "=== Hook input contract (stdin/.tool_input — all surfaces) ==="
    gate "hook input contract" uv run --no-project python3 "$HOME/Projects/skills/hooks/lint_hook_input_contract.py" --surfaces
    echo "=== Codex project MCP startup ==="
    gate "codex mcp startup" uv run --no-project python3 scripts/codex_mcp_smoke.py
    echo "=== smoke summary ==="
    if [ "$nfail" -gt 0 ]; then echo "✗ $nfail gate(s) failed:${failed_names}"; exit 1; fi
    echo "✓ all smoke gates passed"

# Mirror per-repo .claude/ assets (MCP, hooks, skills) into Codex's .codex/ layers
[group('health')]
codex-parity *args:
    uv run --no-project python3 scripts/codex_parity_sync.py {{args}}

# Smoke every registered Claude hook (global + per-repo) with canned event JSON —
# catches silently-dead hooks (SyntaxError behind fail-open traps, missing files, bad JSON)
[group('health')]
hooks-smoke *args:
    uv run --no-project python3 scripts/hooks_smoke.py {{args}}

# Smoke generated Codex hook mirrors for JSON stdout and benign-input exit codes
[group('health')]
codex-hook-compat *args:
    uv run --no-project python3 scripts/codex_hook_compat.py {{args}}

# Smoke project-scoped Codex stdio MCP deltas for startup + tools/list
[group('health')]
codex-mcp-smoke *args:
    uv run --no-project python3 scripts/codex_mcp_smoke.py {{args}}

# Check all research MCP servers respond (<10s)
[group('health')]
mcp-health:
    #!/usr/bin/env bash
    # `claude mcp call` no longer exists (verified 2026-09-01: `claude mcp` has add/get/list/…),
    # so the old per-tool probes printed 5/5 FAIL while every server was healthy — a
    # false-alarm instrument. `claude mcp list` health-checks each configured server.
    # ANTHROPIC_API_KEY is unset for the call: with it set, claude.ai connectors are
    # disabled by API-key precedence and would read as missing.
    set -uo pipefail
    echo "=== MCP server health (claude mcp list) ==="
    out="$(env -u ANTHROPIC_API_KEY timeout 90 claude mcp list 2>&1 | sed -E 's/([?&][A-Za-z]*[Kk]ey=)[^&[:space:]]+/\1***/g')" || true
    printf '%s\n' "$out" | grep -E ' - (✔|✘|⊘)' || printf '%s\n' "$out" | tail -5
    conn=$(printf '%s\n' "$out" | grep -c '✔ Connected' || true)
    fail=$(printf '%s\n' "$out" | grep -c '✘' || true)
    echo "---"
    echo "$conn connected, $fail failed"
    [[ $conn -gt 0 && $fail -eq 0 ]]

# Cross-project health check
[group('health')]
doctor:
    uv run python3 scripts/doctor.py

# Neutral cross-repo acceptance gate: product repos do not inspect each other.
[group('health')]
genomics-static-boundary-check *args:
    uv run python3 scripts/genomics_static_boundary_check.py {{ args }}

# Harness eval — Eve `eve eval` analog for hook/skill changes (~43s).
[group('health')]
harness-eval:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "=== harness-eval (hooks + drift + prior-context + orient contracts) ==="
    uv run --no-project python3 scripts/hooks_smoke.py --timeout 8
    uv run python3 scripts/orient.py --drift
    uv run python3 "$HOME/Projects/skills/hooks/test_userprompt_prior_context.py"
    uv run python3 -m pytest scripts/tests/test_orient.py scripts/tests/test_system_inventory.py -q
    uv run python3 -m unittest discover -s "$HOME/Projects/skills/observe/tests" -p 'test_observe_gates.py' -q
    uv run python3 -m pytest "$HOME/Projects/skills/observe/tests/test_extract_transcript.py" -q -o addopts=
    uv run python3 scripts/system_inventory.py --render --check
    uv run python3 scripts/approval_tiers.py
    just stale-pointer-lint
    echo "OK: harness-eval"

# Lint: skills/rules/hooks must not point at retired or relocated infra (drift guard).
# Add a row when a disk retires or a source tree moves. Wired into harness-eval.
[group('health')]
stale-pointer-lint:
    #!/usr/bin/env bash
    set -uo pipefail
    # pattern (fixed-string) | human reason
    checks=(
      '/Volumes/SSK1TB|retired external disk 2026-06-24 — use /Volumes/2TBPNY'
    )
    roots=("$HOME/Projects/skills" "$HOME/.claude/rules" "$HOME/Projects/agent-infra/.claude/rules")
    bad=0
    for c in "${checks[@]}"; do
      pat="${c%%|*}"; why="${c#*|}"
      if hits=$(rg -n --no-heading -F -g '*.md' -g '*.sh' "$pat" "${roots[@]}" 2>/dev/null); then
        echo "✗ stale infra pointer — $why"
        printf '%s\n' "$hits" | sed 's/^/    /'
        bad=1
      fi
    done
    [ "$bad" -eq 0 ] && echo "OK: no stale infra pointers" || exit 1

# Eve-shaped session replay from agentlogs (structural forensics).
[group('health')]
session-trace session *args:
    uv run python3 scripts/session_trace.py {{session}} {{args}}

# Watches the regression signal itself — a non-completing suite produces none.
[group('health')]
test-health *args:
    uv run python3 scripts/test_health.py {{args}}

# Orphaned-generator ratchet (report-only): flag scripts/ generators with no
# consumer (wired/imported/referenced/invoked). Standing consumer for the
# generation-without-consumption disease. Re-verify each flag by hand before deleting.
[group('health')]
orphan-check *args:
    uv run python3 scripts/orphan_check.py {{args}}

# Triage post-deploy prior-context blindspot flags (observe A5 prerequisite).
prior-context-triage *args:
    uv run python3 scripts/prior_context_triage.py {{args}}

# Hook fire rate vs triage flags (measure prior-context ROI)
prior-context-stats *args:
    uv run python3 scripts/prior_context_fire_stats.py {{args}}

# Size-safe observe dispatch context (600KB cap); drops codex first, then truncates.
observe-context project='agent-infra' sessions='5' *args:
    uv run python3 scripts/observe_prepare_context.py --project {{project}} --sessions {{sessions}} {{args}}

# Runs in emb's env so agent-infra never inherits torch (blindspot_miner.py header);
# pulse-tick runs the same miner daily — this is the manual on-demand path.
# Loop-miss miner (emb-contrastive over recent sessions) → .claude/blindspot-digest.md.
# Then CLOSE: enqueue RSI-hindsight rediscovery flags for maintain_tick /rsi close.
[group('health')]
blindspot *args:
    uv run --project ~/Projects/emb python3 scripts/blindspot_miner.py --days 7 {{args}}
    uv run python3 scripts/rsi_hindsight_enqueue.py

# The OTHER miss channel: errors the loop made, self-caught, self-fixed and forgot — no human
# ever corrected them, so `blindspot` (which mines human corrections) is structurally blind to
# them. Reads the hook event log nothing has ever read. $0, read-only.
[group('health')]
self-inflicted *args:
    uv run --no-project python3 scripts/self_inflicted_miner.py {{args}}

# Drain blindspot RSI-hindsight flags → artifacts/rsi-hindsight/queue.jsonl + LATEST.md
[group('health')]
rsi-hindsight-enqueue *args:
    uv run python3 scripts/rsi_hindsight_enqueue.py {{args}}

# External URL / pointer disposition ledger (operator-free triage vocab:
# known · in_queue · doesnt_apply · tried · adopted). RSI-hindsight CONVERT 2026-07-18.
[group('gov')]
pointer-disposition *args:
    uv run python3 scripts/pointer_disposition.py {{args}}

# Relocate raw agent session logs older than --keep-days to the external SSD
# (reversible: --restore). The DB is derived + untouched; this only moves raw
# files + shrinks the indexer's per-run enumeration. Dry-run by default.
[group('health')]
archive-logs *args:
    uv run python3 scripts/archive_raw_logs.py {{args}}

# Fast capped multi-project drift context (no --full; per-project byte caps).
observe-drift sessions='5' *args:
    uv run python3 scripts/observe_drift_context.py --sessions {{sessions}} {{args}}

# Observe supervision lane — direction vector report (supervision.report.v1).
[group('health')]
supervision-audit days='7' project='' *args:
    #!/usr/bin/env bash
    set -euo pipefail
    run_root="${OBSERVE_ARTIFACT_ROOT:-$PWD/artifacts/observe/supervision}"
    mkdir -p "$run_root"
    proj=()
    [[ -n "{{project}}" ]] && proj=(--project "{{project}}")
    exec uv run python3 scripts/supervision-kpi.py \
        --days {{days}} "${proj[@]}" \
        --report "$run_root/supervision-report.json" \
        --output "$run_root/supervision-sessions.jsonl" \
        {{args}}

# Mechanical observe promotion gates (health · saturation · promote-check · preflight).
observe-gates cmd='preflight' *args:
    #!/usr/bin/env bash
    set -euo pipefail
    run_root="${OBSERVE_ARTIFACT_ROOT:-$PWD/artifacts/observe}"
    [[ "$run_root" != /* ]] && run_root="$PWD/$run_root"
    export OBSERVE_ARTIFACT_ROOT="$run_root"
    exec uv run python3 ~/Projects/skills/observe/scripts/observe_gates.py \
        --artifact-root "$run_root" "{{cmd}}" {{args}}

# Preflight a specific observe run directory (positional — avoids just param binding quirks).
observe-preflight run:
    #!/usr/bin/env bash
    set -euo pipefail
    run_root="{{run}}"
    [[ "$run_root" != /* ]] && run_root="$PWD/$run_root"
    export OBSERVE_ARTIFACT_ROOT="$run_root"
    exec uv run python3 ~/Projects/skills/observe/scripts/observe_gates.py \
        --artifact-root "$run_root" preflight

# Unified observe deterministic prep (all modes or single lane).
[group('health')]
observe-run mode='all' project='' days='' *args:
    #!/usr/bin/env bash
    set -euo pipefail
    extra=()
    [[ -n "{{project}}" ]] && extra+=(--project "{{project}}")
    [[ -n "{{days}}" ]] && extra+=(--days "{{days}}")
    exec uv run python3 scripts/observe_run.py {{mode}} "${extra[@]}" {{args}}

# Observe RSI bundle — full deterministic prep + prior-context triage + blindspot refresh.
observe-all project='agent-infra' sessions='5':
    just observe-run all {{project}} 7
    just prior-context-triage
    just prior-context-stats
    just pulse-tick --phase sense

# Pre-registered prediction ledger: `predictions list` (open/DUE/resolved),
# `predictions resolve <id> <confirmed|refuted|partial> "<note>"`. drift-sentinel
# surfaces DUE-and-unresolved ones daily (the resolver — a write-only log is false
# comfort). predictions.jsonl is the append-only calibration ledger.
[group('health')]
predictions *args:
    uv run python3 scripts/predictions.py {{args}}

# RSI closing-force registration trigger: scan recent improvement-log commits and
# register a +30d earn-its-keep prediction for each newly-implemented [x] finding so
# no scaffold escapes the "does this still need to exist?" verdict (gov telos: shrink
# as IQ rises). Idempotent/append-only; run daily by drift-sentinel. --all to backfill.
[group('health')]
register-impl *args:
    uv run python3 scripts/register_implementations.py {{args}}

# Orphaned-FINDINGS ratchet (report-only): flag trending-scout memos whose
# adopt-grade verdicts never reached improvement-log (the loop's read path).
# Sibling to orphan-check, findings axis. --all for full history; promote live
# ones to [ ] citing the memo. See consumption-over-autonomy.md.
[group('health')]
orphan-findings *args:
    uv run python3 scripts/orphan_findings.py {{args}}

# Built-but-unadopted gated infra (adoption ratchet). Exit 1 if any surface is
# unadopted past stale_days — complements gov-accretion (log shape) with usage.
[group('health')]
infra-usage-check *args:
    uv run python3 scripts/infra_usage_check.py {{args}}

# Monthly metered-spend compositor (GWS/Gemini/API forensics — no scratchpad reinvent).
# Optional month: just spend-forensics 2026-07
[group('health')]
spend-forensics month="":
    uv run python3 scripts/spend_forensics.py {{ if month != "" { "--month " + month } else { "" } }}

# L1 improvement-log accretion — duplicate open clusters + stale ≥30d (read-only).
[group('epistemic')]
gov-accretion-check:
    uv run python3 scripts/improvement_log_accretion.py

# Low-call tool screen over a rolling window (exploratory — NOT a delete list).
# Defaults: 21d window, <20 calls, top 40. Ranked by session spread then calls.
[group('health')]
tool-trim-audit days="21" max_calls="20" limit="40":
    uv run agentlogs query tool_trim_candidates \
        --param days={{days}} --param max_calls={{max_calls}} --param limit={{limit}}

# Cross-project memory generalization scan — clusters siloed feedback/reference
# memories that look factor-out-worthy (modal lessons, tool-fabrication, etc.).
# Deterministic pre-filter; harvest Phase 2g does the semantic dedup + factoring.
[group('health')]
memory-harvest *args:
    uv run python3 scripts/memory_harvest.py {{args}}

# Analyze always-exposed instruction / skill / MCP surface
[group('health')]
context-health *args:
    uv run python3 scripts/agent_surface.py {{args}}


# Canonical runner for standalone review-tool tests
[group('health')]
review-tool-tests:
    cd ~/Projects/skills && PYTHONPATH=. python3 critique/scripts/test_build_plan_close_context.py
    cd ~/Projects/skills && PYTHONPATH=. python3 critique/scripts/test_model_review.py

# Browse SQLite database in web UI
[group('dashboard')]
datasette *args:
    uvx datasette ~/.claude/agentlogs.db {{args}}

# ── Skills ───────────────────────────────────────────────────────

# Validate all skills (frontmatter, tool refs, hooks, paths)
[group('health')]
skill-health *args:
    uv run python3 scripts/skill-validator.py {{args}}

# Generate/validate cross-project skill manifests
[group('health')]
skill-manifest *args:
    uv run python3 scripts/skill_manifest.py {{args}}

# Collect NEW /execute + /critique invocations into the skill-usage-watch
# state file (deterministic half of the 2h skim). Normally runs via launchd
# com.agent-infra.skill-usage-watch; run manually to refresh `pending` now.
[group('health')]
skill-usage-watch:
    uv run python3 scripts/skill_usage_watch.py

# External API token/cost rollup from .model-review/*.meta.json (llmx dispatches)
[group('health')]
critique-cost *args:
    uv run python3 scripts/critique_cost.py {{args}}

# Evaluate hand-authored skill routing fixtures
[group('health')]
skill-routing-eval *args:
    #!/usr/bin/env bash
    set -euo pipefail
    uv run python3 scripts/skill-routing.py --cases schemas/skill-routing-cases.json {{args}}
    uv run python3 experiments/skill-routing/eval.py --locked

# Probe filesystem/loader assumptions such as exact SKILL.md casing
[group('health')]
skill-loader-probe *args:
    uv run python3 scripts/skill_loader_probe.py {{args}}

# Validate skill references in hooks, rules, prompts, and workflow docs
[group('health')]
skill-reference-closure *args:
    uv run python3 scripts/skill_reference_validator.py --repo skills --repo agent-infra --repo intel --repo genomics --repo personal --repo publishing {{args}}

# Generate skill docs from templates (--dry-run to check drift)
[group('health')]
skill-gen *args:
    uv run python3 scripts/gen-skill-docs.py {{args}}

# Generate a verification artifact for a claim-heavy research memo
[group('health')]
research-verify memo *args:
    uv run python3 scripts/research_verifier.py {{memo}} {{args}}

# ── Epistemic Metrics ─────────────────────────────────────────────

# Sycophancy metric from session transcripts (word-level)
[group('epistemic')]
pushback *args:
    uv run python3 scripts/pushback-index.py {{args}}

# Behavioral fold detection (agent reverses position without new evidence)
[group('epistemic')]
fold-detect *args:
    uv run python3 scripts/fold-detector.py {{args}}

# Static analysis for unsourced claims
[group('epistemic')]
epistemic-lint *args:
    uv run python3 scripts/epistemic-lint.py {{args}}

# Per-model /critique axis quality from .model-review artifacts (report-only).
# `just critique-health --days 30` for current-config drift; flags noisy axes.
[group('epistemic')]
critique-health *args:
    uv run python3 scripts/critique_health.py {{args}}

# Post-review integration audit — did the diff implement HALLUCINATED findings?
[group('epistemic')]
integration-audit review_dir repo='.':
    uv run python3 {{justfile_directory()}}/../skills/critique/scripts/integration_audit.py \
        --review-dir {{review_dir}} --repo {{repo}}

# Deterministic review gate: triage | rank | inconclusive (no LLM)
[group('epistemic')]
review-gate cmd='triage' *args:
    uv run python3 {{justfile_directory()}}/../skills/critique/scripts/review_gate.py {{cmd}} {{args}}

# ── Dispatch (just-fronted engines: gather → critique → …) ────────
# Brief-schema contract: .claude/rules/dispatch-brief-schema.md

# Deterministic v0 context gather around a plan/ADR/memo (no LLM). Emits brief-schema.
[group('dispatch')]
gather path *args:
    uv run python3 scripts/gather_context.py "{{path}}" --repo "$(pwd)" {{args}}

# One-call cross-model critique of a design doc: gather → triage → model-review.
# Fronts the EXISTING engine; removes the orchestrator's packet-assembly turns.
# triage routes the preset + writes a packet-bound dispatch.json. --mode model means
# dead refs (cross-repo / basename in ADRs) WARN not block, and model-review
# provenance-gates the auto-load so no stale manifest can poison it (skills@2b6da1b).
# Extra args pass through to model-review (e.g. `--axes standard,grok` for Grok 4.5
# repo-grounded cosign — see decisions/2026-07-09-grok-4.5-transport.md).
[group('dispatch')]
critique path *args:
    #!/usr/bin/env bash
    set -euo pipefail
    mkdir -p .model-review
    slug="$(basename "{{path}}" | sed 's/\.[^.]*$//')"
    packet=".model-review/${slug}-context.md"
    uv run python3 scripts/gather_context.py "{{path}}" --repo "$(pwd)" --output "$packet"
    uv run python3 {{justfile_directory()}}/../skills/critique/scripts/review_gate.py triage \
        --repo "$(pwd)" --packet "$packet" --mode model
    uv run python3 {{justfile_directory()}}/../skills/critique/scripts/model-review.py \
        --dispatch-manifest .model-review/dispatch.json \
        --context "$packet" --project "$(pwd)" \
        --topic "critique: {{path}}" --extract {{args}} \
        --question "Adversarially review the design doc at {{path}}. Read the actual repo code to ground every claim; do not speculate about files not in context."
    echo "drill:    just review-gate rank --review-dir .model-review --json"
    echo "next:     fold verified findings → {{path}}"

# Tool-trace faithfulness from session transcripts
[group('epistemic')]
trace-faithfulness *args:
    uv run python3 scripts/trace-faithfulness.py {{args}}

# Pre-compaction nuance density summary
[group('epistemic')]
compaction-nuance *args:
    uv run python3 scripts/compaction-nuance.py {{args}}

# User #tag annotations from session transcripts
[group('epistemic')]
tags *args:
    uv run python3 ~/Projects/skills/improve/scripts/extract_user_tags.py {{args}}

# Hook trigger telemetry (default: last 7 days)
[group('epistemic')]
hook-telemetry *args:
    uv run python3 scripts/hook-telemetry-report.py {{args}}

# Hook ROI — fire/block triage; flags high-volume advisory NOISE to cull and over-aggressive gates to demote
hook-roi *args:
    uv run python3 scripts/hook-roi.py {{args}}

# Hook pesticide-paradox check — per-week trigger slope, flags decayed/plateaued hooks
[group('epistemic')]
hook-decay *args:
    uv run python3 scripts/hook-outcome-correlator.py --decay {{args}}

# Governance self-revision report — shrink candidates, contradictions, advisory-noise (report-only)
[group('epistemic')]
gov-report *args:
    uv run python3 scripts/gov.py report {{args}}

# Behavioral harness A/B smoke — steer-mining cases, harness-steer arms (v0; fork-B = cursor-agent replay)
behavioral-harness-smoke *args:
    uv run python3 scripts/behavioral_harness_replay.py {{args}}

# Feature-work loop decompose-quality shadow (report-only).
# Reads live from agentlogs.db — no accumulation log, the DB is the durable substrate.
[group('epistemic')]
feature-loop-report *args:
    uv run python3 scripts/feature_loop_probe.py --report {{args}}

# Learning loop — classify captured session signals into FM dossiers + proposals (add --llm for $0 claude -p enrichment)
[group('epistemic')]
reflect-classify *args:
    uv run python3 scripts/reflect.py classify {{args}}

# Learning loop — review quarantined proposals (auto-record applied; enforcers/mints await you)
[group('epistemic')]
reflect-review:
    uv run python3 scripts/reflect.py review

# Learning loop — capture / cluster / quarantine stats
[group('epistemic')]
reflect-status:
    uv run python3 scripts/reflect.py status

# Learning loop — grade the pre-registered tests (compaction/PPV/throughput); --dry for safe preview
[group('epistemic')]
reflect-eval *args:
    uv run python3 scripts/reflect_eval.py {{args}}

# Full-corpus steer mining — incremental via scanned ledger (~$0.08/session, budget-capped)
[group('epistemic')]
steer-mine *args:
    uv run python3 ~/Projects/skills/observe/scripts/mine_steers.py --from-agentlogs --prompt-mode multi --budget 5 --workers 3 {{args}}

# Unified RSI control plane — phased motor + inbox surface.
#   just pulse-tick                 full tick (substrate→surface)
#   just pulse-tick --phase motor   motor-only (45m cadence)
#   just control-plane              refresh SessionStart inbox
#   just pulse status|funnel|canary subcommands
[group('epistemic')]
pulse-tick *args:
    uv run python3 scripts/pulse.py tick {{args}}

[group('epistemic')]
control-plane *args:
    uv run python3 scripts/pulse.py status --write-inbox {{args}}

[group('epistemic')]
pulse *args:
    uv run python3 scripts/pulse.py {{args}}

# Advanced motor passes (subtract/ablate/list) — direct script; scheduled path is pulse-tick.
[group('epistemic')]
maintain-tick *args:
    uv run python3 scripts/maintain_tick.py {{args}}

# Parallel read-only scouts → docs/audit/*.md. Pass-through: --backend cursor,codex
# --model grok-4.7-xhigh (Grok niche lens on cursor backend).
[group('epistemic')]
adversarial-debug-scout repo scope='recent' *args='':
    uv run python3 scripts/debug_scout.py {{repo}} --scope {{scope}} {{args}}

# Memo-driven wave loop: cheap cursor scouts find+verify off a shared audit memo until dry.
# Fire-and-forget (background it). Knobs: --max-waves --workers --scouts-per-wave
# --verifier cursor|opus|none · --scout-backend cursor|codex|claude[,…]
# Grok 4.7 lens (named niche): --scout-backend cursor --scout-model grok-4.7-xhigh
# (not a separate backend — cursor ask-mode with model override).
[group('epistemic')]
debug-until-dry repo scope='recent' *args='':
    uv run python3 scripts/debug_until_dry.py {{repo}} {{scope}} {{args}}


[group('epistemic')]
sensor-integration-ranking *args='':
    uv run python3 scripts/sensor_integration_ranking.py {{args}}

# WebVTT rolling-caption cleanup (youtube-transcript ingest)
[group('epistemic')]
clean-transcript input output='':
    #!/usr/bin/env bash
    set -euo pipefail
    out="${2:-}"
    if [ -z "$out" ]; then
      uv run python3 scripts/clean_vtt.py "{{input}}"
    else
      uv run python3 scripts/clean_vtt.py "{{input}}" -o "{{output}}"
    fi

# Install git pre-commit hooks (chains no-large-binaries + append-only/protected guards + codebase-map refresh)
[group('epistemic')]
install-hooks:
    @rm -f .git/hooks/pre-commit
    @printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail' \
      '"$HOME/Projects/skills/hooks/pre-commit-guards.sh"' \
      'bash "$HOME/Projects/agent-infra/scripts/pre-commit-architecture-render.sh"' \
      > .git/hooks/pre-commit
    @chmod +x .git/hooks/pre-commit
    @echo "  ✓ .git/hooks/pre-commit → guards + architecture-render (agent-infra)"
    @echo "    chains no-large-binaries + append-only/protected + codebase-map (from .precommit-guards.env)"
    @echo "  (bypass: GIT_ALLOW_BINARIES=1 / GIT_ALLOW_GUARD_BYPASS=1 / SKIP_CODEBASE_MAP_REFRESH=1)"

# Conformance check: is commit-time data/append-only protection LIVE in every repo?
[group('epistemic')]
guard-doctor *args:
    @uv run --no-project python3 scripts/guard_doctor.py {{args}}

# ── Governance ──────────────────────────────────────────────────

# Audit gotchas across all projects (manual prompt / ad-hoc research)
[group('governance')]
gotcha-audit:
    @echo "Use .claude/prompts/nightly-retro.md or a dedicated review prompt; no orchestrator path remains."

# ── Plans ────────────────────────────────────────────────────────

# Show plan status across all projects
[group('plans')]
plans *args:
    uv run python3 scripts/plan-status.py {{args}}

# Show only active (partial/running) plans
[group('plans')]
plans-active:
    uv run python3 scripts/plan-status.py --active

# Show plans as JSON (machine-readable)
[group('plans')]
plans-json:
    uv run python3 scripts/plan-status.py --json

# ── Sessions (agentlogs) ─────────────────────────────────────────

# Archive agentlogs.db to the external SSD (verify + compress), THEN prune the live
# DB to the retention window. Keep-everything-via-archive (operator decision
# 2026-07-05): every session lives in the archive series forever — archive cadence
# (weekly launchd com.agent-infra.agentlogs-archive) < prune retention (30d), so
# consecutive snapshots overlap and nothing is ever lost. Live retention is a pure
# performance knob (30d, operator call 2026-07-05 — measured 2026-07-14: ~500MB/day
# → ~15GB steady state at 30d; ingest-side size levers filed in improvement-log);
# history >30d lives on 2TBPNY: `sqlite3 -cmd "ATTACH '<snapshot>' AS old"` for
# forensic who/whence lookups past the window.
# Prune runs ONLY after PRAGMA integrity_check passes on the fresh archive.
[group('sessions')]
agentlogs-archive dest="/Volumes/2TBPNY/agentlogs-archive" keep_days="30":
    #!/usr/bin/env bash
    set -euo pipefail
    DB="$HOME/.claude/agentlogs.db"
    source scripts/archive_lock.sh
    archive_lock_acquire || exit 0
    # A wheel-materialized site-packages/agentlogs shadows the editable src tree
    # and serves stale code (broke this job silently 2026-08-04..17). Fail loud.
    got=$(uv run python3 -c "import agentlogs; print(agentlogs.__file__)")
    case "$got" in */src/agentlogs/*) ;; *) echo "FAIL: agentlogs imports from $got — stale venv shadow; rm .venv/.../site-packages/agentlogs" >&2; exit 1;; esac
    test -d "$(dirname "{{dest}}")" || { echo "FAIL: archive volume not mounted: {{dest}}" >&2; exit 1; }
    mkdir -p "{{dest}}"
    need=$(( $(stat -f %z "$DB") * 3 / 2 / 1048576 ))
    free=$(df -m "{{dest}}" | awk 'NR==2 {print $4}')
    [ "$free" -gt "$need" ] || { echo "FAIL: dest free ${free}MB < need ${need}MB (disk preflight)" >&2; exit 1; }
    out="{{dest}}/agentlogs-$(date +%Y-%m-%d).db"
    echo "[$(date +%H:%M:%S)] snapshot: .backup -> $out"
    sqlite3 "$DB" ".backup '$out'"
    echo "[$(date +%H:%M:%S)] integrity_check on snapshot..."
    ok=$(sqlite3 "$out" "PRAGMA integrity_check;")
    [ "$ok" = "ok" ] || { echo "FAIL: integrity_check on archive: $ok" >&2; rm -f "$out"; exit 1; }
    n=$(sqlite3 "$out" "SELECT COUNT(*) FROM sessions;")
    echo "[$(date +%H:%M:%S)] zstd..."
    zstd -T0 -q --rm -f "$out"
    echo "[$(date +%H:%M:%S)] archived: $out.zst (sessions=$n, integrity=ok)"
    echo "[$(date +%H:%M:%S)] prune (keep_days={{keep_days}})..."
    uv run agentlogs prune --keep-days "{{keep_days}}" --yes --wait-seconds 1800
    # fail-loud post-check: success is a verified post-condition, not an echo
    # (2026-07-05: prune once skipped on lock contention while the recipe
    # printed success — the false-all-clear class)
    stale=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions WHERE start_ts < datetime('now', '-{{keep_days}} days')")
    [ "$stale" -eq 0 ] || { echo "FAIL: $stale sessions older than {{keep_days}}d remain after prune" >&2; exit 1; }
    echo "live DB pruned to {{keep_days}}d (0 over-retention sessions) — full history in archive series"
    # Raw session files (>14d, all vendors) → same archive tree, manifest-reversible.
    # The DB above already indexes them; this shrinks disk + indexer enumeration.
    echo "[$(date +%H:%M:%S)] raw-file archive (>14d)..."
    uv run python3 scripts/archive_raw_logs.py --apply
    # APFS-transparent compression of the newly archived raw files (~4.8x; readers unchanged).
    echo "[$(date +%H:%M:%S)] compress archived raw files..."
    PYTHONUNBUFFERED=1 uv run python3 scripts/compress_archive.py --root "{{dest}}" --apply
    # Codex state DB: codex stores the FULL first user message 3x per thread row
    # (title / first_user_message / preview — up to 1MB EACH; 5.5GB by 2026-07-14).
    # Truncate the display fields in place; full transcripts live in the rollout
    # files (and our archive). VACUUM only when rows were actually trimmed.
    CODEX_DB="$HOME/.codex/state_5.sqlite"
    if [ -f "$CODEX_DB" ]; then
        trimmed=$(sqlite3 -cmd ".timeout 30000" "$CODEX_DB" "UPDATE threads SET title=substr(title,1,10000), first_user_message=substr(first_user_message,1,10000), preview=substr(preview,1,10000) WHERE LENGTH(preview)>10000 OR LENGTH(first_user_message)>10000 OR LENGTH(title)>10000; SELECT changes();")
        if [ "$trimmed" -gt 0 ]; then sqlite3 -cmd ".timeout 30000" "$CODEX_DB" "VACUUM;"; fi
        echo "codex state_5.sqlite: trimmed $trimmed oversized thread rows"
    fi
    touch "$HOME/.claude/logs/agentlogs-archive.ok"

# launchd entry: weekly AND on every volume mount. The Sunday 03:30 run alone failed
# for weeks (2TBPNY unmounted at that hour) and the live DB grew to 57d of a 30d
# window. Mount-triggered runs catch up; a success under 6 days old makes this a no-op.
[group('sessions')]
agentlogs-archive-due:
    #!/usr/bin/env bash
    set -euo pipefail
    stamp="$HOME/.claude/logs/agentlogs-archive.ok"
    if [ -n "$(find "$stamp" -mtime -6 2>/dev/null)" ]; then echo "skip: last success $(stat -f %Sm "$stamp")"; exit 0; fi
    test -d /Volumes/2TBPNY || { echo "[$(date '+%F %T')] skip: 2TBPNY not mounted; retry on next mount" >&2; exit 1; }
    echo "[$(date '+%F %T')] due: running agentlogs-archive"
    just -f "{{justfile()}}" agentlogs-archive

# Compress the raw-log archive on its own (backfill, or after a manual archive run).
# Copy-compress-verify-swap per file, so an interrupted run leaves every original intact.
[group('sessions')]
agentlogs-archive-compress dest="/Volumes/2TBPNY/agentlogs-archive":
    #!/usr/bin/env bash
    set -euo pipefail
    source scripts/archive_lock.sh
    archive_lock_acquire || exit 0
    PYTHONUNBUFFERED=1 uv run python3 scripts/compress_archive.py --root "{{dest}}" --apply


# Effort of a session's last turn, for a headless resume. `claude -p -r` keeps the session's model but takes its
# effort from the saved /effort default: a Haiku session run at low resumed at medium, a Fable one at xhigh
# (measured 2026-11-11 from the transcripts' `effort` field). SESSION_EFFORT overrides.
[private]
_session-effort id:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -n "${SESSION_EFFORT:-}" ]; then echo "$SESSION_EFFORT"; exit 0; fi
    transcript=$(ls "$HOME"/.claude/projects/*/"{{id}}".jsonl 2>/dev/null | head -1)
    [ -n "$transcript" ] || { echo "_session-effort: no transcript for session {{id}}; set SESSION_EFFORT" >&2; exit 1; }
    effort=$(tail -n 3000 "$transcript" | jq -r 'select(.type == "assistant" and .effort != null) | .effort' | tail -1)
    [ -n "$effort" ] || { echo "_session-effort: session {{id}} records no effort; set SESSION_EFFORT" >&2; exit 1; }
    echo "$effort"

# Send a message into an existing Claude Code session as a headless resume turn.
# Runs from the invoking repo (resume-by-id is cwd-scoped) with ANTHROPIC_API_KEY
# unset (subscription OAuth; a set key hijacks auth → "Credit balance is too low").
[group('sessions')]
session-send id +prompt:
    #!/usr/bin/env bash
    set -euo pipefail
    cd "{{invocation_directory()}}"
    EFFORT=$(just -f "{{justfile()}}" _session-effort "{{id}}")
    env -u ANTHROPIC_API_KEY claude -p -r "{{id}}" --effort "$EFFORT" --setting-sources user "{{prompt}}"

# Compact a Claude Code session from the outside — "send /compact to himself".
# id defaults to the invoking repo's .claude/current-session-id, so an agent can
# self-compact with bare `just session-compact` as the LAST tool call of its turn.
# Semantics (verified 2026-07-04, memory: compact-is-headless-scriptable): writes a
# compact_boundary to the on-disk transcript; the NEXT resume loads compacted
# history. A live process's in-memory context does NOT shrink — so this serves
# headless driver loops (`claude -p -r` turn chains), where each turn is a fresh
# process. Calling it mid-turn then continuing risks orphaning the boundary
# (later messages parent to pre-boundary lineage) — compact, then END the turn.
[group('sessions')]
session-compact id="":
    #!/usr/bin/env bash
    set -euo pipefail
    cd "{{invocation_directory()}}"
    ID="{{id}}"
    [ -z "$ID" ] && ID=$(cat .claude/current-session-id)
    EFFORT=$(just -f "{{justfile()}}" _session-effort "$ID")
    env -u ANTHROPIC_API_KEY claude -p -r "$ID" --effort "$EFFORT" --setting-sources user "/compact"
    echo "compacted: $ID (takes effect on next resume)"

# Arm + launch an overnight /goal session — THE per-session switch (like --effort):
# autoCompactWindow is set via env for THIS launch only, nothing repo-wide changes.
# ritual = wrap-up threshold (Stop hook fires the RSI/checkpoint ritual);
# window = configured auto-compact window (floor 80000). The binary's EFFECTIVE
# trigger fires ~26K BELOW the window (output reserve; observed pre=473,991 on
# window=500000, arc-agi 182fba14) — keep ritual >=60K under the window so a fat
# turn can't cross both before a Stop. Window is stamped as the marker's 3rd
# token so resume drivers (goal-loop) can restore the env — a plain resume
# otherwise reverts to the model-default window and auto-compact silently stops
# (observed: same session rode to 567K, manual compacts only).
# Give the session your /goal once it opens. Night runs unattended:
# ritual at ~ritual tokens -> native compact at ~window -> continuation re-kick
# (Stop hook, max 100) until .claude/goal-done / .claude/goal-blocked (HUMAN.md).
# Disarm anytime: rm .claude/goal-run. Works in ANY repo (hooks are global,
# marker-gated, and session-owned: the marker's 2nd token = this session's id,
# so peer sessions in the same repo are never controlled; markers are per-repo
# so concurrent goal-nights across repos are independent).
[group('sessions')]
goal-night ritual="420000" window="500000" *args:
    #!/usr/bin/env bash
    set -euo pipefail
    case "{{ritual}}{{window}}" in *[!0-9]*) echo "goal-night: ritual/window must be integer token counts (got '{{ritual}}' '{{window}}')" >&2; exit 2;; esac
    [ "{{window}}" -ge 80000 ] || { echo "goal-night: window {{window}} below the binary's 80000 floor" >&2; exit 2; }
    [ "{{ritual}}" -lt "{{window}}" ] || { echo "goal-night: ritual ({{ritual}}) must be below window ({{window}}) so the wrap-up precedes the compact" >&2; exit 2; }
    cd "{{invocation_directory()}}"
    mkdir -p .claude
    SID=$(uuidgen | tr 'A-Z' 'a-z')
    printf '%s %s %s\n' "{{ritual}}" "$SID" "{{window}}" > .claude/goal-run
    # Clear ALL run-scoped goal state. Anything the Stop/compact hooks read as a
    # "already did this once this run" suppression flag MUST be here, or the guard
    # silently dies from the second run onward: arc-agi carried goal-done-challenged
    # + goal-done-debt-challenged from 2026-07-12 into the run armed 07-13, so both
    # premature-stop challenges were disarmed for every later run (found 2026-07-25).
    # NOT cleared: .claude/goal-deliverable — operator-armed config, not run state.
    # Drift-tested by skills/hooks/test_goal_night_controller.py::TestMarkerClearList.
    rm -f .claude/goal-done .claude/goal-blocked .claude/goal-wrapup-fired .claude/goal-compact-blocks .claude/goal-continues .claude/goal-unstarted-warned .claude/goal-done-challenged .claude/goal-done-debt-challenged .claude/goal-quiet
    echo "goal-run armed: ritual@{{ritual}} window@{{window}} owner=$SID — give the session your /goal" >&2
    CLAUDE_CODE_AUTO_COMPACT_WINDOW={{window}} exec "$HOME/Projects/agent-infra/scripts/claude-launch.sh" --session-id "$SID" {{args}}

# Dumb resume-loop driver for overnight goal runs. The SESSION holds the goal and
# all judgment; this loop only re-wakes it. Start the goal session first (any mode),
# then: just goal-loop <session-id> [claude flags, e.g. --permission-mode acceptEdits].
# Episode contract (the agent's side): work; at wrap-up time run the session-end
# ritual (/rsi, docs, .claude/checkpoint.md), self-compact via `just session-compact`
# as the LAST tool call, end the turn. Goal fully done+verified -> create
# .claude/goal-done to stop the loop. Between episodes no process holds memory,
# so the self-compact lands cleanly on the next resume.
[group('sessions')]
goal-loop id *args:
    #!/usr/bin/env bash
    set -euo pipefail
    cd "{{invocation_directory()}}"
    # Restore the goal-night auto-compact window (marker 3rd token) — env is
    # launch-scoped, so a bare resume reverts to the model-default window and
    # native auto-compact silently stops firing.
    WINDOW=$(awk 'NR==1 {print $3}' .claude/goal-run 2>/dev/null || true)
    case "$WINDOW" in ''|*[!0-9]*) WINDOW="" ;; esac
    # The session's own effort, read once: every episode runs at it, whatever /effort saves meanwhile.
    EFFORT=$(just -f "{{justfile()}}" _session-effort "{{id}}")
    for i in $(seq 1 48); do
      if [ -f .claude/goal-done ]; then echo "goal-done marker found after $((i-1)) episode(s)"; exit 0; fi
      echo "── episode $i ──"
      # Retry watchdog: wait out a 5 h usage reset or 529s in place; caps because CC defaults are unlimited.
      env -u ANTHROPIC_API_KEY ${WINDOW:+CLAUDE_CODE_AUTO_COMPACT_WINDOW=$WINDOW} CLAUDE_CODE_RETRY_WATCHDOG=1 \
        CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS=21600000 CLAUDE_CODE_RETRY_WATCHDOG_MAX_WAIT_MS=7200000 \
        CLAUDE_CODE_RETRY_WATCHDOG_USAGE_LIMIT_RECHECK_MS=900000 claude -p -r "{{id}}" --effort "$EFFORT" --setting-sources user --permission-prompts none {{args}} \
        "Continue the goal (episode $i). If history was compacted, re-orient from .claude/checkpoint.md before acting. End this episode by either (a) wrap-up ritual + 'just -f ~/Projects/agent-infra/justfile session-compact' as your last tool call, or (b) if the goal is fully done and verified, creating .claude/goal-done."
    done
    echo "episode cap (48) reached without goal-done"; exit 1


# Run a named analytical query (omit name to list available)
[group('sessions')]
agentlogs-query *args:
    uv run agentlogs query {{args}}


# Generic passthrough: agentlogs <any-subcommand>
[group('sessions')]
agentlogs *args:
    uv run agentlogs {{args}}

# ── Common Crawl ──────────────────────────────────────────────────

# One-time per release: download CC domain-ranks (~2.4GB) + convert to parquet
[group('cc')]
cc-ranks-refresh:
    scripts/cc-domain-ranks.sh refresh

# Look up harmonic centrality + pagerank for a domain (uses cached parquet)
[group('cc')]
cc-rank domain:
    scripts/cc-domain-ranks.sh lookup {{domain}}

# Cloud-hosted multi-agent review of current branch (CC 2.1.120+, billed)
[group('cc')]
review-branch *target:
    #!/usr/bin/env bash
    set -euo pipefail
    branch=$(git branch --show-current 2>/dev/null || echo HEAD)
    out="artifacts/ultrareview-${branch//\//-}-$(date +%Y%m%d-%H%M).json"
    mkdir -p artifacts
    echo "Running claude ultrareview ${1:-} → $out (timeout 30m)"
    # CC 2.1.309: refuses off-terminal without workspace trust; target must precede the flag
    claude ultrareview --json --timeout 30 {{target}} --trust-workspace > "$out"
    echo "Findings: $(jq '.bugs | length' "$out" 2>/dev/null || echo unknown)"
    echo "Output:   $out"

# Delete all Claude Code state for a project (transcripts, tasks, history)
[group('cc')]
project-purge target:
    @echo "Dry-run first:"
    claude project purge {{target}} --dry-run
    @echo
    @echo "To confirm: claude project purge {{target}} --yes"

# ── Native Tools ───────────────────────────────────────────────────

# Quick operational state snapshot (branch, queue, plans, last receipt)
[group('dashboard')]
brief:
    #!/usr/bin/env bash
    set -euo pipefail
    branch=$(git branch --show-current 2>/dev/null || echo "detached")
    dirty=$(git status --porcelain 2>/dev/null)
    echo "=== meta ($branch) ==="
    if [ -n "$dirty" ]; then
        cnt=$(echo "$dirty" | wc -l | tr -d ' ')
        files=$(echo "$dirty" | head -5 | awk '{print $2}' | tr '\n' ', ' | sed 's/,$//')
        echo "Dirty: $cnt files ($files)"
    else
        echo "Dirty: clean"
    fi
    echo "Recent:"
    git log --oneline --since="midnight" -5 2>/dev/null | sed 's/^/  /' || echo "  (none)"
    echo "Prompts:"
    ls .claude/prompts/*.md 2>/dev/null | xargs -I{} basename {} | sed 's/^/  /' || echo "  (none)"
    plans=$(find .claude/plans -name '*.md' 2>/dev/null | wc -l | tr -d ' ')
    if [ "$plans" -gt 0 ]; then
        echo "Plans: $plans active"
        ls -t .claude/plans/*.md 2>/dev/null | head -3 | xargs -I{} basename {} | sed 's/^/  /'
    fi
    receipts="$HOME/.claude/session-receipts.jsonl"
    if [ -f "$receipts" ]; then
        tail -1 "$receipts" 2>/dev/null | python3 -c 'import json,sys,datetime as dt; d=json.load(sys.stdin); ts=d.get("ts",""); cost=d.get("cost_usd",0); model=d.get("model","?"); ctx=d.get("context_pct",0); delta=int((dt.datetime.now()-dt.datetime.fromisoformat(ts)).total_seconds()/60) if ts else 0; ago=(f"{delta}m" if delta<60 else (f"{delta//60}h" if delta<1440 else f"{delta//1440}d")); print(f"Receipt: {ago} ago, ${cost:.2f}, {model}, {ctx}% ctx")' 2>/dev/null
    fi

# List unimplemented proposals (steward-proposals + observe patterns)
[group('dashboard')]
proposals:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "=== Steward Proposals ==="
    shopt -s nullglob
    for f in ~/.claude/steward-proposals/*.md; do
        if ! grep -q "IMPLEMENTED" "$f"; then
            name=$(basename "$f" .md)
            echo "  [ ] $name"
        else
            name=$(basename "$f" .md)
            echo "  [x] $name"
        fi
    done
    echo ""
    echo "=== Design Review Patterns (actionable) ==="
    pj="artifacts/observe/patterns.jsonl"
    if [ -f "$pj" ]; then
        python3 -c "
    import json
    for line in open('$pj'):
        p = json.loads(line.strip())
        if p.get('type') in ('REINVENTED_LOGIC','TOOL_GAP','MANUAL_COORDINATION') and not p.get('status'):
            freq = p.get('frequency', '?')
            projs = ','.join(p.get('projects', []))
            print(f'  {p[\"name\"]} (freq={freq}, projects={projs})')
    " 2>/dev/null || echo "  (parse error)"
    else
        echo "  (no patterns.jsonl)"
    fi

# ── Code Quality ──────────────────────────────────────────────────

# Cyclomatic complexity report (radon) — top offenders + average
[group('health')]
complexity *args:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "=== Cyclomatic Complexity (meta/scripts) ==="
    uvx radon cc scripts/ -a -nc -s 2>&1 | tail -25
    echo ""
    echo "=== Functions with complexity > 10 ==="
    uvx radon cc scripts/ -nc -n C 2>&1 | grep -E ' - [C-F]$' | sort -t'-' -k2 -r | head -15
    echo ""
    count=$(uvx radon cc scripts/ -nc -n C 2>&1 | grep -cE ' - [C-F]$' || true)
    echo "Total high-complexity functions (C+): $count"


# ── Lint ───────────────────────────────────────────────────────────

# Check for raw sqlite3.connect or Path.home()/.claude outside common/
[group('health')]
lint-dupes:
    #!/usr/bin/env bash
    ok=true
    echo "Checking for raw sqlite3.connect..."
    hits=$(grep -rn "sqlite3\.connect" scripts/*.py scripts/**/*.py 2>/dev/null | grep -v "common/" | grep -v "^#")
    if [ -n "$hits" ]; then
        echo "WARN: raw sqlite3.connect found:"
        echo "$hits"
        ok=false
    else
        echo "  PASS: no raw sqlite3.connect"
    fi
    echo "Checking for raw Path.home()/.claude..."
    hits=$(grep -rn 'Path\.home.*"\.claude"' scripts/*.py scripts/**/*.py 2>/dev/null | grep -v "common/")
    if [ -n "$hits" ]; then
        echo "WARN: raw .claude paths found:"
        echo "$hits"
        ok=false
    else
        echo "  PASS: no raw .claude paths"
    fi
    echo "Checking for duplicate load_jsonl definitions..."
    hits=$(grep -rn "def load_jsonl" scripts/*.py 2>/dev/null)
    if [ -n "$hits" ]; then
        echo "WARN: duplicate load_jsonl found:"
        echo "$hits"
        ok=false
    else
        echo "  PASS: no duplicate load_jsonl"
    fi
    $ok && echo "All checks pass" || echo "Some checks failed (advisory)"

# ── Vendor Docs ──────────────────────────────────────────────────

# Sync vendor API docs (scite, fastmcp, claude-code, etc.)
[group('health')]
vendor-docs *args:
    ./scripts/sync-vendor-docs.sh {{args}}

# Deterministic surveillance fetch: vendor docs + CC binary skills, commit diffs.
# Runs daily via com.agent-infra.vendor-sweep; this is the manual entry point.
[group('health')]
vendor-sweep:
    bash scripts/vendor-sweep.sh

# Surveillance freshness — which sweeps are DUE (deterministic, zero-API).
# Consumed by /observe maintain to decide whether to run a semantic sweep.
# vendor-docs/binary are fetched by launchd daily; the agent runs the rest.
[group('health')]
freshness:
    #!/usr/bin/env bash
    # Calendar-day deltas only — normalize the stamp to midnight so a date-only
    # filename stamp doesn't fractionally undershoot a wall-clock "now".
    today_ep=$(date -j -f "%Y-%m-%d %H:%M:%S" "$(date +%Y-%m-%d) 00:00:00" +%s)
    # Age from the date stamp IN the filename (the real "when run"); mtime is a
    # proxy git checkouts silently reset, so only fall back to it when no stamp.
    newest() {
      local glob="$1" best_d="" best_f=""
      for f in $glob; do
        [ -e "$f" ] || continue
        local d; d=$(basename "$f" | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}' | head -1)
        [ -z "$d" ] && d=$(date -r "$(stat -f %m "$f")" +%Y-%m-%d)
        if [ -z "$best_d" ] || [[ "$d" > "$best_d" ]]; then best_d="$d"; best_f="$f"; fi
      done
      echo "$best_d|$best_f"
    }
    row() {
      local name="$1" glob="$2" target="$3"
      local res; res=$(newest "$glob"); local d="${res%%|*}" f="${res##*|}"
      if [ -z "$f" ]; then printf "  %-20s %-16s %5s  %4sd  %s\n" "$name" "(none)" "-" "$target" "DUE"; return; fi
      local ep; ep=$(date -j -f "%Y-%m-%d %H:%M:%S" "$d 00:00:00" +%s 2>/dev/null || echo "$today_ep")
      local age=$(( (today_ep - ep) / 86400 ))
      local status="ok"; [ "$age" -ge "$target" ] && status="DUE"
      printf "  %-20s %-16s %4dd  %4sd  %s\n" "$name" "$(basename "$f" .md | cut -c1-16)" "$age" "$target" "$status"
    }
    echo "SURVEILLANCE FRESHNESS"
    printf "  %-20s %-16s %5s  %5s  %s\n" "source" "last" "age" "tgt" "status"
    row "vendor-docs"       "docs/vendor/*.json"               2
    row "binary-extract"    "research/binary-extracts/*.md"    7
    # A vendor-delta memo carries the product/tool scout too, so it counts here
    # (the 10-21 delta left this row DUE at 67d because the glob missed it).
    row "trending-scout"    "research/trending-scout-*.md research/vendor-delta-*.md" 2
    row "agent-infra-sweep" "research/*sweep*.md"              3
    # A marker the extractor no longer finds means a vendor prompt family went
    # untracked; four sat unread inside the extract files for ~85 releases.
    latest_extract=$(ls research/binary-extracts/2.*.md 2>/dev/null | sort -t. -k3 -n | tail -1)
    if [ -n "$latest_extract" ] && /usr/bin/grep -a -q 'MISSING MARKERS' "$latest_extract"; then
      echo "  ! binary-extract: $(basename "$latest_extract") lists missing markers — re-anchor scripts/binary_skills_extract.py"
    fi

# ── Git ────────────────────────────────────────────────────────────

# Push all main workspace repos (also: `just -f ~/Projects/justfile push-all` from anywhere)
[group('git')]
push-all *args:
    bash scripts/git-push-all.sh {{args}}

[group('git')]
push-all-status:
    bash scripts/git-push-all.sh --status

# Top 20 most-changed files per repo (churn hotspots)
[group('git')]
churn-hotspots since="1 year ago":
    #!/usr/bin/env bash
    for repo in meta intel genomics selve skills; do
      results=$(git -C "$HOME/Projects/$repo" log --format=format: --name-only --since="{{since}}" \
        | sed '/^$/d' | sort | uniq -c | sort -nr | head -20 2>/dev/null)
      if [ -n "$results" ]; then
        echo "=== $repo ==="
        echo "$results"
        echo
      fi
    done

# Files most associated with fix/bug commits
[group('git')]
bug-hotspots since="1 year ago":
    #!/usr/bin/env bash
    for repo in meta intel genomics selve skills; do
      results=$(git -C "$HOME/Projects/$repo" log -i -E --grep="fix|bug|broken" \
        --name-only --format='' --since="{{since}}" \
        | sed '/^$/d' | sort | uniq -c | sort -nr | head -20 2>/dev/null)
      if [ -n "$results" ]; then
        echo "=== $repo ==="
        echo "$results"
        echo
      fi
    done

# Commit count by month per repo (velocity shape)
[group('git')]
velocity:
    #!/usr/bin/env bash
    for repo in meta intel genomics selve skills; do
      results=$(git -C "$HOME/Projects/$repo" log --format='%ad' --date=format:'%Y-%m' \
        | sort | uniq -c 2>/dev/null)
      if [ -n "$results" ]; then
        echo "=== $repo ==="
        echo "$results"
        echo
      fi
    done

# Search Rejected: trailers across all repos
[group('git')]
discarded:
    #!/usr/bin/env bash
    for repo in meta intel genomics selve skills; do
      results=$(git -C "$HOME/Projects/$repo" log --all --format='%C(yellow)%h%Creset %s%n  %b' --grep='Rejected:' -20 2>/dev/null | head -40)
      if [ -n "$results" ]; then
        echo "=== $repo ==="
        echo "$results"
        echo
      fi
    done

# ── Knowledge ──────────────────────────────────────────────────────

# Regenerate per-repo codebase maps + summary caches across 5 projects.
# Zero-API (--no-llm), idempotent (no git churn on unchanged repos). Scheduled
# daily 06:30 via com.agent-infra.codebase-map-refresh; run manually after large
# script changes. Supersedes pipelines/repo-index-refresh.json (orchestrator gone).
[group('knowledge')]
refresh-maps:
    scripts/refresh-codebase-maps.sh

# Regenerate the compact governance index from the canonical sources (GOALS.md,
# CLAUDE.md constitution, vetoed-decisions.md). Single source for curated-governance
# injection; consumers LOAD it, never re-state it. Deterministic
# (no git churn unless a source changed). `--check` fails if the on-disk copy is stale.
[group('knowledge')]
governance-index *args:
    uv run python3 scripts/build_governance_index.py --repo "$(pwd)" {{args}}

# Focused "Questions for you" VIEW over the human-gated stores (decisions-pending +
# steward-proposals) — the VIEW-not-STORE deliverable (ADR 2026-06-16-agent-question-
# convergence). Reads + filters + renders only; adds NO store (reversible by deletion).
# Also surfaced at SessionStart via act_drain's digest. `--json` = machine lane.
[group('knowledge')]
questions *args:
    uv run python3 scripts/questions_view.py --repo "$(pwd)" {{args}}

# Flag open steward proposals whose artifact already shipped (the 26/71 already-done
# lag, docs/audit/2026-07-06-steward-triage-*). Deterministic LOCATE only — read the
# cited source to DECIDE before `mv`-ing to implemented/; never auto-closes. Surfaced
# in the pulse tick drain phase. `--json` = machine lane.
[group('knowledge')]
steward-reconcile *args:
    uv run python3 scripts/steward_reconcile.py {{args}}

# Drain the stale question backlog — staleness is a defect to DRAIN, not a flag to
# display (MIDDLE_MANAGER harvest, plan 17d2a35c). Bare = work-list (llm: none);
# --dispatch = one read-only revalidation scout per stale item via scout_backends
# (llm: required), memo → docs/audit/<date>-stale-question-drain.md. Scouts recommend
# STILL-VALID|MOOT|SUPERSEDED; disposition stays human-gated.
[group('knowledge')]
questions-drain *args:
    uv run python3 scripts/questions_drain.py --repo "$(pwd)" {{args}}

# Find docs that may be stale after a correction — lexical scan for a term
# across the knowledge repos. Replaces propagate-correction.py's forward
# term-match leg (correction-sweep pipeline retired 2026-05-29).
[group('knowledge')]
propagate term:
    rg -n --type md "{{term}}" /Users/alien/Projects/personal/health/research /Users/alien/Projects/personal/health/entities/genes /Users/alien/Projects/agent-infra/research /Users/alien/Projects/intel/analysis || true

# Find unresolved correction/retraction blockquotes across the knowledge
# repos. Replaces propagate-correction.py's @correction-scan leg.
[group('knowledge')]
scan-corrections:
    rg -n '^>\s*\*\*(CORRECTION|RETRACTION|REVISED|UPDATE)\b' --type md /Users/alien/Projects/personal /Users/alien/Projects/agent-infra /Users/alien/Projects/intel || true

# Extract embedded skill/workflow prompts from the current Claude Code binary
# and show the diff vs the last extracted version. The inter-version prompt
# diff is an unpublished vendor changelog — run after each Claude Code update.
# Provenance: research/2026-06-12-vendor-binary-skill-archaeology.md
[group('knowledge')]
binary-skills-diff:
    uv run python3 scripts/binary_skills_extract.py
    @files=$(ls research/binary-extracts/*.md | tail -2); \
    set -- $files; \
    if [ "$#" -lt 2 ]; then echo "(single extraction — baseline)"; \
    else git --no-pager diff --no-index "$1" "$2" || true; fi

# Forced ranking of files most worth expensive review — focus-weighted commit
# frequency + size + near-dup + fan-in (code) / orphan-stale (md), import-cycle
# flag. Deterministic recall+ranking; read the top-N with max reasoning.
# Usage: just rank [repo] [--days N] [--top N]
# Provenance: research/2026-06-13-code-health-diagnostics-for-agents.md
[group('knowledge')]
rank *args:
    uv run python3 scripts/structure_debt_rank.py {{args}}

# ── Git-ecosystem leverage (survey 2026-06-19) ────────────────────

# Configure local merge drivers for THIS clone (idempotent; run once per clone).
# mergiraf = AST-aware merge (`brew install mergiraf`), paired with .gitattributes:
# auto-resolves structural conflicts, falls back to conflict markers when unsafe.
# The driver lives in .git/config (local, not shared) — this recipe is its repro.
[group('dev')]
setup-merge-drivers:
    git config --local merge.mergiraf.name "mergiraf AST merge driver"
    git config --local merge.mergiraf.driver "mergiraf merge --git %O %A %B -p %P -l %L"
    @echo "configured: mergiraf (AST, code+structured) + built-in union (append-only ledgers) — see .gitattributes"

# Binary-search history to the commit that regressed a metric — the ACTIVE half of
# "the git log is the learning". <cmd> exit!=0 = bad (an eval, or arc-agi's
# loop/heretic_audit.py). For slow evals, memoize results per commit-hash.
# Usage: just bisect-regression <good-rev> <bad-rev> <cmd...>
#   e.g. just bisect-regression HEAD~20 HEAD 'uv run python3 some_eval.py'
[group('dev')]
bisect-regression good bad +cmd:
    git bisect start {{bad}} {{good}}
    -git bisect run {{cmd}}
    git bisect reset
