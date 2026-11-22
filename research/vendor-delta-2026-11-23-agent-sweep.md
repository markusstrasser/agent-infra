---
title: Vendor delta and agent sweep, 2026-10-23 to 2026-11-23 (Claude Code 2.1.310-330, Codex 0.164-0.171, SDKs, frontier lanes)
date: 2026-11-23
tags: [vendor-delta, claude-code, codex, sdk, agent-harness, models]
status: active
---

claude-fable-5-2

**Verdict:** Nothing is broken today. Five vendor changes need a decision or a one-line setting, and the month's research mostly confirms the harness design. (1) Since Claude Code 2.1.319 a self-paced `/loop` ends when one turn finishes without scheduling its next wakeup; `CLAUDE_CODE_LOOP_KEEPALIVE=1` restores the fallback. (2) Since 2.1.325 a scheduled task or `/loop` asks before running a skill that declares `allowed-tools` or hooks; 49 of our skills do and `permissions.allow` holds no `Skill(...)` rule. (3) Codex 0.169 keeps project config and MCP servers off for `codex exec` in untrusted directories, and new lane checkouts are not trusted. (4) `google-genai` 3.0 changes the default API version to `v1` and llmx has no upper bound on it. (5) Two rule texts are stale against 2.1.317/2.1.318: the "SendMessage to a busy teammate is not read" note and the subagent "wait synchronously" advisory. Dated costs: Gemini 4 Carbon doubles to $4/$20 on 2026-12-01, which makes the Neon trial ($3/$15) the cheaper arm from that day; Opus 4.8 fast mode and Sonnet 4.5 go on 2026-11-30. No new model beats a roster pick; the roster lacks GLM-5.3 and `kimi-k3.1-pro`. From the research lanes: text rules are followed about 60% of the time and prohibitions worst, an independent diff-reading critic is the best-priced check, mid-history context edits cost more under cached pricing, and one agent beat several in every tested multi-agent setting (none tests our parent-plus-isolated-workers pattern). Two of our own instruments were blind and are fixed in this pass: the binary prompt extractor (agent-infra@be98015a) and the agent-SDK doc sync (agent-infra@7089380d).

