claude-opus-5-5

**Verdict:** Window 2026-09-17 to 2026-11-23, lane 2 (products, protocols, platform, evals, OSS; CC and Codex changelogs excluded). Five findings change a standing decision or open a real option. (1) **Conductor is winding down and its team is joining Meta**: Cloud stopped new messages 11-13 and shut down 11-20 (per Delta's blog, a competitor's page). The 09-17 scout named Conductor as the fallback if remote or mobile visibility of a running lane were ever needed, so that fallback is gone. The nearest replacement is Cursor's iOS Remote Control for local agents (10-06), but it covers Cursor agents only. (2) **Two cross-vendor results say the harness matters more below the frontier than on it.** In kw-bench, Claude Code and Codex scored 0 on DeepSeek v4.1 Flash while OpenCode scored .54; on Opus 5.5, Claude Code scored 1.000. Strands found 2 to 3x cost spreads at accuracy spreads of 5 pp or less, but Strands sells the harness that won its own study. This bears directly on our `lane --worker opencode` DeepSeek route, which uses the right harness for that model. (3) **Agent Skills moved to the Linux Foundation's Agentic AI Foundation (AAIF)** on 10-22, and **Skills over MCP** shipped experimentally in the TS SDK 2.4.0 (SEP-2640), so our `.agents/skills` format stays portable. (4) **Anthropic API: message threads beta** (11-02), a server-side conversation where each request sends only the new turns, and **Max/Ultra/Team plans now include monthly API credits** (10-07). Both bear on the metered-spend rules. (5) **METR's Q4 update** (11-20) says TH1.1 is saturated, TH1.1+TH2 horizons double about every 3.6 months, frontier models reach up to 27 h on the verifiable TH2 subset, agent swarms help only on verifiable fast-feedback tasks, and model judges overestimate quality against expert scoring. The last two support our verifier-conditioned rules. MCP has no spec revision after 2026-07-28. Nothing here meets a vetoed-decisions resurrection trigger.

Provenance tags: [DATA] read on the primary page or release; [DATA-headline] only the title, date or first lines of the primary page were seen; [LEAD] secondary source only; [ABSTRACT] only the arXiv abstract was read. Vendor benchmark numbers are labeled with who measured them. scite was not run: no literature-direction claims are made.

## 1. Agent products, CLIs and workspaces

