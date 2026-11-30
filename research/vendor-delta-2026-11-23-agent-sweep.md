---
title: Vendor delta and agent sweep, 2026-10-23 to 2026-11-23 (Claude Code 2.1.310-330, Codex 0.164-0.171, SDKs, frontier lanes)
date: 2026-11-23
tags: [vendor-delta, claude-code, codex, sdk, agent-harness, models]
status: active
---

claude-fable-5-2

**Verdict:** No break was observed. Five vendor changes need a decision, a setting or a probe (items 2 and 3 are untested and could be silent stalls), and the month's research mostly confirms the harness design. (1) Since Claude Code 2.1.319 a self-paced `/loop` ends when one turn finishes without scheduling its next wakeup; `CLAUDE_CODE_LOOP_KEEPALIVE=1` restores the fallback. (2) Since 2.1.325 a scheduled task or `/loop` asks before running a skill that declares `allowed-tools` or hooks; 28 skills under `~/Projects/skills` do and `permissions.allow` holds no `Skill(...)` rule. (3) Codex 0.169 keeps project config and MCP servers off for `codex exec` in untrusted directories; `lane` passes no `--trust` and the effect on project-level Codex hooks in lane worktrees is untested. (4) `google-genai` 3.0 changes the default API version to `v1` and llmx has no upper bound on it. (5) The subagent "wait synchronously" advisory predates 2.1.318, which moves a background subagent's shell command to the background after 3 minutes; the SendMessage note in `wakeup-cadence.md` has one untested case under 2.1.317. Dated costs: Gemini 4 Carbon doubles to $4/$20 on 2026-12-01, and the recorded Carbon-vs-Neon trial already has Neon cheaper and three times faster at the November price; Opus 4.8 fast mode and Sonnet 4.5 go on 2026-11-30. No new model beats a roster pick; the roster lacks GLM-5.3 and `kimi-k3.1-pro`. From the research lanes: text rules are followed about 60% of the time and prohibitions worst, an independent diff-reading critic is the best-priced check, mid-history context edits cost more under cached pricing, and one agent beat several in every tested multi-agent setting (none tests our parent-plus-isolated-workers pattern). Two of our own instruments were blind and are fixed in this pass: the binary prompt extractor (agent-infra@be98015a) and the agent-SDK doc sync (agent-infra@7089380d).