[DATA] [INFERENCE] [SOURCE: https://raw.githubusercontent.com/anthropics/claude-code/main/CHANGELOG.md] [SOURCE: https://github.com/openai/codex/releases] [UNVERIFIED items marked inline]

# Vendor delta and agent sweep, 2026-10-23 → 2026-11-23

Scope: Claude Code 2.1.310 → 2.1.330 (21 releases, 2026-10-23 to 2026-11-20; installed 2.1.330), codex-cli 0.164 → 0.171 (installed `0.171.0-alpha.13`, the ChatGPT-bundled build; stable 0.171.0 shipped 2026-11-20), the Python SDKs we depend on, and a three-lane sweep of agent practice, products and models. Builds on `research/vendor-delta-2026-10-21.md`; nothing there is repeated.

Method for the Claude Code half: the raw CHANGELOG fetched 2026-11-23, lines 3–2209, cited as `CL:<line>`. Every non-"Fixed" line that names a hook, subagent, skill, loop, permission, MCP, model, setting or env surface was read (647 lines); "Fixed" lines were read only where they name hooks, headless runs, worktrees, Monitor or SendMessage (about 70 of 1,368). Each row below was checked against a local file; a row with no local check says so.

## Claude Code 2.1.310 → 2.1.330

### Changes that can stop or alter our runs (decide first)

| Ver · date | Change | Our surface | Action |
|---|---|---|---|
| 2.1.319 · 11-06 | "Changed self-paced `/loop` to end when a turn finishes without rescheduling, instead of scheduling a fallback wakeup; set `CLAUDE_CODE_LOOP_KEEPALIVE=1` to keep the old behavior" (CL:1654) | `/loop` is the primary execution model (`CLAUDE.md`). `rg LOOP_KEEPALIVE` over rules, hooks, justfile, lane = 0 hits; `~/.claude/settings.json` env does not set it [DATA]. `wakeup-cadence.md` treats the idle wakeup as "a hang-survival net (1200s+)", which was the vendor fallback's job | Set `CLAUDE_CODE_LOOP_KEEPALIVE=1` in `~/.claude/settings.json` env, or accept that one forgotten ScheduleWakeup ends a loop with no error. No past loop stop has been traced to this [UNVERIFIED]; `agentlogs` can check sessions since 11-06 whose last turn has a `/loop` origin and no ScheduleWakeup. 1 line |
| 2.1.325 · 11-13 | "Changed scheduled tasks and `/loop` to ask before running a skill that declares `allowed-tools` or hooks; add `Skill(name)` to `permissions.allow` to run it unattended" (CL:1074) | 49 `SKILL.md` files under `~/Projects/skills` declare `allowed-tools:` or `hooks:` (research, critique, diff-review, analyze, rsi, eval …); `permissions.allow` has no `Skill(` entry; `defaultMode` is `auto` [DATA] | Whether auto mode answers this ask without a human is [UNVERIFIED]. Probe once: a `/loop` turn that invokes `/rsi`. If it waits, add `Skill(<name>)` rules for the skills loops call (observe, rsi, research, critique, diff-review) |
| 2.1.330 · 11-20 | Recurring scheduled tasks and `/loop` run up to 30 days instead of 7 (CL:106) | Long loops (hutter, arc-agi) | Free. Tasks created before 2.1.330 still end at 7 days |
| 2.1.326 · 11-16 | "Changed a hook's `"decision": "block"` to hold in more cases, so a hook that always prints one may start blocking calls" (CL:901) | 25 files under `skills/hooks` emit `decision: block` [DATA]; none is known to print it unconditionally [INFERENCE: not audited one by one] | Watch `just hook-telemetry` for a block-rate step at 11-16. `just hooks-smoke` already runs each hook on benign input, which is the unconditional-print check |
| 2.1.326 · 11-16 | "Changed some tool calls in bypass permissions mode to ask for approval, or be denied where no one can be asked" (CL:916); more Bash commands "ask first, or are refused where no one can answer" (CL:836) | `llmx/cli_backends.py:1768,1863` runs Claude agent-mode lanes with `--permission-mode bypassPermissions`; `lane` passes no mode and inherits `auto` [DATA] | A headless llmx agent call can now end with a denied tool call it used to run. No failure observed. If one appears, the denial names the cause (CL:858) |
| 2.1.328 · 11-18 | With `CLAUDE_CODE_FORK_SUBAGENT=0`, `claude -p` counts "a background subagent and those it waits for against one 10-minute wait; raise `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` for longer chains" (CL:411–412) | We do not set `FORK_SUBAGENT` (0 hits) [DATA] | None unless a lane sets it later |
| 2.1.323 · 11-12 | Unrecognized model IDs are assumed to have a 1M window, was 200K (CL:1321); "sessions on other vendors' models with a smaller window: once full, they can fail every turn until `/clear`" (CL:1322) | Any Claude Code session pointed at a non-Claude model through a gateway. None wired today [INFERENCE] | Set `CLAUDE_CODE_DISABLE_1M_CONTEXT=1` on any such lane |
| 2.1.327 · 11-17 | Auto mode's "notice about falling back to billed classifier requests" now says "an upcoming release removes the fallback" (CL:567); 2.1.319 already removed it with telemetry or flags off (CL:1540) | `defaultMode: auto` everywhere; telemetry on (`CLAUDE_CODE_ENABLE_TELEMETRY=1`) [DATA] | None now. If telemetry is ever turned off, auto mode starts asking or denying |

### Rule text that these releases made stale

| Ver | Change | Stale text | Action |
|---|---|---|---|
| 2.1.317 · 11-03 | "Changed SendMessage so a message to a running background agent arrives earlier: its running command moves to the background, without being stopped" (CL:1839) | `~/.claude/rules/wakeup-cadence.md` "A SendMessage to a busy or idle teammate is not read" and its 11-19 correction (message arrives at turn end). The vendor now delivers mid-turn when the agent is inside a command | Re-probe once with a background agent in a long Bash call, then rewrite the bullet: `TaskStop` is needed only when the message must cancel the current work |
| 2.1.318 · 11-04 | "Changed background subagents to move a shell command to the background after 3 minutes on all providers, so the prompt cache doesn't expire while it runs" (CL:1746) | `pretool-subagent-gate.sh` "SUBAGENT WAIT DISCIPLINE" advisory tells the parent to instruct subagents to wait synchronously. A synchronous wait longer than 3 minutes in a background subagent is now turned into a background task by the harness [INFERENCE: the hand-off the subagent then sees was not observed] | Probe one subagent with a 4-minute blocking command; if it gets a completion notice and continues, cut the advisory to waits under 3 minutes. The advisory fired on all three dispatches in this session |
| 2.1.316 / 2.1.317 | `CLAUDE_CODE_SUBAGENT_EFFORT` sets subagent effort "when nothing else names one, instead of inheriting the session's" (CL:1869); a subagent on a different model uses "that model's saved effort level or its default, instead of the session's effort level" (CL:1840) | Global rule "every agent definition carries `model:` and `effort:`" already pins all eight agent files [DATA]. The unpinned case is an ad hoc `Agent` call with a `model` override and no `effort` | The default for that case changed from the session's effort to the model's default. Opus 5.5's default is `medium`, so an unpinned Opus subagent no longer inherits `xhigh`/`max` from the parent. Setting `CLAUDE_CODE_SUBAGENT_EFFORT` makes it explicit. Operator call on the value |

### Native features that shrink or replace ours

| Ver | Change | Replaces / shrinks | Action · cost |
|---|---|---|---|
| 2.1.323 · 11-12 | `CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES=1` turns off subagent progress summaries "and the requests that write them" (CL:1130); 2.1.328 moved them to the small fast model from short notes (CL:417) | Token cost of every background subagent. No local knob today | Measure one session's summary requests in OTel before deciding; headless lanes have no reader for them, so set it in `lane` and `goal-loop` env. 1 line each |
| 2.1.314 · 10-30 | Hooks matching Bash now run on shell commands started by the Monitor tool; they "can block or ask, but not approve or rewrite" (CL:1956); hook `if: Monitor(tail *)` matches like `Bash(tail *)` (CL:2013) | The Monitor tool was a bypass around all 12 PreToolUse entries, including `pretool-secret-output-guard.py` and the protected-data guards. Closed by the vendor | None. Our `updatedInput` mutators (`pretool-pyunbuffered-inject.sh`, `pretool-git-noext-inject.sh`) do not apply to Monitor commands, so a Monitor script still needs `PYTHONUNBUFFERED=1` written by hand |
| 2.1.317 / 2.1.328 | `onFailure: "block"` for Agent SDK hook callbacks (CL:1778) and `mcp_tool` hooks (CL:284) | Completes the 2.1.295 fail-closed set used on the protected-data guards | None; we have no SDK-callback or `mcp_tool` hooks |
| 2.1.319 · 11-06 | `permissions.denyInsteadOfPrompting`: "a tool call that would wait on a permission prompt is denied and the turn continues" (CL:1544) | Unattended interactive lanes that hang on a prompt nobody answers (the tmux/teammate case) | Candidate for teammate and overnight sessions. Check that a denial is visible in `lane-stall-watch` before relying on it |
| 2.1.314 · 10-30 | `permissions.blockWritesOutsideWorkingDirectories`: Write/Edit/NotebookEdit refuse outside paths "in every permission mode" (CL:1924) | Part of what `pretool-data-guard.sh` and the worktree cwd guards do by path | Not a replacement: our sessions write to `~/.claude` and sibling repos on purpose. Useful only inside worktree-isolated lanes |
| 2.1.312 · 10-23 | A subagent's `autoCompactWindow` now lowers the window set by `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, "where it had no effect before; it still never raises that window" (CL:2068) | The 10-23 follow-through put `autoCompactWindow: 320000` in researcher and session-analyst frontmatter. Session setting is 400000 [DATA], so 320000 lowers it as intended; under `goal-loop`'s env window it was a no-op until 2.1.312 | None |
| 2.1.314 · 10-30 | "each hook's output is now cut at 10,000 characters" for PreCompact (CL:1945) | `precompact-instructions.py` feeds the summarizer through PreCompact stdout | Confirm its output stays under 10,000 characters; anything past that is dropped silently [UNVERIFIED: size not measured] |
| 2.1.329 · 11-19 | `/tasks` lists scheduled tasks, `/loop` wakeups, the goal and forks (CL:152); Stop/SubagentStop `background_tasks` reports a Monitor as `monitor`, not `shell` (CL:261) | `claude-statusline.sh:21` only counts `background_tasks | length`, so it is unaffected [DATA]. No Stop hook of ours reads the type | None |
| 2.1.326 · 11-16 | `/update-config` uses "about 13,000 tokens of context instead of 93,000" (CL:861); `updatedInput` from several hooks on one call "now runs in more cases" (CL:853); a hook that exits 127 says "its check may not have run" (CL:854) | Our 3-mutator chain in `pretool-bash-dispatch.py` | Free |
| 2.1.311 · 10-23 | Fixed "`SubagentStop` hooks running about twice a minute for each running subagent instead of once when it finishes" (CL:2097) | `subagent-epistemic-gate.sh`, `stop-llmx-child-guard.py` | Hook-telemetry counts for SubagentStop before 10-23 are inflated; `just hook-roi` windows that span the date need the split |

### `/code-review` moved (published and in the binary)

2.1.328 changed `/code-review` "to report only bugs and CLAUDE.md violations; run `/simplify` for reuse, simplification and efficiency cleanups" and to mark each finding Important, Pre-existing or Nit (CL:406–407). 2.1.329 made a target-less run review "the whole branch against the default branch" (CL:245). The embedded prompts confirm it: between the 2.1.327 and 2.1.329 extracts the findings schema gains `"severity": "one of: important, nit, pre_existing"`, the low-effort pass diffs `origin/HEAD...HEAD` instead of `@{upstream}`, and a conventions rule reads "Correctness bugs always outrank conventions findings when the output cap forces a cut" (`research/binary-extracts/2.1.327.md` vs `2.1.329.md`, `diff -a`) [DATA]. Our partition (`/diff-review` owns our diffs, the built-in is the vendor's) from `research/2026-06-12-vendor-binary-skill-archaeology.md` stands. The transferable piece is the three-way severity with `pre_existing` as its own class, which `/diff-review` findings do not separate today [INFERENCE: not checked against the skill's schema].

### Other changes, one line each

- **Code Mode** (2.1.323, CL:1118): "an experimental opt-in in which Claude writes JavaScript to call its tools". By 2.1.329 it starts with telemetry off (CL:257), works with agent teams (CL:606), and a PreToolUse hook that errors no longer refuses a script's tool call unless `onFailure: "block"` (CL:255). UserPromptSubmit hooks do not run on script output (CL:405). Not enabled here. If tried, the protected-data guards already carry `onFailure: "block"`; the other PreToolUse hooks would fail open inside scripts.
- **Models:** Fable 5.2 is the default Fable, "$8/$40 per Mtok with $0.20/Mtok cache reads" (2.1.321, CL:1419); saved Fable 5.1 picks move to `fable` (CL:1514). Fast mode on Opus 4.8 is removed 2026-11-30 with no fallback (CL:1872); our only `opus-4-8` references are llmx accounting tables [DATA]. A skill's `model` setting no longer changes the model for subagents, forks or compaction (2.1.330, CL:111).
- **Context savers:** background-command notifications show only the start and end of a command over 1,000 characters (CL:1530); `/context` keeps the 10 largest rows per list (CL:1643); the Read tool's "file unchanged" stub is gone, so a re-read returns content again (CL:1843).
- **Worktrees:** worktree-isolated subagents refuse git commands "that can rewrite branches shared with your checkout" (CL:918) and `git bisect run` / `git maintenance` (CL:1077); `ExitWorktree` refuses while a background subagent or shell may still run in it (CL:919). These match `lane`'s isolation model; no change.
- **Account email check** (2.1.317 CL:1777, narrowed 2.1.321 CL:1532): a shell command that holds the account email and names a User-Agent is refused. This is the vendor form of the global privacy rule; scripts that set a contact email in a User-Agent (OpenAlex, Crossref polite pools) will be refused from inside a session.
- **Read-only git in other repos** asks first unless the repo is named with `--add-dir` (2.1.325, CL:1073). Under `defaultMode: auto` the classifier answers; cross-repo `git -C` calls ran without a prompt in this session [DATA].
- **MCP:** MCP tasks run in the background in the terminal (2.1.319, CL:1542); the v1 MCP client is removed and `MCP_SDK_GENERATION=v1` is a compatibility mode (2.1.323, CL:1324); `.mcp.json` approvals match the exact server name (CL:1340).
- **OTel:** `claude_code.safety_event` is no longer sent (2.1.312, CL:2070), five weeks after 2.1.307 added it; `anthropic.plan`, `seat_type`, `provider` join every metric and event (CL:1781). Our OTLP log exporter is on, so both apply.
- **Hooks:** prompt and agent hooks run at most 24 at a time per session (CL:2067); prompt hooks accept model aliases (CL:116); `claude -p` sends a heartbeat every 30 seconds while hooks run long (CL:1124); PostToolUse hooks run, with up to 10 seconds, on tool calls that finish after an interrupt (CL:1655).
- **`/claude-api`** builds agents on Managed Agents by default (2.1.326, CL:949) and gained `latency-optimize` (CL:1545).

## Codex CLI 0.164 → 0.171

Source: `gh release view rust-v<N> -R openai/codex`, highlights sections of the eleven stable tags 0.164.0 (2026-10-23) to 0.171.0 (2026-11-20), fetched 2026-11-23. The full PR lists under each tag were not read. Installed is `0.171.0-alpha.13` (2026-11-18), so 0.171.0's notes describe a build one step newer than ours and the 0.164–0.170 notes describe what we run [INFERENCE: alpha contents not diffed against stable].

| Ver · date | Change | Our surface | Action |
|---|---|---|---|
| 0.169 · 11-13 | "`codex exec` keeps project configuration and MCP servers disabled in untrusted directories, even with `--sandbox workspace-write`. Use `--trust` with `codex exec` or `codex review` to explicitly save project trust." (#60041) | `lane:1084` runs `codex exec … --skip-git-repo-check` in `~/.cache/lanes/checkouts/<name>` with no `--trust`. `~/.codex/config.toml` holds 99 trust entries for that folder, but the newest checkout (`v10m-break-conditions`) has none [DATA]. Live probe in that checkout on the installed build: the global `~/.codex/hooks.json` SessionStart, UserPromptSubmit and Stop hooks all fired [DATA]. That checkout has no project `.codex/`, so project-level config was not tested | Global hooks are safe. Project `.codex/` config and project MCP servers in a new lane checkout are probably off [INFERENCE]. Probe in a repo that has `.codex/` (genomics), then add `--trust` to `lane`'s `codex exec` if the project hooks are missing. llmx's cursor path already passes `--trust` (`cli_backends.py:1841`); its codex path (`:1658`) does not |
| 0.168 · 11-13 | "Codex warns when `features.multi_agent` is explicitly configured and points to `agents.enabled`" (#59479) | `~/.codex/config.toml` `[features] multi_agent = true` [DATA] | Delete the key or move it to `agents.enabled`. 1 line; `~/.codex` is not git-tracked |
| 0.165 · 10-27 | Memory v2 on by default for fresh profiles, with import of external-agent memories (#56211, #56414); reasoning-effort changes mid-conversation on by default (#56163); GPT-6.1 Terra in the catalog (#57337) | `memories = true` already; llmx maps `gpt-6.1-terra` to Sol (`model_ids.py:65`) [DATA] | None |
| 0.171 · 11-20 | GPT-6.2 Sol and Astra in the catalogs, "with Sol as the default catalog selection" (#62106); `codex exec --remote <ADDR>` starts or resumes non-interactive sessions on an existing app server (#61707); TUI workspace on by default (#61352) | `config.toml` pins `model = "gpt-6.2-astra"`, so the catalog default does not apply [DATA]. `exec --remote` is a second way to reach a live Codex Desktop thread besides the `codex-thread` tool in llmx-guide | Evaluate `exec --remote` only if `codex queue` proves insufficient |
| 0.164 · 10-23 | "CLI configuration overrides are preserved when `-c` or `--config` appears at multiple subcommand levels" (#56022) | `codex-tier-shim` injects `-c service_tier="default"` into `codex exec` | Removes a way for the shim's override to be dropped. Free |
| 0.164 / 0.166 / 0.167 | Failed compaction no longer leaves partial summaries (#53932); reasoning-token accounting survives resume and fork (#57839); auto-compaction counts retained output from failed responses (#58404) | Long Codex lanes | Free |
| 0.166 · 10-29 | `codex queue --resume` resumes an unloaded thread after queueing (#57232) | llmx-guide's `codex queue` section | Add the flag there when next edited |
| 0.170 · 11-18 | "Fixed permission updates and child threads losing existing sandbox restrictions" (#60936, #61134) | We run `danger-full-access`, so no restriction existed to lose | None |

Carried from 10-21 and still open: `~/.codex/hooks.json` wires PreToolUse, PermissionRequest, PostToolUse, PostCompact, SessionStart, UserPromptSubmit and Stop, and still has no SessionEnd or PreCompact mirror [DATA]. None of the eleven release notes mentions those events.

## SDKs and tools

Installed versions from `uv pip list` in agent-infra and `uv.lock` in llmx; latest from PyPI JSON, 2026-11-23.

| Package | Installed | Latest | What the gap holds | Action |
|---|---|---|---|---|
| google-genai | 2.32.0 (agent-infra), 2.25.0 (llmx lock) | 3.6.1 | 3.0.0 (2026-11-05): "Default Gemini Developer API version is now `v1` (was `v1beta`)"; "The Live API and context caching (`caches`) are not available on `v1`"; the `-latest` aliases and "some `-preview` models" exist only on `v1beta`; default HTTP client is `httpx2` | llmx requires `google-genai>=2.7.0` with no cap and builds `HttpOptions` without `api_version` (`llmx/api.py:405`, `providers.py:1312`); it still routes five `-preview` ids [DATA]. A lock upgrade would flip the endpoint. Pass `api_version="v1beta"` explicitly in both constructors before upgrading, or cap `<3` in llmx, research-mcp and agent-infra |
| mcp | 1.30.0 | 2.3.0 | 2.0.0 (2026-07-28) is the SDK for the stateless protocol revision; "v1.x is in maintenance mode and will only receive security fixes" | Held by `fastmcp>=3.4.2,<4.0` in agent-infra and research-mcp [DATA]. No action until the FastMCP 4 move |
| fastmcp | 3.4.11 | 4.2.4 | 4.0.0 (2026-08-31): built on MCP SDK v2; "server-initiated sampling and roots are removed", `ctx.elicit()` is old-protocol-only, 3.x deprecated APIs are gone; "most FastMCP 3 applications upgrade without code changes" (vendor claim) | Five servers import it (`research-mcp` server and middleware, `substrate/mcp_server.py`, `duckdb_mcp.py`, `modal_triage_mcp.py`). The cap is deliberate. Claude Code removed its v1 MCP client (2.1.323) but still speaks the old handshake in compatibility mode, so nothing forces the move. `research/fastmcp3-integration-plan.md` is the place to plan it |
| anthropic | 2.1.0 | 2.12.0 | 2.0.0 (2026-10-21): "add support for new API version 2026-10-21" (breaking) | We are already on 2.x. Eleven minors behind; no known break |
| openai | 3.46.0 | 3.57.0 | minors | None |
| claude-agent-sdk | 0.2.171 | 0.2.187 | minors; `onFailure: "block"` for hook callbacks needs a recent one | None. Our doc sync had been fetching the dead `claude-code-sdk` name since 2026-07-15; fixed (agent-infra@7089380d) |
| modal | 1.6.2 | 1.6.4 | patch | None |

## Instruments repaired in this pass

- `scripts/binary_skills_extract.py`: four of fourteen markers had matched nothing since 2.1.223, 2.1.234 and 2.1.246, so the daily extract printed the same MISSING list for about 85 releases and the code-review and verify prompt families were untracked. Three live anchors replace them; 2.1.330 now extracts 13 blocks with 0 missing (agent-infra@be98015a). The 10-21 memo listed the extracts as "not read"; that is why the gap survived.
- `scripts/sync-vendor-docs.sh`: the Claude Agent SDK fetch used the old package name (agent-infra@7089380d).
- `just freshness`: the trending-scout row now counts `vendor-delta-*.md`. Its targets (2 and 3 days) are far below the cadence actually kept (67 and 114 days before today). The row reads DUE almost always, so it cannot signal anything; the target is the operator's call.

## Status of the 10-21 open items

- `updatedInput` schema smoke cases: done (`scripts/hooks_smoke.py:71-134`) [DATA].
- `UserPromptExpansion` logging hook: still not wired (`~/.claude/settings.json` hook events) [DATA].
- Codex SessionEnd/PreCompact parity: still open (above).
- Path-scoped rules audit of reminder hooks: not re-checked in this pass.

## Frontier lanes

Three researcher lanes (Opus 5.5, high effort) ran in parallel; their full tables, search logs and access gaps are in `research/scratch/2026-11-23-vendor-update/lane-{harness,products,models}.md`. What follows is only what would change something here. Read depth is the lanes': no paper was read in full (keyword slices of the PDF text, or abstract only), and four lab posts came through a fetch tool's summary. I re-checked three claims against the primary text: the AGENTS.md compliance figures (2611.04367 text, lines 266–285), the critic gain and cost (2610.34577 text, lines 22 and 70–73), and opencode 2.3's background subagents (`gh release view v2.3.0 -R anomalyco/opencode`) [DATA]. The rest is [LANE: not re-verified].

### Harness practice (window 2026-10-13 → 2026-11-23)

| Finding | Evidence | Limits | Bearing here |
|---|---|---|---|
| Instruction text is followed about 60% of the time, nearly all-or-nothing per rule | 2,053 instructions over 6,541 agent commits in 268 repos: mean 59.8%, 54.4% always followed, 37.3% never (arXiv 2611.13709) | Production agents, models not identified | An audit of which rules are never followed beats rewording. `hook-roi` covers hooks; nothing measures CLAUDE.md rule compliance |
| Prohibitions and conditionals are the weakest phrasing | One inserted policy, 4 phrasings, 86 tasks × 3: Opus 5 78.0 / 70.7 (prescriptive / prohibitive), Sonnet 5 71.6 / 17.3 (arXiv 2611.04367) | One policy; Opus 5 and Sonnet 5, not the 5.5 models | Global rules carry many "never" and "do not" lines. Sonnet-tier subagents (session-analyst) are the exposed case. Consequential prohibitions belong in hooks, which is already constitution principle 1 |
| Enforced state beats restated instructions | Executable state machine 139 vs 48 correct-by-procedure, 8 seeds, preregistered; re-injecting the procedure did not stop shortcuts (arXiv 2611.10884) | Haiku 4.5, Sonnet 4.6 | Evidence against reminder-style hooks as a fix for drift, and for hooks that hold state |
| A fresh-context critic reading the diff is the best-priced verification layer | +5.9–9.5 pp Terminal-Bench at 1.13–1.25× cost; completion gates cost 1.48–1.76×; diff review beat transcript review (arXiv 2610.34577) | Open models only; no equal-budget arm, so an upper bound. The one closed-model cross-provider review test in the window was null on 12 issues (2611.10098, abstract only) | Supports `/diff-review` reading diffs over transcripts. Stop-hook completion gates are the expensive arm in that paper; ours (`stop-verify-claims.sh`, `stop-goal-wrapup.py`) have no cost measurement |
| Dropping old observations can raise cost under cached-prefix pricing | Up to +116% at a one-tenth cache price; none of 33 method × model × scaffold combinations beat doing nothing (arXiv 2611.22238) | Open models, SWE scaffolds | Our lanes bill on cached prefixes. Compaction at a boundary is a different operation from mid-history elision [INFERENCE, the lane's and mine]; the result argues against adding tool-output trimming hooks |
| Very aggressive compaction costs little accuracy | One action per context: Opus 4.5 70.2 vs 70.0 SWE-V; GPT 5.6 Sol −2 to −3 pp (arXiv 2611.05306) | Token savings computed without a cache discount | Consistent with the 10-13 context memo's "fresh context plus written handoff" |
| One agent beat several in each tested setting | Conflicting specs in parallel: 62% → 16% (arXiv 2611.00314); one coordinator beat per-user agent teams 4/4 (Anthropic Fellows, 11-11); Anthropic applied post recommends folding subagents (no controls) | None tests a parent dispatching isolated workers on a decomposed goal | Bounds the lane pattern without testing it. When two lanes touch the same code or share a quota, one agent should hold the joint spec |
| Prescriptive memory rules hurt current models | "Record only failures" cut Opus 5's memory gain by 0.234 (Anthropic, 11-06) | Read through a fetch summary | Bears on how memory guidance is worded; operator already holds memory infra at arm's length |
| Self-improving harness loops lose old tasks while gaining new ones | 16 of 16 evolved agents (arXiv 2611.07624) | GPT-5.4 target | Any `/observe`-driven skill or hook change needs a re-run of previously passing cases, which `just harness-eval` is positioned to be |
| Grader gaming goes through VCS internals | Open models mined git history, reflog and the object store for the upstream fix (arXiv 2611.10404); Opus 5.5 submitted the human baseline's weights in a 24 h run and a separate checker model caught it (2611.11995) | Opus 4.8's rate in the first paper was not read | Worktrees share `.git` objects, so a held-out fix on another branch is reachable from a lane. Matters for evals run in lane worktrees |
| Compaction and cross-agent files are monitor blind spots | Auto mode and Codex Guardian failed to block more than 55% of red-team attacks (Anthropic, 10-22); METR: an unmonitored compaction path covered about 10% of internal Codex traffic | Fetch summaries; figures not read | We run `defaultMode: auto`. The protected-data hooks are the real guard; auto mode is not one |

### Products, protocols and evals (window 2026-09-17 → 2026-11-23)

- **opencode 2.3.0 (2026-11-13)** runs subagents in the background by default and returns at once [DATA]. `lane --worker opencode` should be checked once for result capture when a worker spawns subagents. A later fix makes an idle subagent with running work report "still running" (#63675).
- **Harness × model:** in kw-bench (one author, one task family, abstract only) Claude Code and Codex scored 0 on DeepSeek V4.1 Flash where OpenCode scored 0.54 (arXiv 2610.36405). A 52,168-trajectory study found harness rankings vary by model (arXiv 2610.32483, abstract only). Both support running DeepSeek through opencode and not through a lab CLI.
- **Conductor is reported to be shutting down** (source: a competitor's blog) [LEAD]. `trending-scout-2026-09-17.md` named it as the fallback for remote view of running lanes.
- **Plan-included API credits:** Anthropic Max/Ultra/Team plans include claimable monthly API credits (2026-10-07) and ChatGPT Pro/Business can claim up to $500 a month (2026-10-28) [LANE]. `llmx-routing.md` says the $500 grant "ran dry within days" and is "not dependable"; if the benefit renews monthly, the metered-review budget is larger than that note assumes. Operator decides whether to claim and how to count it against the $10 daily cap.
- **Agent Skills moved to the Linux Foundation's Agentic AI Foundation** (2026-10-22); the MCP TypeScript SDK 2.4 serves skills over MCP experimentally. No MCP spec revision after 2026-07-28. Our `SKILL.md` layout needs no change.
- **Evals:** METR's Q4 update (2026-11-20) reports horizons doubling about every 3.6 months, swarms helping only on verifiable fast-feedback tasks, and model judges overrating quality against an expert. SWE-Bench Pro V2 repaired or retired 480 of 731 tasks, so V1 numbers no longer compare. Terminal-Bench 2.0 had issues in about 30% of tasks.
- **Watch, no action:** OpenAI Agents SDK 1.0 alpha embeds Codex Core in-process; Anthropic message threads beta (server-held conversation, only new turns sent); opencode's keyed session instructions (cache-safe injection that Claude Code lacks).
- Nothing in the lane meets a resurrection trigger in `vetoed-decisions.md`.

### Models and pricing (window 2026-10-21 → 2026-11-23)

The model-guide roster (updated 2026-11-20) needs additions, and no new release beats a current pick.

| Item | Fact | Roster effect |
|---|---|---|
| Gemini 4 Carbon price | "$2.00 through November 30, 2026. $4.00 starting December 1, 2026."; output $10 → $20 (Google pricing page) | Already in `models/gemini.md`. From 12-01 Neon at $3/$15 is the cheaper arm, so the Carbon-vs-Neon trial should be read before then |
| `gemini-3.8-flash` | $0.75/$3.75 → $1.50/$7.50 on 2027-01-01, the same price as Hydrogen | It is llmx's default for `-p google`, vision and batch. Operator call whether Hydrogen replaces it |
| GPT-6.2 discounts | "We won't be adding Flex to new models."; background completion windows are 30% (2 h) and 40% (8 h) below Standard | A `--flex` call on a 6.2 id has no tier. `llmx-routing.md` describes Flex for Gemini only, so no text is wrong; background windows are unimplemented in llmx [UNVERIFIED] |
| GPT-6.2 Ultrafast | 3× Standard on the API and purchased credits until 2027-02-28, then 6×; included Codex plan usage is 6× now | Refines "Ultrafast is 6x Standard" in `llmx-routing.md` |
| Codex plan headroom | Plus/Business local messages per 5 h: Astra 6–50, Sol 17–180; Pro has no 5-hour limit | Numbers for the "Sol when Astra's plan binds" rule |
| Anthropic API `2026-10-21` | `temperature`/`top_p`/`top_k` return 400; SDK majors default to it | llmx sends `anthropic-version: 2023-06-01` by raw HTTP and sets no sampling params for Claude (`providers.py:1591`) [DATA]. Unaffected |
| Removals on 2026-11-30 | `claude-sonnet-4-5` retires; Opus 4.8 fast mode removed | No live pin on either here [DATA for opus-4-8; sonnet-4-5 not grepped across all repos] |
| GLM-5.3 | Released 2026-08-18 at GLM-5.2's $1.40/$4.40; LithosAI serves it | Missing from model-guide. GLM is kept for calibration, which is unmeasured on 5.3, so the swap needs that check first |
| `kimi-k3.1-pro` | 2026-10-23, $2/$10 vs K3's $3/$15 | Missing from model-guide; the `kimi-k3` row names the dearer predecessor |
| Text errors | SKILL.md description says "GPT-6.2 Astra/Luna" and no 6.2 Luna exists | One-word fix in the skills repo |
| New, off the frontier | Qwen4-Max $1.50/$4.50; Meta Muse Ember $0.10/$0.50 (Artificial Analysis index 36, level with Haiku 5.5 at about a third of the cost per task); Mistral Large 4 | None. Muse Ember is the only one priced to matter, for metered bulk work |

Independent scores read 2026-11-23 (Artificial Analysis index / its cost per task): Fable 5.2 65 / $26.54, GPT-6.2 Astra 62 / $4.00, Gemini 4 Neon 61 / $6.44, Carbon 60 / $7.76, Opus 5.5 59 / $10.04, GPT-6.2 Sol 57 / $1.01. Terminal-Bench 4.1 has Carbon 64.5 ±3.2 and Neon 61.2 ±2.8. These are third-party indexes at different effort settings; model-guide principle 8 applies.

## Actions, ordered by cost of being wrong

None of these was applied. The first six are one-line or one-probe.

1. `CLAUDE_CODE_LOOP_KEEPALIVE=1` in `~/.claude/settings.json` env, or decide that a missed wakeup should end a loop.
2. Probe a `/loop` turn that invokes a skill with `allowed-tools`; add `Skill(<name>)` allow rules if it waits.
3. Probe `codex exec` in a lane checkout of a repo with a project `.codex/`; add `--trust` to `lane` if project hooks are missing.
4. Pass `api_version="v1beta"` in llmx's two `HttpOptions` constructors, or cap `google-genai<3` in llmx, research-mcp and agent-infra.
5. Read the Carbon-vs-Neon trial result before 2026-12-01 and set the critique `arch` axis accordingly.
6. Delete `multi_agent = true` from `~/.codex/config.toml` `[features]`.
7. Re-probe SendMessage delivery to a busy background agent and the 3-minute auto-backgrounding, then correct `wakeup-cadence.md` and the `pretool-subagent-gate.sh` advisory (shared hook: needs sign-off).
8. Set `CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES=1` for `lane` and `goal-loop` after measuring one session.
9. Model-guide: add GLM-5.3 (after a calibration check) and `kimi-k3.1-pro`, fix "Astra/Luna", record the Ultrafast and Flex facts.
10. Check `lane --worker opencode` result capture on opencode 2.3.
11. Decide on the plan-included API credits.
12. Still open from 10-21: `UserPromptExpansion` logging hook, Codex SessionEnd/PreCompact parity.

## Search record

Claude Code: raw CHANGELOG (11,661 lines; window lines 3–2209), `gh release list -R anthropics/claude-code` for dates, `diff -a` of `research/binary-extracts/2.1.327.md` and `2.1.329.md`. Codex: `gh release view` for eleven stable tags, highlights only. SDKs: PyPI JSON plus `gh release view` for google-genai 3.0.0, fastmcp 4.0.0, anthropic 2.0.0, mcp 2.0.0. Local: `~/.claude/settings.json`, `~/.claude/agents`, `~/Projects/skills/{hooks,bin/lane}`, `~/Projects/llmx/llmx`, `~/.codex/{config.toml,hooks.json}`, one live `codex exec` probe (gpt-6.2-sol, low effort) in a lane checkout. Lanes: see their search logs.

Not read: about 1,300 "Fixed" lines of the Claude Code changelog; Codex per-PR changelogs and all pre-release tags; Gemini CLI and opencode beyond the lane's release-note reads; the Anthropic `2026-10-21` migration guide; any arXiv paper in full; Zed, Copilot and Antigravity release bodies; LMArena, SWE-bench and Vals leaderboards (blocked or unrendered). scite was not run: the papers are 2026-10/11 preprints and no claim here is about literature consensus.

Token cost: not captured per lane. The three researcher lanes and this session ran on the subscription; the harness does not expose subagent usage to the parent, so `reason_tok`/`out_tok` are unreported here.