| Item | Date | Source | What changed | Relevance |
|---|---|---|---|---|
| Conductor winds down, team joins Meta | ann. ~11-03; Cloud no new msgs 11-13, shutdown 11-20 | https://delta.dev/blog/import-conductor-chats [LEAD: competitor blog] | Conductor shuts down; Delta adds "Import Conductor Chats" | Removes the 09-17 fallback for remote lane visibility. Delta stays WATCH (09-17 blockers unrechecked) |
| Cursor token efficiency | 09-23 | https://cursor.com/blog/improved-token-efficiency [DATA-headline] | System prompt about 66% shorter, built-in tools load on demand, cache breakpoints (cold misses about 20% lower), line numbers on every 10th line | Design reference for our instruction-mass lever; per-10th-line numbering is a cheap Read-output idea |
| Cursor Remote Control for local agents | 10-06 | https://cursor.com/changelog/remote-control-local-agents [DATA] | iOS app views and replies to agents running locally; on by default (not Enterprise); machine must stay awake | Only shipped local-agent mobile view after Conductor; Cursor agents only |
| Cursor cloud canvases + Environments API beta | 10-16 | https://cursor.com/changelog/cloud-agent-canvases-and-environments [DATA] | Programmatic cloud-env create/manage; envs up to 300 repos, load 5x faster | Cloud-first; no fit |
| Cursor Agent SDK | 10-20 | https://cursor.com/changelog/agent-sdk [DATA] | Agent = folder (`instructions.md`, `tools/`, `skills/`, `mcp-connections/`, `channels/`), with `agent-sdk dev/validate/deploy`, evals asserting on fixed messages, and wake-ups on PR/CI/Slack/webhook/cron | The "agent as a folder + eval + channel" shape resembles our skills + lanes. Cursor-hosted |
| Cursor live apps, voice chat, Projects multiplayer | 11-05 / 11-06 / 11-10 | cursor.com/changelog/build-live-apps, /voice-chat, cursor.com/blog/projects-multiplayer [DATA-headline] | App hosting; realtime voice to agents (Grok Voice); shared team context and memory with cross-teammate agent coordination | Team features; ignore |
| Cursor CLI hooks gap | CLI 2026.11.05 | https://forum.cursor.com/t/…/177989 [LEAD: user bug report] | User-level `~/.cursor/hooks.json` does not fire in the CLI (project-level does); `stop` does not fire under `-p` | Matters only if Cursor CLI lanes come back (reviews are off Cursor per routing rules) |
| Google Jules turndown | ann. 10-29; gone 12-31 | https://jules.google/docs/changelog/2026-10-29/ [DATA-headline]; read-only after 11-11 [LEAD datastudios] | Jules ends; work folds into Antigravity | Nothing to migrate (not used) |
| Antigravity plugin marketplace; knowledge-work push; cloud execution coming | 10-29 / 11-09 / ~10-31 | antigravity.google/blog/plugin-marketplace-in-antigravity, /antigravity-for-knowledge-work [DATA-headline]; cloud toggle [LEAD testingcatalog]; IDE/ACP integration [LEAD] | Marketplace, cloud runs in progress | Memory verdict stands (managed-account gate on our domain); ignore |
| Gemini CLI 0.61 to 0.70 | weekly, 09-23 to 11-19 | `gh release view` google-gemini/gemini-cli [DATA] | Small features: `models` command / `--list-models` (0.67), IDE companion bridged into container sandboxes (0.67), `/stats heatmap` (0.69), re2js linear-time policy matching (0.70) | No new agent primitive; critique-only policy unchanged |
| opencode 2.2.0 | 10-27 | `gh release view v2.2.0 -R anomalyco/opencode` [DATA] | Desktop plugins; **plugins attach keyed session instructions** (`ctx.session.instructions.entry.put/list/remove`) added as small updates at the next step, so the cache is not busted and entries survive compaction and reverts; per-provider prompt-cache TTLs | The keyed-instruction primitive is the mechanism our reminder hooks approximate; CC has no equivalent (compare CC's mid-conversation system messages) |
| opencode 2.3.0 | 11-13 | `gh release view v2.3.0` [DATA] | **Subagents run in the background by default**, return the session ID at once and report when idle; experimental MCP events | Affects `lane --worker opencode`: subagent calls no longer block; check lane result capture. v2.0.0 date not found (no tag of that name) |
| Pi 1.0.0 / 1.6.0 | 10-01 / 11-20 | `gh release view` badlogic/pi-mono [DATA] | 1.0: fullscreen TUI, codemode about 40% fewer prompt tokens, MCP OAuth hardening. 1.6: GPT-6.2 Astra/Sol (Sol default), extension `render()` breaking change, notice when OpenAI drops reasoning items (`prefix_mismatch`) after compaction | Pi-harness study memo (08-01) is now a major version behind |
| Amp | 10-29 to 11-21 | ampcode.com/news/{visualize-this,gitlab,spaces,runner-portals,boxes,bye-bye-dial,amp-for-windows,puck-in-the-car} [DATA-headline] | Spaces (one agent that spawns and coordinates many), Boxes (always-on hosted computers), the "Dial" effort modes replaced by a model selector (11-12) | Ignore; the Dial reversal is a small signal that hidden effort routing did not satisfy users |
| Devin Desktop (ex-Windsurf) / Devin CLI; Devin Bots | 10-17 to 11-17 | vibecoding.inc, Fortune [LEAD] | Background daemon sessions in Devin CLI v3000.1 (11-16), MCP server controls, persistent coordinator "Devin Bots" (11-17) | Ignore |
| GitHub Copilot | 10-26 to 11-17 | github.blog/changelog/2026-10-28-agent-merge-…, 2026-10-28-copilot-code-review-…max…, 2026-11-17-github-copilot-evals-…, 2026-11-17-copilot-code-review-adaptive-effort… [DATA-headline] | Agent Merge watches and fixes PRs in the cloud; code review "Max" plus approvals; Copilot Evals public preview; adaptive-effort review; browser interaction | Ignore (GitHub-hosted, no local primitive) |
| Grok Build | rebrand ~09-22; open-sourced ~10-28 | cmdbrief, tools4all, neuralminute [LEAD] | xAI terminal agent (Grok CLI renamed), with sessions, plan mode and worktrees; reportedly $8 bundle | Ignore; reviews are off Grok per routing rules |
| Kimi Code CLI 2.5 / 2.7 | 11-04 / 11-19 | aws.amazon.com/blogs/machine-learning/use-kimi-code-cli-with-models-on-amazon-bedrock [DATA-headline]; freedom.tech [LEAD] | Session forking, multi-directory skill merging, SSH/Docker envs (2.5); native Bedrock provider (2.7). Old `MoonshotAI/kimi-cli` last tag 1.52.0 (09-22) | Confirms 09-17 "don't invest in kimi-cli" (successor is Kimi Code) |
| Zed | 1.28 to 1.30-pre | `gh release list` [DATA: tags only] | Not read beyond tags | Gap |
| Cline / Roo | Cline 4.1.27 (11-21); Roo last 3.54.0 (05-15) | `gh release list` [DATA] | Roo has no release in 6 months (probe covers tagged releases only) | Ignore |

Consumer agents, outside the ranking: OpenAI **dots** (09-29, https://openai.com/index/introducing-dots/ [DATA-headline]), Anthropic **Claude Duet** research preview by waitlist (10-21, https://claude.com/resources/articles/claude-duet [DATA-headline]).

## 2. Protocols and standards

| Item | Date | Source | What changed | Relevance |
|---|---|---|---|---|
| MCP spec | none after 2026-07-28 | `gh release list -R modelcontextprotocol/modelcontextprotocol` [DATA; tagged releases only, open SEPs not scanned] | No new revision | fastmcp/MCP plan unchanged |
| MCP python-sdk 2.3.0 | 10-02 | `gh release view v2.3.0` [DATA] | `httpx2>=2.10`; an invalid `x-mcp-header` annotation now fails at registration (previously a 07-28 client silently dropped the tool); empty `_meta`/`params` omitted on legacy connections; `ctx.meta` is `None` not `{}` | Scope against our pins (we sit on mcp 1.27 via fastmcp 3.4.2 per 09-17); relevant only when moving to 2.x |
| MCP ts-sdk 2.4.0 | 10-23 | `gh release view v2.4.0` [DATA] | **Skills over MCP (SEP-2640)**: server publishes a skills folder (`loadSkills`, `skills.attach`), client lists, reads and verifies them; experimental. `x-mcp-header` on `number` rejected | Watch: a standard way for a remote server to ship skills |
| Agent Skills donated to AAIF (Linux Foundation) | 10-22 | anthropic.com/news/donating-agent-skills-to-the-agentic-ai-foundation; linuxfoundation.org press [DATA-headline] | AAIF adds Agent Skills, Open Responses, OpenEnv, OpenSandbox as projects; AAIF publishes a skill-porting guide (11-17) | Our SKILL.md + `.agents/skills` layout is now the vendor-neutral standard; nothing to change. OpenSandbox is an unread lead on sandboxing |
| A2A | last v1.0.1 (05-28) | `gh release list -R a2aproject/A2A` [DATA] | Nothing in window | Ignore |
| ACP (Agent Client Protocol) | — | explainer + Antigravity forum [LEAD] | Adoption spreading (Antigravity, JetBrains); no spec release found | Ignore |
| AGENTS.md | — | `openai/agents.md` has no releases | No versioned change found | — |

## 3. Anthropic and OpenAI platform features for agent builders

Sources: https://platform.claude.com/docs/en/release-notes/overview (fetched as `.md`) and https://developers.openai.com/api/docs/changelog.md, both read in full for the window [DATA].

| Item | Date | What changed | Relevance |
|---|---|---|---|
| Anthropic: inline tools in mid-conversation system messages, beta `inline-tools-2026-09-15` | 09-22 | Add, change or version-move a tool without editing `tools`, so the prompt cache stays valid; with `mcp-client-2026-09-15` the definition can be an MCP toolset | API-side; the cache-preserving pattern matches opencode's keyed instructions |
| Anthropic: cache diagnostics GA | 09-23 | `diagnostics` object on Messages | Serves `eval-token-costs.md` for API calls |
| Anthropic: refusal billing resumed for `bio`/`frontier_llm`/`reasoning_extraction` pre-output refusals | 09-24 | Those refusals are now billed | A metered call that trips the classifier now costs money |
| Anthropic: Max/Ultra/Team plans include monthly API credits | 10-07 | Claimable credits ([api-credits-for-subscribers]) | Possibly a $0 route for critical metered reviews; the operator decides on claiming |
| Anthropic: Managed Agents dynamic workflows (`multiagent_20261001`) | 10-09 | The agent writes a program that runs many agents in phases; the server runs it in the background | Hosted version of our fan-out lanes; ignore (subscription-only rule) |
| Anthropic: OTel export beta | 10-14 | Spans for Messages and Managed Agents | Only if we ever move hook telemetry to OTel |
| Anthropic: API version `2026-10-21` + SDK majors (Python 2.0.0, TS 1.0.0, ant CLI 2.0.0) | 10-21 | Version-dependent and SDK-only changes in migration guide | **Scope against installed pins** (09-17: anthropic py 1.x installed); read migration-2026-10-21 before the next resolve |
| Anthropic: message threads beta `message-threads-2026-08-12` | 11-02 | API keeps the conversation; each request sends only new messages; 5-min expiry | Lower TTFT and request size for metered agent loops; relevant to llmx anthropic-direct only |
| Anthropic: Fable 5.2 / Mythos 5.2 | 11-09 | $8/$40, prefix check enforced on all accounts, Fable 5.2 thinking blocks unreadable by other models, advisor-tool executor/advisor constraints, fast mode $16/$80 | lane-harness covers model routing; the advisor constraint matters for any API advisor use |
| Anthropic: self-hosted Managed Agents | 11-12 | Whole service on own infra | Ignore |
| OpenAI: GPT-6.1 Sol + Responses multi-agent beta | 09-29 | $2/$10; model delegates to subagents inside one Responses request; Agents API computer use | Watch |
| OpenAI: Agents API sandboxes prewarm, active-turn billing; office skills | 10-09 / 10-16 | — | Ignore |
| OpenAI: 12-hour prompt caching | 10-20 | Cache writes 2.5x input | Relevant to metered GPT review loops hours apart |
| OpenAI: Agents API scheduled automations | 10-23 | Agent can schedule its own follow-ups | Hosted version of our wakeup/launchd pattern |
| OpenAI: ChatGPT Pro/Business up to $500/mo API credits | 10-28 | Claim by linking an API org | Matches the routing note that the $500 grant ran dry; the benefit is monthly, so recheck before planning |
| OpenAI: Agents API `auto_review`, background compaction default, time awareness | 10-30 | A model approves tool and permission requests | Same pattern as Codex Guardian, already rejected in 09-17 "Not promoted" |
| OpenAI: GPT-6.2 Astra/Sol; background completion windows (2 h -30%, 8 h -40%); Flex not on new models | 11-17 | Responses reasoning-preservation change on prefix edit | lane-harness covers models; background windows could replace `--flex`-style discounts for GPT batch work |
| OpenAI Agents SDK py 0.24.0 / 0.25.0 / 1.0.0-alpha.1 | 10-15 / 11-18 / 11-20 | `gh release view` [DATA] | 0.25: Runloop removed, compaction session defaults to `gpt-6-luna`, MCP v2 concurrent. 1.0a1: **`CodexProvider` embeds Codex Core rust-v0.166.0 via PyO3**, no `codex app-server` process | Watch: Codex in-process from Python could replace codex-cli subprocess lanes once it leaves alpha |
| Claude Agent SDK py 0.2.170 to 0.2.187 | to 11-20 | changelog [DATA] (raw CHANGELOG on main lags at 0.2.178) | `HookMatcher(on_failure="block")` (0.2.177); parallel tool calls no longer dropped from `get_session_messages` (0.2.170); typed hook outputs (0.2.166) | The 0.2.170 fix matters for any SDK-based transcript reader |

## 4. Agent evals and benchmarks

| Item | Date | Source | Headline numbers (who measured) | Relevance |
|---|---|---|---|---|
| METR Q4 2026 capability update | 11-20 | https://metr.org/blog/2026-11-20-q4-2026-capability-update/ [DATA] | METR, 15 models, coverage through Opus 5.5 and GPT-6 Astra (not Fable 5.2 / GPT-6.2): TH1.1 (222 tasks, up to 30 h) saturated; TH1.1+TH2 doubling about 3.6 months; up to 27 h on verifiable TH2; median placement 96th to 98th percentile in Al Zimmermann contests; swarms help on verifiable fast-feedback tasks only; model judges overestimate quality against an expert scorer | Supports verifier-conditioned scope and the rule that a model judge does not verify taste |
| SWE-Bench Pro V2 | arXiv 10-16 (blog shows 9/22) | arXiv 2610.24206 [ABSTRACT]; labs.scale.com/blog/swe-bench-pro-v2 | Scale Labs: 480 of 731 tasks repaired or retired; 642 tasks; frontier agents up to 99.4%; 51-task Hard split ranges 52.9 to 98.0%; network restricted to the model endpoint, clean re-grade | Pro V1 numbers are now incomparable; V2 is near-saturated except Hard |
| Terminal-Bench 2.1 repairs paper | 11-05 | arXiv 2611.08417 [ABSTRACT] | Stanford/Cornell: issues in about 30% of TB2.0; repairs raise accuracy over 10 pp; Spearman 0.958; longer time limit closes a 20 pp harness gap on GPT-5.4 | Wall-clock budget is part of the measurement spec. TB 4.0/4.1 exist per secondaries [LEAD]; 2.1 is not current |
| Model x harness interaction | 10-23 | arXiv 2610.32483 [ABSTRACT] | Academic: OpenCode, Codex CLI, Pi, DeepAgents x 4 models, 6 benchmarks, 52,168 trajectories; rankings vary by model; OpenCode first cross-model | Supports measuring harness x model, not either alone |
| kw-bench | 10-26 | arXiv 2610.36405 [ABSTRACT] | Single author, one task family (VAT reconstruction), deterministic grading. DeepSeek v4.1 Flash, 2 h: OpenCode .542, micro-cc .528, Claude Code 0, Codex 0. Opus 5.5: Claude Code 1.000, micro-cc .9986 | Supports our DeepSeek-on-opencode lane choice; weak evidence (n=1 family) |
| Strands 94k-trial harness cost study | 10-13 | strandsagents.com/blog/we-ran-94000-trials-… [DATA; vendor-measured, Strands won] | 8 benchmarks, 12 models, 6 harnesses. Anthropic models: $0.74 to $1.57/trial (Claude Code highest, accuracy slightly below cheapest); accuracy spread 2.75 / 4.84 / 5.00 pp vs cost spread 2.1x / 2.4x / 3.1x (Anthropic / OpenAI / open-weight) | Directional: harness drives cost more than accuracy. Our tokens are subscription, so the cost matters as latency and limits |
| SWE-bench Verified self-report inflation | 11-05 | dev.to [LEAD] | HF board: 9 self-reported rows exceed the official max of 79.2, 0 verified | Treat vendor Verified claims as claims |
| OSWorld 2.1 | ~11-20 | siplots [LEAD] | Top agents finish at most 44% of tasks while passing up to 79% of checks | Partial credit hides incompleteness |
| METR alignment eval tells | 11-16 | metr.org/notes/2026-11-16-measuring-alignment-eval-tells [DATA-headline] | Models sometimes tell alignment evals from capability evals | Eval-design caveat |

## 5. Trending open-source agent tooling

Instrument: `gh search repos --topic {claude-code,coding-agent,agent-skills,mcp} --created ">2026-09-10" --sort stars` run 2026-11-23. It sees only topic-tagged repos created in the window. Star counts come from the API [DATA]; descriptions are repo blurbs, not READMEs I read. No adopt-candidate is named from this instrument.

| Repo | Stars / created | Blurb | Matters to us? |
|---|---|---|---|
| yetone/magpie | 39,989 / 09-23 | Menu-bar router: "Codex on DeepSeek, Claude Code on Kimi" | No; llmx + `lane --worker` already route models across harnesses, and kw-bench says off-home-model lab harnesses can fail |
| google/elephant-goldfish-model | 22,077 / 09-13 | Plugin for designing and reviewing software with agents | Watch; read once as a review-design reference against `/critique` |
| ccch1mneyyy/dsh-Go | 30,102 / 10-25 | "DeepSeek Harness" on a phone, with desktop remote control | No; the DeepSeek Harness itself (in the Strands study) is unread [LEAD] |
| microsoft/TokenEconomizer | 7,941 / 10-13 | "Experience-driven black-box cost control for coding agents" | Watch; same goal as `eval-token-costs.md`, mechanism unread |
| erkamyaman/rust-anything | 7,843 / 11-16 | Rewrite an app piecewise, checked against recorded behavior | No consumer; the record-then-check verifier pattern is already ours |
| ZiChuanLan/agent-purge | 2,048 / 10-25 | Replace or inject system prompts across codex/claude/opencode/grok/omp | No; we already reconcile instruction files via parity sync |
| mdiri-ai/SoduWork | 6,791 / 10-29 | Self-hosted multi-harness, multi-agent team engine | No (team product) |
| Skill bundles (rea-video, replica-skill, pixelfx, logo-design-skill, Claude-BugHunter …) | 7K to 20K | Domain skill packs | Ignore; skills-marketplace memo (06-13) trust-channel caveat applies |

## Ranking

- **Adopt-candidate:** none outright. The closest is **opencode 2.3 background subagents**, which require one `lane --worker opencode` check that result capture still works when subagents return before finishing.
- **Watch:** OpenAI Agents SDK `CodexProvider`, which embeds Codex Core in-process (until it leaves alpha). Anthropic message threads, to see whether llmx anthropic-direct loops gain from it. Skills over MCP (SEP-2640), as a portable skill-distribution channel. Plan-included API credits (Anthropic 10-07, OpenAI 10-28), which could change the economics of metered critical reviews; the operator decides on claiming. opencode keyed session instructions, a cache-safe injection primitive that CC lacks.
- **Ignore:** Cursor Agent SDK, Projects, voice and live apps (Cursor-hosted). Amp, Devin and Copilot features (hosted, team). Grok Build and Kimi Code (no routing role). Antigravity and Jules (managed-account gate). Managed Agents workflows and OpenAI `auto_review` (hosted, or vetoed-pattern LLM approvals). Trending skill bundles.
- **Decision update:** strike Conductor as the remote-visibility fallback in `trending-scout-2026-09-17.md` §1. If remote visibility is ever wanted, re-scout; Cursor Remote Control is Cursor-only.

## Search log

- gh: `gh release list` for 18 repos (gemini-cli, opencode, MCP spec + py/ts SDKs, claude-agent-sdk-python, openai-agents-python, zed, cline, Roo-Code, pi-mono, kimi-cli, agentskills, A2A, agents.md, terminal-bench, SWE-bench; the last four returned no releases). `gh release view` for openai-agents 0.24/0.25/1.0a1, MCP py 2.3.0, ts 2.4.0, pi 1.0.0/1.6.0, opencode 2.2.0/2.3.0, gemini-cli 0.61 to 0.70. `gh search repos` by topic for section 5.
- curl: platform.claude.com release notes `.md`; `developers.openai.com/api/docs/changelog.md` (the bare `/changelog.md` returns HTML; use the `/api/docs/` path); METR Q4 post; Strands blog; Delta blog; Claude Agent SDK raw CHANGELOG.
- Exa (advanced, summaries): Cursor changelog, Antigravity/Jules, Copilot changelog, Devin, Amp, Duet, dots, SWE-bench, METR, Terminal-Bench, model x harness, OSWorld, Grok Build, Kimi Code, AAIF/ACP/AGENTS.md, trending repos, Conductor/Zed/Antigravity. Exa summaries were never used as [DATA]; rows rest on the page text or are tagged.
- Gotcha: an Exa query without `textMaxCharacters` returned 74.6 KB to a temp file. Setting `textMaxCharacters: 200` plus `enableSummary` keeps it inline.

## Could not access or not covered

- Zed release notes (tags only); Antigravity blog bodies; Copilot changelog bodies; ampcode.com bodies (headlines only).
- Terminal-Bench 4.0/4.1 primary page and current leaderboard; SWE-bench Pro V2 leaderboard table; OSWorld 2.1 primary.
- arXiv bodies for 2610.24206, 2611.08417, 2610.32483, 2610.36405 (abstracts only).
- Anthropic API migration-2026-10-21 guide (not read; scope before upgrading the SDK).
- Cursor CLI release notes proper (only forum threads on CLI 2026.09.28 / 2026.11.05).
- Grok Build, Kimi Code, Devin primaries; DeepSeek Harness.