[DATA] [INFERENCE] [SOURCE: https://raw.githubusercontent.com/anthropics/claude-code/main/CHANGELOG.md] [SOURCE: https://github.com/openai/codex/releases] [UNVERIFIED items marked inline]

# Vendor delta and agent sweep, 2026-10-23 → 2026-11-23

Scope: Claude Code 2.1.310 → 2.1.330 (17 releases, 2026-10-23 to 2026-11-20, dates from `gh release list -R anthropics/claude-code`; installed 2.1.330), codex-cli 0.164 → 0.171 (installed `0.171.0-alpha.13`, the ChatGPT-bundled build; stable 0.171.0 shipped 2026-11-20), the Python SDKs we depend on, and a three-lane sweep of agent practice, products and models. Builds on `research/vendor-delta-2026-10-21.md`; nothing there is repeated.

Method for the Claude Code half: the raw CHANGELOG fetched 2026-11-23, lines 3–2209, cited as `CL:<line>`. Every non-"Fixed" line that names a hook, subagent, skill, loop, permission, MCP, model, setting or env surface was read (647 lines); "Fixed" lines were read only where they name hooks, headless runs, worktrees, Monitor or SendMessage (about 70 of 1,368). Each row below was checked against a local file; a row with no local check says so.

## Claude Code 2.1.310 → 2.1.330

### Changes that can stop or alter our runs (decide first)

| Ver · date | Change | Our surface | Action |
|---|---|---|---|
| 2.1.319 · 11-06 | "Changed self-paced `/loop` to end when a turn finishes without rescheduling, instead of scheduling a fallback wakeup; set `CLAUDE_CODE_LOOP_KEEPALIVE=1` to keep the old behavior" (CL:1654) | `/loop` is the primary execution model (`CLAUDE.md`). `rg LOOP_KEEPALIVE` over rules, hooks, justfile, lane = 0 hits; `~/.claude/settings.json` env does not set it [DATA]. `wakeup-cadence.md` treats the idle wakeup as "a hang-survival net (1200s+)", which was the vendor fallback's job | Set `CLAUDE_CODE_LOOP_KEEPALIVE=1` in `~/.claude/settings.json` env, or accept that one forgotten ScheduleWakeup ends a loop with no error. No past loop stop has been traced to this [UNVERIFIED]; `agentlogs` can check sessions since 11-06 whose last turn has a `/loop` origin and no ScheduleWakeup. 1 line |
| 2.1.325 · 11-13 | "Changed scheduled tasks and `/loop` to ask before running a skill that declares `allowed-tools` or hooks; add `Skill(name)` to `permissions.allow` to run it unattended" (CL:1074) | 28 `SKILL.md` files under `~/Projects/skills` declare `allowed-tools:` or `hooks:` (research, critique, diff-review, analyze, rsi, eval …); `permissions.allow` has no `Skill(` entry; `defaultMode` is `auto` [DATA] | Whether auto mode answers this ask without a human is [UNVERIFIED]. Probe once: a `/loop` turn that invokes `/rsi`. If it waits, add `Skill(<name>)` rules for the skills loops call (observe, rsi, research, critique, diff-review) |
| 2.1.330 · 11-20 | Recurring scheduled tasks and `/loop` run up to 30 days instead of 7 (CL:106) | Long loops (hutter, arc-agi) | Free. Tasks created before 2.1.330 still end at 7 days |
| 2.1.326 · 11-16 | "Changed a hook's `"decision": "block"` to hold in more cases, so a hook that always prints one may start blocking calls" (CL:901) | 25 files under `skills/hooks` emit `decision: block` [DATA]; none is known to print it unconditionally [INFERENCE: not audited one by one] | Watch `just hook-telemetry` for a block-rate step at 11-16. `just hooks-smoke` already runs each hook on benign input, which is the unconditional-print check |
| 2.1.326 · 11-16 | "Changed some tool calls in bypass permissions mode to ask for approval, or be denied where no one can be asked" (CL:916); more Bash commands "ask first, or are refused where no one can answer" (CL:836) | `llmx/cli_backends.py:1768,1863` runs Claude agent-mode lanes with `--permission-mode bypassPermissions`; `lane` passes no mode and inherits `auto` [DATA] | A headless llmx agent call can now end with a denied tool call it used to run. No failure observed. If one appears, the denial names the cause (CL:858) |
| 2.1.328 · 11-19 | With `CLAUDE_CODE_FORK_SUBAGENT=0`, `claude -p` counts "a background subagent and those it waits for against one 10-minute wait; raise `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` for longer chains" (CL:411–412) | We do not set `FORK_SUBAGENT` (0 hits) [DATA] | None unless a lane sets it later |
| 2.1.323 · 11-12 | Unrecognized model IDs are assumed to have a 1M window, was 200K (CL:1321); "sessions on other vendors' models with a smaller window: once full, they can fail every turn until `/clear`" (CL:1322) | Any Claude Code session pointed at a non-Claude model through a gateway. None wired today [INFERENCE] | Set `CLAUDE_CODE_DISABLE_1M_CONTEXT=1` on any such lane |
| 2.1.327 · 11-17 | Auto mode's "notice about falling back to billed classifier requests" now says "an upcoming release removes the fallback" (CL:567); 2.1.319 already removed it with telemetry or flags off (CL:1540) | `defaultMode: auto` everywhere; telemetry on (`CLAUDE_CODE_ENABLE_TELEMETRY=1`) [DATA] | None now. If telemetry is ever turned off, auto mode starts asking or denying |

### Rule text that these releases made stale

| Ver | Change | Stale text | Action |
|---|---|---|---|
| 2.1.317 · 11-03 | "Changed SendMessage so a message to a running background agent arrives earlier: its running command moves to the background, without being stopped" (CL:1839) | `~/.claude/rules/wakeup-cadence.md` "A SendMessage to a busy or idle teammate is not read", with its 2026-11-19 correction (the message arrived when the turn ended). That correction was observed on a build newer than 2.1.317, so the rule is not contradicted. The case the changelog describes, an agent inside a long shell command, is not covered by either observation | Probe once with a background agent in a long Bash call. If the message lands mid-command, add that case to the bullet |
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
| 2.1.312 · 10-27 | A subagent's `autoCompactWindow` now lowers the window set by `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, "where it had no effect before; it still never raises that window" (CL:2068) | The 10-23 follow-through put `autoCompactWindow: 320000` in researcher and session-analyst frontmatter. Session setting is 400000 [DATA], so 320000 lowers it as intended; under `goal-loop`'s env window it was a no-op until 2.1.312 | None |
| 2.1.314 · 10-30 | "each hook's output is now cut at 10,000 characters" for PreCompact (CL:1945) | `precompact-instructions.py` feeds the summarizer through PreCompact stdout | None: the hook printed 1,356 characters on a synthetic PreCompact envelope [DATA]. Anything past 10,000 would be dropped silently |
| 2.1.329 · 11-19 | `/tasks` lists scheduled tasks, `/loop` wakeups, the goal and forks (CL:152); Stop/SubagentStop `background_tasks` reports a Monitor as `monitor`, not `shell` (CL:261) | `claude-statusline.sh:21` only counts `background_tasks | length`, so it is unaffected [DATA]. No Stop hook of ours reads the type | None |
| 2.1.326 · 11-16 | `/update-config` uses "about 13,000 tokens of context instead of 93,000" (CL:861); `updatedInput` from several hooks on one call "now runs in more cases" (CL:853); a hook that exits 127 says "its check may not have run" (CL:854) | Our 3-mutator chain in `pretool-bash-dispatch.py` | Free |
| 2.1.311 · 10-26 | Fixed "`SubagentStop` hooks running about twice a minute for each running subagent instead of once when it finishes" (CL:2097) | `subagent-epistemic-gate.sh`, `stop-llmx-child-guard.py` | Hook-telemetry counts for SubagentStop before 10-26 are inflated; `just hook-roi` windows that span the date need the split |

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
- **OTel:** `claude_code.safety_event` is no longer sent (2.1.312 on 10-27, CL:2070), six days after 2.1.307 added it; `anthropic.plan`, `seat_type`, `provider` join every metric and event (CL:1781). Our OTLP log exporter is on, so both apply.
- **Hooks:** prompt and agent hooks run at most 24 at a time per session (CL:2067); prompt hooks accept model aliases (CL:116); `claude -p` sends a heartbeat every 30 seconds while hooks run long (CL:1124); PostToolUse hooks run, with up to 10 seconds, on tool calls that finish after an interrupt (CL:1655).
- **`/claude-api`** builds agents on Managed Agents by default (2.1.326, CL:949) and gained `latency-optimize` (CL:1545).

## Codex CLI 0.164 → 0.171

Source: `gh release view rust-v<N> -R openai/codex`, highlights sections of the eleven stable tags 0.164.0 (2026-10-23) to 0.171.0 (2026-11-20), fetched 2026-11-23. The full PR lists under each tag were not read. Installed is `0.171.0-alpha.13` (2026-11-18), so 0.171.0's notes describe a build one step newer than ours and the 0.164–0.170 notes describe what we run [INFERENCE: alpha contents not diffed against stable].

| Ver · date | Change | Our surface | Action |
|---|---|---|---|
| 0.169 · 11-13 | "`codex exec` keeps project configuration and MCP servers disabled in untrusted directories, even with `--sandbox workspace-write`. Use `--trust` with `codex exec` or `codex review` to explicitly save project trust." (#60041) | `lane:1084` runs `codex exec … --skip-git-repo-check` with no `--trust`; Codex lane worktrees live at `<repo>/.claude/worktrees/codex-<name>` (`lane:881`). `~/.codex/config.toml` has 219 trust entries, 99 of them under `~/.cache/lanes/checkouts/`; who writes them was not traced. One live probe on the installed build, in `~/.cache/lanes/checkouts/v10m-break-conditions` (no trust entry, no project `.codex/`): the global `~/.codex/hooks.json` SessionStart, UserPromptSubmit and Stop hooks all fired [DATA] | Global hooks are unaffected. Whether a project's own `.codex/` config and MCP servers load in a fresh lane worktree is untested [UNVERIFIED]: I did not run the probe in a repo that has a project `.codex/`, nor check whether trust is inherited from the parent repo's entry. Probe that, then add `--trust` to `lane`'s `codex exec` if project hooks are missing. llmx's cursor path passes `--trust` (`cli_backends.py:1841`); its codex path (`:1658`) does not |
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
- `just freshness` now prints a warning line when the newest binary extract lists missing markers, so a lost prompt family shows up where the sweep status is read instead of only inside the extract file.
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
| Gemini 4 Carbon price | "$2.00 through November 30, 2026. $4.00 starting December 1, 2026."; output $10 → $20 (Google pricing page) | Already in `models/gemini.md`, with the paired trial of 2026-11-20 (five short critique packets, one run each): Neon high $0.80 vs Carbon high $1.41 ($2.82 at the December price), 78–133 s vs 234–477 s per packet, 35,258 vs 114,424 thinking tokens, same verdict on four of five, and Carbon cited two wrong MONDO IDs. Carbon holds the `arch` axis by operator decision of 11-11; the trial favours moving it to Neon |
| `gemini-3.8-flash` | $0.75/$3.75 → $1.50/$7.50 on 2027-01-01, the same price as Hydrogen | It is llmx's default for `-p google`, vision and batch. Operator call whether Hydrogen replaces it |
| GPT-6.2 discounts | "We won't be adding Flex to new models."; background completion windows are 30% (2 h) and 40% (8 h) below Standard | A `--flex` call on a 6.2 id has no tier. `llmx-routing.md` describes Flex for Gemini only, so no text is wrong; background windows are unimplemented in llmx [UNVERIFIED] |
| GPT-6.2 Ultrafast | 3× Standard on the API and purchased credits until 2027-02-28, then 6×; included Codex plan usage is 6× now | Refines "Ultrafast is 6x Standard" in `llmx-routing.md` |
| Codex plan headroom | Plus/Business local messages per 5 h: Astra 6–50, Sol 17–180; Pro has no 5-hour limit | Numbers for the "Sol when Astra's plan binds" rule |
| Anthropic API `2026-10-21` | `temperature`/`top_p`/`top_k` return 400; SDK majors default to it | llmx sends `anthropic-version: 2023-06-01` by raw HTTP and sets no sampling params for Claude (`providers.py:1591`) [DATA]. Unaffected |
| Removals on 2026-11-30 | `claude-sonnet-4-5` retires; Opus 4.8 fast mode removed | No `claude-sonnet-4-5` or live `opus-4-8` pin in py/sh/toml/json/yaml under `~/Projects` [DATA: `rg`, depth 5, tests and clones excluded] |
| OpenAI and Google dated shutdowns | `o3`, `o3-pro`, `gpt-5*` shut down 2026-12-11; `gemini-2.5-flash` is rerouted to `gemini-3.5-flash-lite` and `gemini-2.5-pro` to `gemini-3.8-flash` on 2026-12-01 [LANE] | Three live references [DATA]: `llmx research` defaults to `o3` → `o3-deep-research` (`llmx/research.py:19,182`, `cli.py:480`; whether the deep-research id is in the shutdown is not stated); `claim_bench/task.py:32` defaults its judge to `google/gemini-2.5-flash`, which will silently become a different model on 12-01; `evals/extraction_bakeoff/dspy_prototype/feasibility_probe.py:27` lists `gemini-2.5-flash`. llmx already maps both Gemini ids forward (`providers.py:628-629`) |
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
5. Operator call before 2026-12-01: move the critique `arch` axis from Carbon to Neon. The recorded trial has Neon at 57% of Carbon's cost now and 28% from December, about three times faster, with one verdict difference in five (n=5, one run each).
6. Delete `multi_agent = true` from `~/.codex/config.toml` `[features]`.
7. Re-probe SendMessage delivery to a busy background agent and the 3-minute auto-backgrounding, then correct `wakeup-cadence.md` and the `pretool-subagent-gate.sh` advisory (shared hook: needs sign-off).
8. Set `CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES=1` for `lane` and `goal-loop` after measuring one session.
9. Before 2026-12-01 and 12-11: repin the `claim_bench` judge off `gemini-2.5-flash` and check `llmx research`'s `o3` default against OpenAI's deprecations page.
10. Model-guide: add GLM-5.3 (after a calibration check) and `kimi-k3.1-pro`, fix "Astra/Luna", record the Ultrafast and Flex facts.
11. Check `lane --worker opencode` result capture on opencode 2.3.
12. Decide on the plan-included API credits.
13. Still open from 10-21: `UserPromptExpansion` logging hook, Codex SessionEnd/PreCompact parity.

## Search record

Claude Code: raw CHANGELOG (11,661 lines; window lines 3–2209), `gh release list -R anthropics/claude-code` for dates, `diff -a` of `research/binary-extracts/2.1.327.md` and `2.1.329.md`. Codex: `gh release view` for eleven stable tags, highlights only. SDKs: PyPI JSON plus `gh release view` for google-genai 3.0.0, fastmcp 4.0.0, anthropic 2.0.0, mcp 2.0.0. Local: `~/.claude/settings.json`, `~/.claude/agents`, `~/Projects/skills/{hooks,bin/lane}`, `~/Projects/llmx/llmx`, `~/.codex/{config.toml,hooks.json}`, one live `codex exec` probe (gpt-6.2-sol, low effort) in a lane checkout. Lanes: see their search logs.

Not read: about 1,300 "Fixed" lines of the Claude Code changelog; Codex per-PR changelogs and all pre-release tags; Gemini CLI and opencode beyond the lane's release-note reads; the Anthropic `2026-10-21` migration guide; any arXiv paper in full; Zed, Copilot and Antigravity release bodies; LMArena, SWE-bench and Vals leaderboards (blocked or unrendered). scite was not run: the papers are 2026-10/11 preprints and no claim here is about literature consensus.

Token cost: not captured per lane. The three researcher lanes and this session ran on the subscription; the harness does not expose subagent usage to the parent, so `reason_tok`/`out_tok` are unreported here.

## Addendum 2026-11-23: can native features replace our loop stack?

Operator prompt: "we might be able to replace our /loop etc ... or remove configs/stuff". Sources: the Claude Code docs pages `goal.md`, `scheduled-tasks.md`, `agent-view.md`, `hooks.md`, `errors.md`, `env-vars.md`, `interactive-mode.md` under `https://code.claude.com/docs/en/` (read by a claude-code-guide agent, quotes below are the docs' words as it relayed them [LANE]), one live probe, and a usage count.

**Usage of our stack, last 45 days** (1,676 main-session transcripts under `~/.claude/projects`, counting `tool_use` records and Bash commands; atuin for the operator's shell) [DATA]: ScheduleWakeup 7 sessions, CronCreate 2, `mcp__tick__wake` 1, typed `/goal` 1, typed `/loop` 2, `just goal-night` / `goal-loop` 0 (atuin: last 2026-09-19), `operator-deck next|log` 3, `lane-stall-watch` 13, `bgrun` 24, Monitor 21. A plain text match gave 1,242 for ScheduleWakeup because transcripts now record tool schemas; only the `tool_use` count is use.

**Live probe** [DATA]: `claude -p --model sonnet --effort low --max-turns 30 "/goal count.txt holds exactly the lines 1, 2 and 3 ... append only one line per turn"` ran 7 turns in 25 s in one invocation and ended with the file correct (rc 0, 384 output tokens, 222,280 cache-read tokens, $0.19 at list price on the subscription). Headless `/goal` continues across turns without a driver.

| Ours | Native mechanism | Gap that remains | Verdict |
|---|---|---|---|
| `just goal-loop` (48 × `claude -p -r`) | `claude -p "/goal …"` "runs the loop to completion in a single invocation"; `--max-turns` / `--max-budget-usd` bound it | A goal ends on "a context overflow that auto-compaction couldn't clear"; resume restores the goal but resets its counters | Replace. Probe passed for the short case |
| `stop-goal-wrapup.py` continuation (block Stop until `.claude/goal-done`) | `/goal`: after each turn the small fast model judges the condition against the conversation and starts another turn when unmet | The judge "does not call tools", so it cannot check a file or a deliverable command. Our `goal-deliverable` binding and the UNSTARTED warning have no native form | Replace the continuation; keep a deliverable check only if a run needs one, as a plain Stop hook |
| Retry env in `goal-loop` and `lane` | `CLAUDE_CODE_RETRY_WATCHDOG*` (same variables) | none | Already native; keep the env lines wherever a headless run starts |
| `stop-goal-wrapup.py` ritual + `precompact-goal-guard.py` (block compaction until the wrap-up ran) | PreCompact stdout becomes summarizer instructions; SessionStart `compact` re-injects context | Blocking a compaction that runs to recover from a context-limit error fails the request. Whether a goal is restated after compaction is not documented | Not replaced by evidence yet. This is the one part to test before deleting: a `/goal` run that crosses one auto-compaction |
| `stop-context-wrapup.py` (checkpoint prompt near the window) | none | — | Keep. It fired in this session and produced the checkpoint |
| `mods/tick` (local wakeups outside the routine quota) | Self-paced `/loop` via ScheduleWakeup; in `-p` the process waits for a pending wakeup | The docs give no per-account wakeup quota, only "up to 50 scheduled tasks at once" per session. Our "~15 routines / 24h / account" line in `wakeup-cadence.md` has no support in the docs; where it came from was not traced | Remove candidate: 1 call in 45 days, and its stated reason (quota) is unsupported |
| `wakeup-cadence.md` background-job reaping notes, `bgrun`, `lane` | `claude --bg` sessions run under a supervisor and survive the terminal closing | Research preview; stops on machine restart; idle sessions stop after about an hour; `/goal` under `--bg` undocumented | Keep `bgrun` and `lane` (24 and 55+ uses). `--bg` is worth one trial as the overnight host |
| `CLAUDE_CODE_LOOP_KEEPALIVE=1` (set tonight, ~/.claude@8d67472) | Docs: "one extra iteration of an interactive self-paced `/loop` when its second or later iteration ends with nothing scheduled" | Narrower than the changelog line suggests: one extra iteration, interactive only | Keep; cheap. It does not make a loop immortal |

Docs versus changelog: the docs still say recurring tasks "expire 7 days after creation"; the 2.1.330 changelog says 30 (CL:106). The changelog is newer.

**Proposed removal, not executed.** Once a `/goal` run has crossed one auto-compaction cleanly: delete `goal-night`, `goal-loop` and their marker handling from `justfile`; unwire and delete `stop-goal-wrapup.py` and `precompact-goal-guard.py` with their tests (`test_goal_night_controller.py`); drop `mods/tick` from `claude-launch.sh`; cut the goal-run paragraphs from `wakeup-cadence.md` and the `compact-is-headless-scriptable` memory; remove the stale `genomics/.claude/goal-run` marker (dated Jul 27). The two hooks are wired globally, so this is a shared-hook change. It was not done tonight because the compaction case, which is what those hooks exist for, is unverified, and the session was at its own compaction boundary.

Verification command for the open case, to run in any repo: `CLAUDE_CODE_AUTO_COMPACT_WINDOW=100000 CLAUDE_CODE_RETRY_WATCHDOG=1 claude -p --max-turns 200 "/goal <a task large enough to pass 100K tokens, with a checkable end state>"`, then check the transcript for a compaction followed by further goal turns.

### Outcome, same night

The compaction case passed: a headless `/goal` with `CLAUDE_CODE_AUTO_COMPACT_WINDOW=100000` ran 61 turns, crossed 16 auto compactions (`compact_boundary` rows, trigger `auto`, in transcript `9c807908`) and finished its 8-file task (rc 0, 8,485 output tokens, 1.35M cache-read and 0.86M cache-write tokens on Sonnet at low effort) [DATA].

Removed on that evidence: `stop-goal-wrapup.py`, `precompact-goal-guard.py`, `postcompact-goal-rearm.sh` and `test_goal_night_controller.py` (skills@727c0a2), their global wiring (~/.claude@2444bf7), and the `goal-night` and `goal-loop` recipes (this commit). `stop-context-wrapup.py` lost its goal-run skip and now prompts every session before compaction. Checks: `test_stop_context_wrapup.py` 16 passed, `test_precompact_instructions.py` 10/10, `just hooks-smoke` pass=312.

What native `/goal` does not give, and the removed hooks did: a stop condition checked against a file or command (the judge reads only the conversation), the zero-progress warning, and the challenge to an early "done". The two probes show `/goal` keeps going; they do not show it stops at the right time. A goal whose false "done" would be costly should name evidence the agent must show in the conversation, or carry its own small Stop hook. The deleted controller is in git history if a run needs that back.

Kept, against the earlier proposal: `mods/tick`. Its only stated reason is the "~15 routines / 24h / account" quota in `wakeup-cadence.md`. The docs don't mention such a quota, but I did not trace where the number came from, and one call in 45 days is not evidence the limit is unreal. The stale `genomics/.claude/goal-run` marker (Jul 27) is now inert and was left in place.

Unrelated failures seen in `just smoke`, not caused by this change: genomics retired `session-start-test-suite.sh` on 2026-11-18 and its `.codex/hooks.json` mirror still calls it (`codex hook compat` fail=1, `codex parity` 1 file out of sync). `codex_parity_sync.py` run for genomics would regenerate it.

## Correction 2026-11-23 16:30 CST: Code Mode is in use

The "Other changes" line above says Code Mode is "Not enabled here". That was stale when written. The operator has launched sessions with `CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1 claude …` by hand since 2026-11-22 23:51 (atuin, 6 launches). 7 of the 23 main-session transcripts touched on 11-23 carry `REPL` tool_use records (arena 2, genomics, personal, spaced, tomas-site, agent-infra); none of the 1,668 transcripts from 11-04 to 11-22 do [DATA]. The variable is set per launch, in no settings file, dotfile or launcher.

Trigger: an X thread recycling Anthropic's "Code execution with MCP" and "Advanced tool use" engineering posts (both late 2025, not re-fetched [UNVERIFIED]) as new.

**Hooks inside scripts, probed in session 42b2ce11 (2.1.330) [DATA]:**

| Path | Probe | Result |
|---|---|---|
| Bash deny (`pretool-bash-dispatch.py`, exit 2) | `pgrep -fl` on a pattern that matches nothing; `test -e` under `~/.config/secrets` | Refused both times; `hook-triggers.jsonl` logged the blocks |
| Bash rewrite (`uv-python-guard`) | `python3 -c 'print(sys.executable)'` | Printed the repo `.venv` interpreter, so the rewrite is applied |
| Read deny (`pretool-secret-path-read-guard.py`) | `file(p).text()`, `file(p).exists()` and `tools.Read` on a nonexistent path under `~/.config/secrets` | All three refused |
| Write/Edit hooks via `write()`/`edit()` | not probed | unknown |
| MCP-matcher hooks (research gate, search burst) via `tools.mcp__…` | not probed | unknown |
| Advisory hook text (exit 0 with stderr or additionalContext) | `dup-read` logged a warn; no text reached the model | Looks lost inside scripts; one observation |
| A hook that crashes or times out | not probed | Fails open per CL:255 unless `onFailure: "block"` |

`onFailure: "block"` is on one hook only: the append-only Write|Edit guard in agent-infra's project settings. No global PreToolUse hook carries it, so "the protected-data guards already carry" above overstated the coverage. Trigger rows from scripts log `"tool": ""`.

**Tool-definition cost.** First-turn context (input + cache write + cache read of the first main-chain assistant record), sessions on 2.1.32x since 11-13 [DATA]:

| Project | Classic median (n) | Code Mode median (n) |
|---|---|---|
| agent-infra | 60,245 (1) | 58,338 (1) |
| arena | 59,663 (17) | 54,105 (2) |
| genomics | 75,044 (4) | 66,363 (1) |
| personal | 64,473 (8) | 58,199 (1) |
| spaced | 58,024 (1) | 42,057 (1) |

Code Mode starts 2k to 16k tokens lower. The posts' 150k → 2k case does not exist here: MCP tool search has deferred schemas since 2.1.7 and we run three MCP servers. Samples are small and SessionStart hook text varies by session. Reasoning and output tokens per task are not measured: no matched task pair exists, so whether fewer model round-trips lowers total cost is open.

**Inheritance.** `lane` strips session variables with `env -u` but not this one, so a `claude` worker started from a Code Mode session runs in Code Mode unpinned; `bgrun` uses `env -i` and does not. Not fixed here.

## Follow-up 2026-11-23 16:40 CST: remaining hook paths, and what was fixed

Operator decision the same day: Code Mode stays on for interactive sessions. Probes below ran in session 42b2ce11 on 2.1.330 [DATA]. They replace the "not probed" and "looks lost" rows of the table above.

| Path | Probe | Result |
|---|---|---|
| Write and Edit deny (`pretool-raw-openai-guard.sh`) | `write()` and `edit()` of a scratch `.py` containing a raw OpenAI SDK call | Both refused; the file was not written |
| Hooks on MCP calls | `touch /tmp/claude-hook-envelope-probe`, then `tools.mcp__exa__web_search_exa` from a script | `pretool-universal-dispatch.py` ran with `tool_name=mcp__exa__web_search_exa` and an `mcp_server` key; Bash and Read envelopes carry the same keys as in classic sessions |
| Advisory text, `hookSpecificOutput.additionalContext` | `mcp__exa__web_search_advanced_exa` without `contextMaxCharacters` | Delivered (`hook_additional_context` attachment), but only after the whole script ended |
| Advisory text, top-level `{"additionalContext": …}` | `echo "modal run x.py"`; four identical Reads | Not delivered. Not a Code Mode effect: classic transcripts hold the same output as a `hook_success` attachment and never as `hook_additional_context` (0 delivered across all transcripts for the dup-read text) |
| Hook that crashes or times out | not probed | CL:255 gives the same fail-open behaviour classic sessions have |

Reading: every blocking guard tested holds inside a script. A warning reaches the model after the script that triggered it, so it cannot steer the later calls of that script; a warning that must change behaviour mid-task has to be a block.

**Two defects found on the way; neither is caused by Code Mode.** Both are logged in `improvement-log.md` (2026-11-23) and not fixed, because each fix turns dormant guards on in every project.

1. Server-prefix matchers match no tool. The hooks docs (`https://code.claude.com/docs/en/hooks.md`, fetched today) say a matcher made only of letters, digits, `_`, `-`, spaces, `,` and `|` is a list of exact names, and "a matcher like `mcp__memory` or `mcp__brave-search` … matches no tool". The global group `mcp__exa|mcp__research|…|WebSearch|WebFetch` therefore runs `pretool-research-skill-gate.py`, `pretool-search-burst.sh` and `pretool-consensus-search.sh` on WebSearch and WebFetch only. Probe: two headless runs (`claude -p --model haiku --effort low`, one classic, one Code Mode) each made one Exa call and neither created `/tmp/claude-search-burst-<pid>`. Same shape in intel (`backtest_guard.sh`) and personal (`epistemics-remind.sh`).
2. About 25 hooks under `skills/hooks` print top-level `additionalContext` (count of `additionalContext` exceeds count of `hookSpecificOutput` in the file), so their advice never reaches the model.

**Fixed:** `lane` strips the variable and sets it only for `LANE_CLAUDE_CODE_MODE=1`, recorded as a worker setting (skills@3d87d53); llmx's claude-cli transport strips it (llmx@54a1255); the dup-read block states its reason on stderr, where it had arrived as "No stderr output" (skills@85d98d1). Still inheriting the caller's mode: the `claude -p` launches in this repo's justfile, `scout_backends.py`, `reflect.py` and `autoresearch.py`.

**Token cost of the two headless runs** (same prompt, 3 turns, n=1 each): classic 54,531 cache-write, 106,496 cache-read, 251 output, $0.0121; Code Mode 44,820 cache-write, 116,118 cache-read, 272 output, $0.0103. Thinking tokens are not broken out in `--output-format json` usage.

Source check: Exa returns `anthropic.com/research/code-execution-with-mcp` dated 2025-11-04. The "Advanced tool use" post's date stays unverified.

## Closing 2026-11-23 17:25 CST: both defects fixed, plus what the fix turned up

Operator: "ok fix it all". The "not fixed" statements in the follow-up above are superseded by this section. Everything here was run in session 42b2ce11 on 2.1.330 [DATA] unless a commit is cited.

**Top-level `additionalContext`.** Every emitter now prints `{"hookSpecificOutput": {"hookEventName": …, "additionalContext": …}}`: the shared hooks (skills@8b4911f, 15ea606), 14 genomics hooks (genomics@4c8433b51), intel's `hook_runtime` library, its Write/Edit dispatcher, six session-start notes and three inline settings hooks (intel@5a94a5e1), agent-infra's local hooks (c1c5a3a1) and `~/.claude/hooks/session-init.sh`. `lint_hook_input_contract.py` rejects the top-level form (skills@6edd9b5) and is clean across all surfaces. Live evidence: this session's post-compaction context carried session-init's RECENT COMMITS block, which earlier sessions stored as `hook_success` stdout with empty content.

**Stderr on exit 0 is the same defect in another form.** The hooks reference says "Claude never sees stderr from a hook that exits 0". Six hooks spoke only that way and are converted: citation-remind, corpus-remind (244 fires in 30 days), writing-style-lint, reception-payload-llm (a paid Haiku review, discarded), the regression/DAG reminder (skills@e5d3c66, fc5d579) and genomics' prebuild-research check (genomics@8bb228605). The scan that found them counts only hooks with no blocking path and no context channel; a hook that blocks in one branch and warns on stderr in another is not counted and was fixed only where met (search-burst, the research gate's advisory mode).

**Making a warning audible exposes its false-positive rate.** Two cases, both caught the moment they first arrived:

- The regression/DAG reminder matched `ols` inside `tools` and `logit` inside `logits`: 3,285 of 3,382 fires in 30 days. Whole-word matching now (skills@fc5d579).
- agent-infra's edit-error recovery hook fired on a successful edit of a file that quotes the error string. It could never fire on a real failed Edit: Claude Code returns "String to replace not found" as a validation rejection before hooks run (docs, and a probe that left its trigger count unchanged). Retired (85a3685e).

**Server-prefix matchers.** Fixed in `~/.claude/settings.json` (7007a5e), intel (269b2589) and personal (f00cad1d); `doctor` fails on the pattern (af3d8220). Positive control: one Exa call from a headless haiku session now creates the search-burst counter, in classic and in Code Mode (cost below). Three things were fixed first, each of which would have misfired once MCP searches became visible:

| Hook | What a matcher-only fix would have done | Evidence | Fix |
|---|---|---|---|
| search-burst | refused every search after 30 until a WebFetch: Read and Grep, its other reset tools, are outside the matcher group | replay of 30 days of transcripts: 78 refusals across 6 agents | one advisory at 10, one refusal at 30, then the count restarts; the universal dispatcher clears it on local reads; replay: 1 refusal, 24 advisories (skills@0a1e354) |
| research-skill gate | blocked a search that follows `tools.Skill` in the same REPL script, and any researcher subagent (no Skill tool) | an in-script tool call's transcript record appears only after the script ends (probed with a Read) | REPL code calling Skill research counts; subagent calls pass (skills@bca780e). Replay: 0 would-block calls in 1,689 sessions |
| intel backtest guard | nothing: it read the tool name from `$1`, which hooks never get | read of the script | reads stdin; blocks exa and duckdb queries under a lock file in a scratch project dir (intel@269b2589) |

The replays cover classic sessions almost entirely (8 transcripts carry Code Mode records), so the Code Mode behaviour of search-burst rests on the design (a single refusal, no wall) and not on measured rates.

**Code Mode inheritance.** Fresh `claude -p` launches in scout, reflect, autoresearch (dc9795f1), the reception hook and claude-code-verify (skills@32fe907) strip the variable; `headless_pin_audit` now requires it for fresh launches and is clean over 554 files. Resumes keep the caller's value: the session they continue was started under one tool set.

**Telemetry.** The hook test suite wrote its fixtures to the live trigger log; every research-skill-gate "block" row before today was a test snippet. `skills/hooks/conftest.py` redirects both logs (skills@6b72fc2). Per-hook volumes quoted earlier in this memo predate that and may include test rows.

**Token cost of the positive control** (same prompt, haiku, low, n=1 each): classic 44,096 cache-write, 220,672 cache-read, 617 output, 5 turns, $0.0113; Code Mode 44,424 cache-write, 166,606 cache-read, 527 output, 4 turns, $0.0108. Thinking tokens are not broken out in `--output-format json`.

**Not done.** perplexity, research and fmp tools are outside intel's backtest guard and its own block list (a contamination-policy call). The two justfile resume recipes inherit Code Mode from the caller. A hook that crashes or times out under Code Mode stays unprobed.

### Addendum 18:25 CST: what a transcript inventory added

The file scan above undercounted. Grouping 30 days of `hook_success` transcript records by command (stdout holding a top-level `additionalContext`, or stderr with no stdout) gave the lost output directly, free of test rows [DATA]. It found two more top-level emitters outside the lint's surface globs (`claim_bench/hooks/freshness_advisory.sh`, intel `tools/pipeline_status_banner.py`) and the hooks that block in one branch and warn on stderr in another, which the "not counted" caveat above referred to. Converted: the universal dispatcher's companion reminders (267 in 30 days; all its advisories now print as one object, skills@2031787), genomics' zsh-reserved-variable warning (414) and citation-cache advisory (27) (genomics@12e01c20b), agent-infra's background-job liveness note on Stop (87, 9d2f281b), dataset-probe-first and the governance-edit notice (skills@2248abb). The lint is clean over all 162 files wired in any settings.json.

Readers of the old shape: genomics `scripts/drift_report.py` read the top-level key and printed "(no context)" after the conversion; fixed in genomics@12e01c20b. No other reader of another hook's output used the top-level key alone.

Live controls in this Code Mode session: an Exa search created `/tmp/claude-search-burst-<pid>` (the running session picked up the new matcher), a Read cleared it, and the companion reminder and a duplicate-read note arrived as PreToolUse context.

Left as they are: `stop-notify.sh` writes "/dev/tty: Device not configured" to stderr on most Stop events (about 5,800 in 30 days, noise and not an advisory); `stop-research-gate.sh` prints a non-blocking NOTE on stderr; the inline MEMORY.md length warning is SessionStart stderr, which goes to the user.

**Intel backtests run before the guard worked.** The guard dates from 2026-02-26 and blocked nothing until today. In the surviving record no session created a forward-backtest scenario: 0 `backtest.py create` Bash calls in 210 intel transcripts (2026-05-25 to today, subagents included), no hit in the agentlogs index, and `datasets/backtests/` is empty. Transcripts from 2026-02-26 to 2026-05-24 are not on disk as files, so that window rests on the agentlogs search alone.

*Correction 18:30 CST:* the agentlogs search covers less than that sentence implies. The live `tool_calls` table starts 2026-10-19 (657,643 rows; its only `backtest.py create/predict/reveal/unlock` rows are this session's own audit commands), so 2026-02-26 to 2026-05-24 is covered by no instrument I ran; the oldest archived agentlogs database (`agentlogs-2026-07-05.db.zst`) holds tool calls from 2026-06-13 to 2026-07-05 only and has none of those subcommands either. The seven text matches for those subcommands in the 210 transcripts are all tool results quoting the usage docs (2026-05-27 to 2026-06-01), none a call. Probe: `uv run --no-project python3 backtest_audit.py` → "sessions that created a backtest scenario: 0".

### Second correction 18:40 CST, after a review of the above

**Tests in other repos.** The first batch broke four tests outside skills that still asserted the old channel (genomics `tests/test_pretool_bash_zsh_reserved_vars.py` ×3, intel `tools/tests/test_pipeline_status_banner.py` ×1). Fixed in genomics@59b04eb81 and intel@1de9b0d3.

**False positives that delivery exposes.** An advisory nobody could read could be wrong for free. Two were: the zsh warning matched `name=` anywhere, so `git --status=short`, a URL with `?status=` and a quoted grep pattern all warned (now command position only, genomics@59b04eb81); the companion's analyze-dag pattern matched the tail of CREATE, UPDATE and DATE (skills@21f70b4).

**Stop delivery, executed.** The hooks reference gives `hookSpecificOutput.additionalContext` for Stop as non-error feedback that continues the conversation under the same loop protection as `decision: "block"`. A synthetic dead-job envelope prints the object, and prints nothing with `stop_hook_active` or within the 15-minute dedupe. A live headless control (haiku, low; 184 output tokens, 770 cache-write, 107,704 cache-read, $0.0108) backgrounded `sleep 2`, said it was waiting, received the note once, read the job's output and ended.

**Search-burst reset.** The two headless runs I launched for it prove nothing: both models read the file before searching. The in-session control is the evidence (counter size 2 after an Exa search, 0 after a Read).

**"Reading the nightly test-suite report..."** (393 lost) was a genomics SessionStart hook printing top-level context; genomics retired it on 2026-11-18 (31caad3bdc), so nothing is left to convert.

**Also converted:** the inline MEMORY.md length warning in `~/.claude/settings.json` (PostToolUse stderr, 4 in 30 days). `stop-notify.sh` no longer prints "/dev/tty: Device not configured" (the redirect failed before `2>/dev/null` applied); that file is untracked in `~/.claude`. Not touched: three tracebacks each from `posttool-bash-credit.sh` and `pretool-bash-snapshot.sh` in 30 days, whose text the inventory truncated.

**Backtest check, restated.** The lock is not written by `create`. `ensure_session_lock` writes it on `sources`, `query`, `substacks` or `predict` for a scenario whose cutoff is today or later. Re-run on those subcommands: 0 calls in the 210 Claude transcripts (2026-05-25 on); the matches in one Codex rollout and two Cursor transcripts are plan and docstring text. So the claim is: no evidence of a forward backtest in transcripts from 2026-05-25 on, and no record at all for 2026-02-26 to 2026-05-24. The empty `datasets/backtests/` adds little: it is a symlink onto the external volume that has lost folders. Intel's own rules already class `tools/backtest.py` as `sandbox_backtest`, "historical scenario exercise only", non-evidentiary, which bounds what could rest on an old result.

## Addendum 2026-11-23 22:25 CST: what a hook sees for a read made inside a script

Probed in session 42b2ce11 on 2.1.330 with a sentinel path and a temporary dump in `pretool-universal-dispatch.py` (removed after the run) [DATA].

- Every in-script call arrives as an ordinary PreToolUse envelope whose `tool_use_id` starts with `repl_`. No other field marks it; `agent_id` is absent.
- `file(p).text()` and `tools.Read({file_path})` are a Read with no offset or limit.
- `file(p).exists()` is a Read with `offset: 0, limit: 1`, for a missing file too. A wait loop around it is one Read per poll.
- `file(p).slice(1, 1)` is a Read with `offset: 1, limit: 1`.

Consequence for our hooks: a read tracker cannot assume the content reached the model, since a script's read lands in a variable. The duplicate-read hooks now skip the existence probe and count only full reads since the file last changed (skills@fe31cf3, 14e25c9, e8812ea). Two sessions had drawn 115 and 99 duplicate-read warnings on one lane marker each from such wait loops.

## Addendum 2026-11-30: headless Code Mode gate, CLI structured output, headless advisor

Probed on Claude Code 2.1.332, codex-cli 0.171.0-alpha.13.2 and agy 1.5.20, all on subscription; stream files in the session scratchpad [DATA].

**`claude -p` ignores the Code Mode variable in the process environment.** `env CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1 claude -p --debug …` prints: "Code Mode (experimental) isn't available: claude -p and Agent SDK apps get it only when CLAUDE_CODE_EXPERIMENTAL_CODE_MODE is in the env block of --settings (the SDK's settings option). Starting with the ordinary tools." Three launches with the variable only in the environment made a tool call (the Opus agent arm, and two haiku `pwd` runs, one inheriting this session's environment and one with lane's `env -u` strip); all three called `Bash` with `toolu_` ids. Five more env-only launches ran a no-tool prompt and count for nothing: `init.tools` lists no `REPL` even when Code Mode is on. The variable in a project `.claude/settings.json` `env` block did not switch it on either (one `pwd` run, `toolu_017`); a user `~/.claude/settings.json` `env` block is untested. With `--settings '{"env":{"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE":"1"}}'` the stream shows each in-script call as a synthetic assistant `tool_use` with a `toolu_cc_` id, and `_parse_claude_json` (agent mode) returned the right final text. The changelog does not record when the gate arrived.

Consequences: `lane`'s `LANE_CLAUDE_CODE_MODE=1` (skills `bin/lane:1140`) sets only the environment, so on 2.1.332 the worker should run classic tools [INFERENCE: no lane run was made; no log under `~/.cache/lanes` records `code_mode=1` or the warning, so the opt-in has not been used], and `test_lane.sh:641` passes because it checks the variable, not the tool shape. If the gate predates 2.1.330, the two headless "Code Mode" cost pairs earlier in this memo compared classic with classic [UNVERIFIED: their stream files were not kept]. The strips in llmx and `headless_pin_audit` are harmless but guard the wrong channel for `-p`.

**Paired agent task, llmx agent flags** (Opus 5.5 high, read-only question over an llmx clone, `--output-format json --verbose --permission-prompts none --permission-mode bypassPermissions`, hooks on): classic $0.371 / 8 turns / 40 s and $0.350 / 7 / 30 s; Code Mode $0.252 / 8 / 22 s and $0.392 / 10 / 28 s. Same answer in all four. n=2 per arm with overlapping spreads: no measurable cost difference on a short read-only task.

**Structured output now works on all three subscription CLIs; llmx still refuses it** (`cli_backends.py:347` returns "structured output not supported by CLI" for every CLI, from a codex 0.140 failure on 2026-06-18).

| CLI | Probe | Result |
|---|---|---|
| claude | `claude -p --json-schema '<schema>' --output-format json` (haiku; also with `CLAUDE_LEAN_ARGS`) | `structured_output` holds the object; the answer comes through a `StructuredOutput` tool call, so `_parse_claude_json` refuses it ("final verbose assistant message … contained no text blocks"). A schema path must read `structured_output` |
| codex | `codex exec --output-schema schema.json` | Works with an OpenAI-strict schema; one with an optional field and no `additionalProperties: false` fails with 400 `invalid_json_schema` ("'additionalProperties' is required to be supplied and to be false when strict is true"), which may be the June failure |
| agy | `agy -p '<prompt>' --json-schema '<schema>' --output-format json` | `structured_output` holds the object. `-p` takes the next argument as the prompt, so the prompt must follow it |

**`--advisor fable` works headless.** `claude -p --advisor fable --model claude-opus-5-5` with llmx's chat flags: `modelUsage` carries `claude-fable-5-2` (24,576 input tokens uncached, 540 output, $0.218 API-equivalent) beside Opus ($0.247), and the stream shows an `advisor` tool call. llmx has no pass-through.

**llmx's non-lean claude chat path is not tool-free.** The reconstructed run's init listed `mcp__research__*` tools despite `--mcp-config '{"mcpServers":{}}'` (no `--strict-mcp-config`). Through llmx itself, `llmx chat --subscription -m claude-haiku-5-5 -e low "Use a shell tool to run pwd…"` ran Bash and returned the lite cwd (`~/.cache/llmx/lite/bare/…`): 56,166 prompt tokens (20,586 cache write), $0.0047 in `~/.claude/llmx-usage.jsonl`. The same call with `--lean` had no tool and said so: 615 prompt tokens, $0.00028. `--allowedTools ""` does not remove tools; under `defaultMode: auto` the classifier approves the call.

## Revisions

- **2026-11-23 22:35 CST, addendum above: which fix stopped which warning.** The addendum read as if skills@fe31cf3 stopped the 115 and 99 warnings. Measured afterwards [DATA]: 397 of the 402 Read entries on `.done` markers in the two sessions (arena 819bc5a7, genomics dfaeff2a) are the `offset: 0, limit: 1` probe with a `repl_` id, so the cause is confirmed as `exists()` wait loops. All 453 `dup-read warn` rows on those markers carry the dispatcher's label and predate skills@14e25c9 (latest row 2026-11-23 12:22Z, commit 12:59Z); the tier that commit removed keyed on `path@offset` within 20 tool calls, which every 15-second poll satisfied. So 14e25c9 stopped those warnings. What fe31cf3 stops is the region hook counting the probe: four rows on one marker, two of them blocks at 6x and 7x. In the dispatcher the probe never counted toward the 3x warning or 4x block (its key carries the offset), so skipping it there only keeps the tracker file small. Commands: scratchpad `done_rows.py`, `done_shapes.py`, `git show 14e25c9`.

- **2026-11-30, addendum above: headless Code Mode.** The 11-23 sections treat the environment variable as the switch for `claude -p`. On 2.1.332 it is not: `-p` takes Code Mode only from `--settings` env, so `lane`'s opt-in is a no-op and the earlier headless cost pairs may be classic against classic.
- **2026-11-30, same addendum, after review:** the first version said seven env-only launches called Bash; only three made a tool call, and the other five were judged by an init list that never shows `REPL`. Added the project-settings result, the real llmx chat calls, and the [INFERENCE] label on the lane claim. The conclusion is unchanged.
- **2026-11-30 19:10 CST, follow-through on the addendum.** llmx now carries schemas on claude-cli, codex-cli and agy (llmx@9a0deb1). Two things the probes above missed: Claude Code and agy re-prompt a model whose first answer was prose (`[structured-output-enforce]` in 5 of 5 non-lean Claude runs; a second agy turn in 2 of 3 runs), so llmx accepts that one CLI-made turn on a schema call. Codex gets the strict form that the OpenAI API path already used. `lane` passes Code Mode through `--settings` (skills@577e2bc); live haiku lanes showed `toolu_cc_` ids with it and `toolu_01` without. The llmx-guide schema warning is replaced (skills@c332bb7). Lean-by-default for Claude chat was dropped: the operator wants chat calls to keep their tools ("otherwise kinda useless"), and accepts that they run with hooks off and can run shell commands under auto mode.
- **2026-11-30 19:20 CST, advisor pass-through.** `llmx chat --advisor fable` passes Claude Code's advisor (llmx@1c7e34e; refused with exit 2 off claude-cli). Usage rows keep Opus as `served_model` and put the advisor's tokens in `note`, because `usage.iterations` marks advisor turns `advisor_message`. One advisor call on Opus at low effort read 62,148 uncached Fable input tokens with the default profile ($0.52 API-equivalent, about Opus's own cost) and 3,852 with `--lean` ($0.04). The operator reports that Opus with a Fable advisor gives higher quality at far fewer Fable tokens than running Fable; llmx-guide and model-guide now say so (skills@6bdb739). Codex with `--schema` also works in `--mode agent` and across a `--lean --session`. While checking the usage rows, it turned out the llmx test suite had been writing to the real usage log (1,725 rows with the llmx checkout as cwd since October). llmx@3241fcf stops it; the old rows were not removed.
- **2026-11-30 19:30 CST, advisor saving scoped.** The 19:20 note's per-call numbers show no input saving on a one-shot chat: the advisor read 62,148 tokens, about what Fable would read as the main model (about 60,600 per Opus iteration on the same call). In `--mode agent` with a tool step it read 30,333 against Opus's 80,870 over the run, and the usage receipt still named Opus. The guides now scope the operator's Fable-saving tip to multi-turn work (skills, after 6bdb739). Python `LLM.chat` passes the advisor too (llmx, after 1c7e34e).
