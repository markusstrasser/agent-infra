claude-opus-5-5

**Verdict:** The roster needs updates, but no newly released model beats a current pick. A grep of the whole model-guide finds no mention of either successor model below.

Two roster rows name an older model than the vendor's current one:
- **GLM-5.2.** Z.ai released GLM-5.3 on 2026-08-18 (open weights on HF 08-25) at the same $1.40/$4.40. LithosAI serves it as `zai-org/GLM-5.3`. Z.ai still lists GLM-5.2, and the roster keeps GLM for its calibration, which nobody has measured on 5.3. So 5.3 replaces 5.2 only if that calibration holds; it is not automatic.
- **kimi-k3.** Moonshot released `kimi-k3.1-pro` on 2026-10-23 at $2/$10, down from K3's $3/$15. Its open weights went up on HF on 2026-11-02 (`moonshotai/Kimi-K3.1-Pro`). AA scores it 46.

Several roster facts also need adding:
- `gemini-3.8-flash`, llmx's `-p google`/vision/batch default, moves to $1.50/$7.50 on 2027-01-01. The end of the intro price was already on file; the new figure equals Hydrogen's price, and Artificial Analysis (AA) scores Hydrogen 54.
- GPT-6.2 models get no Flex. OpenAI offers 2h/8h background windows instead.
- GPT-6.2 Ultrafast on the API is 3x Standard until 2027-02-28 and 6x after. Older ids and included Codex plan usage are already 6x.
- Codex 5-hour message ranges are now published.
- Anthropic shipped API version `2026-10-21` and SDK majors (Python 2.0.0), which reject sampling params.
- Anthropic removes two things on 2026-11-30: Sonnet 4.5 and Opus 4.8 fast mode.
- Small text errors: SKILL.md's description says "GPT-6.2 Astra/Luna", but no 6.2 Luna exists. gemini.md dates Carbon 2026-11-11, while Google's changelog says GA 11-10.

Nothing newer than GPT-6.2, Gemini 4 Neon, Claude Fable 5.2 or Grok 4.7 appears on any vendor page. New candidates for the operator:
- Qwen4-Max ($1.50/$4.50; AA 43, lower than Sol at higher cost per task)
- Meta Muse Ember ($0.10/$0.50; AA 36, level with Haiku 5.5 at a third of AA's cost per task)
- Mistral Large 4 (AA 26)

Independent measures:
- AA: Fable 5.2 leads at 65 (max). Astra is second at 62 for $4 per task. Neon at xhigh scores 61 and Carbon at high 60, at different efforts.
- Terminal-Bench 4.1: Carbon 64.5 vs Neon 61.2, within the confidence intervals.

Fetched 2026-11-23. "Vendor page" means the lab's own docs. Aggregators and OpenRouter served only to locate items. Raw checkpoint log: /private/tmp/claude-501/-Users-alien-Projects-agent-infra/991cca2c-6ec9-4aa0-a1e3-2fe4efc26f72/scratchpad/lane-models.checkpoint.md (rederivable).

## 1. Deltas against the roster

| Vendor | Item | Date (on source) | Exact id | Price in/out per M | Context | Source | Roster line affected |
|---|---|---|---|---|---|---|---|
| Z.ai | GLM-5.3 released ("about a 50% gain over GLM-5.2 on Z.ai Code Bench"); GLM-5.3-Flash 2026-08-26 (320B total, 18B active, native vision) | 2026-08-18 | display name "GLM-5.3" (Z.ai pricing page prints no ids; OpenRouter `z-ai/glm-5.3`) | $1.40 / $4.40, cached $0.26 (same as GLM-5.2); Flash $0.15/$0.50; FlashX $0.37/$1.25 | 1M (Mistral overview and OpenRouter list it; Z.ai page does not state it) | docs.z.ai/release-notes/new-released ; docs.z.ai/guides/overview/pricing | **Missing** from model-guide (grep: no "glm-5.3"). Released before the window, so the `GLM-5.2` row predates it. LithosAI serves `zai-org/GLM-5.3` (1,048,576 ctx, 131,072 out; docs.lithosai.com/models/glm-5-3.md). HF `zai-org/GLM-5.3` created 2026-08-25. AA: GLM-5.3 Max 32 at $5.01/task. Whether 5.3 keeps 5.2's calibration edge is unmeasured |
| Moonshot | Kimi K3.1 Pro on API (weights "by Nov 4", not verified) | 2026-10-23 | `kimi-k3.1-pro`; `kimi-k3.1-pro-highspeed` | $2.00 / $10.00, cached $0.20, 5m write $2, 1h write $4; highspeed $4/$20 (2-3x faster); K3 was $3/$15 | 1,048,576 | kimi.ai/resources/kimi-k3-1-pro-pricing (Kimi's page, updated 11-18); platform.kimi.ai/docs/pricing/chat lists both ids, batch at 60%, price table not rendered | **Missing** from model-guide (grep: no "k3.1"). The `kimi-k3` row names the older model; K3.1 Pro is the cheaper successor. Open weights: HF `moonshotai/Kimi-K3.1-Pro`, created 2026-11-02. AA 46 at $3.68/task. K2 closed to new users 2026-10-31, retired by end of Dec 2026 |
| Google | Carbon GA date | 2026-11-10 | `gemini-4-carbon` | $2/$10 through 11-30, $4/$20 from 12-01 | 1M | aistudio.google.com/docs/changelog | **Minor:** gemini.md says "on the public API 2026-11-11", which is probably the local probe date. Terminal-Bench 4.1 dates the Antigravity+Carbon entry 2026-10-28, so Carbon may have shipped in Antigravity before the API |
| Google | Exact December wording (Carbon and Argon identical): "$2.00 through November 30, 2026. $4.00 starting December 1, 2026."; output "$10.00 through November 30, 2026. $20.00 starting December 1, 2026."; cache $0.10 → $0.20. Batch/Flex $1/$5 → $2/$10; Priority $3.60/$18 → $7.20/$36 | 2026-12-01 | `gemini-4-carbon`, `gemini-4-argon` | as quoted | 1M | aistudio.google.com/docs/pricing (raw HTML, grep) | **Confirms** gemini.md. Adds Batch/Flex/Priority figures. Neon $3/$15 and Hydrogen $1.50/$7.50 carry no date |
| Google | 3.8 Flash intro price ends: "$0.75 through December 31, 2026. $1.50 starting January 1, 2027." Output $3.75 → $7.50 | 2027-01-01 | `gemini-3.8-flash` | $1.50 / $7.50 from 2027-01-01 | 1M | aistudio.google.com/docs/pricing | **Extends** the "Older/pinned: gemini-3.8-flash (llmx default for -p google, vision, batch)" line. The intro end (12-31) is already in CHANGELOG 2026-09-05; new here are the $1.50/$7.50 figure and parity with Hydrogen, which scores higher on AA. Swapping the default is the operator's call |
| Google | Hydrogen positioning: "default model for the Antigravity agent", free tier | 2026-11-12 | `gemini-4-hydrogen` | $1.50 / $7.50, cache $0.075 | 1M | aistudio changelog | **Extends** the Hydrogen row (registered, not routed). Independent: AA 54 at xhigh ($3.16/task) and ARC-AGI-2 92.5 |
| Google | Neon thinking levels per Google: "low, medium, default high, xhigh" | 2026-11-18 | `gemini-4-neon` | $3 / $15 | 1M | aistudio changelog | Consistent with the local probe (Google omits `max`; llmx offers low to xhigh) |
| Google | Routing deprecations: `gemini-2.5-pro` → `gemini-3.8-flash` and `gemini-2.5-flash` → `gemini-3.5-flash-lite` on 2026-12-01; `gemini-omni-1.1-flash` → 1.2 on 2026-12-03; new paid projects default `store=true` from 10-26 | 11-02 / 11-05 / 10-26 | as named | at target rates | — | aistudio changelog | New. No roster id affected |
| OpenAI | Terra and Luna remain listed and priced, with no deprecation notice | GPT-6.1 Terra released 2026-10-26 | `gpt-6.1-terra`, `gpt-6-luna` | Terra $1/$5; Luna $0.10/$0.50 | 1.05M / 128K out | developers.openai.com/api/docs/models ; /changelog ; /deprecations | **Fact for the operator:** the roster folds "former Luna/Terra callers" into Sol at 20x Luna's price, but OpenAI still lists both as current. AA: Terra Max 51 at $0.96/task vs Sol Max 57 at $1.01 |
| OpenAI | No Flex for 6.2. Raw text: "We won't be adding Flex to new models." Flex table holds `gpt-6-astra`, `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-luna`. Background completion windows (Responses beta, 11-17) for `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`: "30% lower than Standard for the two-hour window and 40% lower for the eight-hour window" | 2026-11-17 | — | Sol 2h ≈ $1.40/$7.00, 8h ≈ $1.20/$6.00 (derived) | — | developers.openai.com/api/docs/pricing and /changelog (raw HTML, grep) | **Extends** the GPT rows and llmx metered-route notes. A flex call on 6.2 has no tier to use. Background windows are the discount route for metered bulk GPT |
| OpenAI | Ultrafast price. Raw: "Ultrafast costs 3 times the Standard rate through February 28, 2027, and 6 times the Standard rate starting March 1, 2027 (Pacific time)." Codex plan: Ultrafast uses 6x of included usage now; purchased credits pay 3x until 2027-02-28, then 6x | 2027-03-01 change | `gpt-6.2-astra`, `gpt-6.2-sol` | printed Ultrafast: `gpt-6.2-astra` $24/$120 (cached $1.20), `gpt-6.2-sol` $6/$30; older `gpt-6-astra` $60/$300 and `gpt-6.1-sol` $12/$60 (6x) | — | api/docs/pricing (raw); learn.chatgpt.com/docs/pricing | **Refines** llmx-routing.md "Ultrafast is 6x Standard". That holds for included plan usage and older ids. On the API and credits, 6.2 is 3x until 2027-03-01 |
| OpenAI | Long context (>272K input) costs 2x input and 1.5x output: Astra $16/$60, Sol $4/$15. Fast (renamed from Priority 2026-07-30) costs 2x. 12-hour prompt caching from 10-20 (write 2.5x input). Pro/Business up to $500/month API credits from 10-28 | various | — | as stated | — | api/docs/pricing; changelog | The 272K tier is **already on file** (models/gpt-6.2-astra.md:6, gpt-6.2-sol.md:6). New: 12h caching. Credits sentence, raw: "Eligible ChatGPT Pro and Business subscribers can now claim up to $500 per month in free API credits as a subscription benefit." This is monthly, so the "$500 grant ran dry" note in llmx-routing.md may describe one month's allotment |
| OpenAI | Codex included usage, Plus/Business, local messages per 5 h: Astra 6-50, Sol 17-180; "Pro plans currently have no five-hour limit"; weekly limits may apply | current | — | credits: Astra 200/10/1,000 per M; Sol 50/2.5/250 | — | learn.chatgpt.com/docs/pricing (developers.openai.com/codex/pricing 308-redirects) | **New** plan-headroom numbers; Sol has about 3.5x Astra's headroom |
| Anthropic | No new model after Fable/Mythos 5.2 (11-09). Fable 5.2 fast mode: `speed: "fast"`, "up to 2.5x output speed" | 2026-11-09 | `claude-fable-5-2` | fast $16 / $80 | 1M / 128K | platform.claude.com/docs/en/release-notes/overview | **Already on file** (BENCHMARKS.md:110, fable-5-2-system-card.md:6). No change |
| OpenAI / local | SKILL.md line 3 description says "GPT-6.2 Astra/Luna". OpenAI lists only `gpt-6-luna`; no 6.2 Luna exists | — | — | — | — | developers.openai.com/api/docs/models | **Small contradiction** in SKILL.md frontmatter |
| Anthropic | API version `2026-10-21`: `temperature`/`top_p`/`top_k` return 400. New SDK majors default to it: Python 2.0.0, TypeScript 1.0.0, Go 2.0.0, Java 3.0.0, `ant` CLI 2.0.0 | 2026-10-21 | — | — | — | release notes; model-deprecations page | **Extends** the opus-5-5 SDK notes (written for SDK 1.x). Affects anthropic-direct callers that pin sampling params |
| Anthropic | Message threads beta (`message-threads-2026-08-12`): server keeps conversation state; expires 5 min after last request, deleted within 1 h. Request size limit raised to 128 MB (10-28) | 2026-11-02 | — | — | — | release notes | **New.** A server-side analogue of `llmx --session` on the metered route |
| Anthropic | Claude Code plans: Pro and Max have 5-hour and weekly limits; Max has "a separate weekly limit for Fable"; no numbers printed | page "updated over 3 weeks ago" | — | — | — | support.claude.com/en/articles/11145838 | Consistent with the Fable allowance on file; no numeric change readable |
| Alibaba | Qwen4-Max GA (Alibaba press release 2026-11-16; Vals lists 11-15) | 2026-11-16 | `qwen4-max` | $1.5 / $4.5 (Singapore, Virginia); $1.413/$4.24 elsewhere; batch China-only | 1,000,000; out 131,072 (262,144 thinking); efforts low/high/xhigh | alibabacloud.com/help/en/model-studio/qwen4-max ; alibabagroup.com/en-US/document-2060139246777270272 | **New candidate.** AA 43 at $3.27/task: lower than Sol (57 at $1.01) on AA at higher cost per task (one index) |
| Meta | Muse Ember | 2026-11-09 | `muse-ember-1.0` | $0.10 / $0.50, cached $0.004; >200K prompt $0.30/$1.50 | 1M; 512K out | research.meta.ai/blog/muse-ember | **New candidate** at the Haiku 5.5 tier. AA Index 36 vs Haiku 5.5 36, cost per AA task $0.14 vs $0.41, AA Coding Agent Index 46 vs 37; FrontierCode 2.0-AA 27.2 vs Haiku's 34.9. Meta-internal rows are vendor claims |
| Mistral | Mistral Large 4 GA (public preview from 10-06) | 2026-11-05 | page shows "mistral-large-4+2" (unclear); OpenRouter `mistralai/mistral-large-4-0` | $0.70 / $2.10, cached $0.07 | 1M | docs.mistral.ai/models/mistral-large-4-0 | Off the frontier (AA 26) |
| xAI | Nothing newer than Grok 4.7; long-prompt tier listed | n/a (page undated) | `grok-4.7` | $2/$6 under 200K prompt, $4/$12 at or above | 500K | docs.x.ai/docs/models | Consistent. AA: Grok 4.7 xhigh 35 at $7.77/task, low on AA for its cost per task |
| DeepSeek | No new model since V4.1-Flash-1017 (10-17, before the window). 11-13 app APIs (search, file, URL, safety, OCR/ASR/TTS). No V4.1-Pro | 2026-11-13 | `deepseek-flash` | unchanged | 1M | api-docs.deepseek.com/updates | Consistent. AA: V4.1 Flash 1017 Max 33 at $0.60/task |
| MiniMax | MiniMax M3.1 Flash marked NEW on minimax.io; OpenRouter dates it 2026-10-19 (just before the window) at $0.075/$0.30, 1,048,576 | ~2026-10-19 (OpenRouter, not vendor) | OpenRouter `minimax/minimax-m3.1-flash` | $0.075/$0.30 (OpenRouter) | 1M (OpenRouter) | minimax.io/news (nav only); openrouter.ai/api/v1/models | Not on the roster. Vendor date and price unread |
| Others (located, not vendor-verified) | Thinking Machines Inkling 2 Small (11-05, OpenRouter $0.30/$1.00, ARC-AGI-2 81.7) and Inkling 2 Mini (11-20/21, OpenRouter $0.075/$0.30); Tencent Hy4 (11-04, AA 35) and Hy4 flash (11-16); Cognition SWE-2 Flash (11-04); Merkium Proximus Preview (11-20, not GA) | — | — | — | — | capitalandcompute.net/blog/new-ai-models-november-2026 ; OpenRouter | Below the frontier on AA where scored; listed for completeness |

## 2. Independent measurements in the window

| Measurer | Model | Number | Date | Source |
|---|---|---|---|---|
| Artificial Analysis | Intelligence Index / cost per task: Fable 5.2 Max 65 / $26.54; GPT-6.2 Astra Max 62 / $4.00; Gemini 4 Neon xhigh 61 / $6.44; Carbon high 60 / $7.76; Opus 5.5 Max 59 / $10.04; GPT-6.2 Sol Max 57 / $1.01; Sonnet 5.5 Max 55 / $10.02; Hydrogen xhigh 54 / $3.16; GPT-6.1 Terra Max 51 / $0.96; Argon high 50 / $9.95; Kimi K3.1 Pro 46 / $3.68; Qwen4 Max 43 / $3.27; Haiku 5.5 Max 36 / $0.41; Muse Ember Max 36 / $0.14; Grok 4.7 xhigh 35 / $7.77; DeepSeek V4.1 Flash 1017 Max 33 / $0.60; GLM-5.3 Max 32 / $5.01; Mistral Large 4 high 26 / $2.06 | page undated; read 2026-11-23 | artificialanalysis.ai/leaderboards/models |
| Artificial Analysis (on Meta's page) | Muse Ember vs Haiku 5.5 vs GPT-6 Luna: Coding Agent Index-AA 46/37/31; AutomationBench-AA 37.8/13.9/20.2; FrontierCode 2.0-AA 27.2/34.9/25.2 | 2026-11-09 | research.meta.ai/blog/muse-ember |
| ARC Prize | ARC-AGI-2 / ARC-AGI-3 Standard / cost (unit unstated): Astra 95.8 / 70.3 / $24.2K; Carbon 94.2 / 65.1 / $7.2K; Fable 5.2 93.8 / 81.2 / $21.9K; Opus 5.5 93.3 / none; Hydrogen 92.5 / none; Argon 91.3 / 49.8; Sol 85.8 / 54.9 / $5.5K; Inkling 2 Small 81.7 / 0.3; DeepSeek V4.1 Flash 1017 78.1 / 0.2; Haiku 5.5 61.3 / 0.5. Neon not listed | "Date" column is the release date; read 2026-11-23 | arcprize.org/leaderboard |
| Terminal-Bench 4.1 | Copilot+Copilot Fusion max 71.2 ±2.9; Claude Code+Opus 5.5 max 65.8 ±3.1; Claude Code+Fable 5.2 max 65.8 ±2.8; Antigravity+Carbon high 64.5 ±3.2; Claude Code+Sonnet 5.5 max 63.9 ±3.0; Codex+Astra max 62.1 ±2.3; Codex+Sol max 61.5 ±2.8; Antigravity+Neon xhigh 61.2 ±2.8 | column labeled "Release Date"; read 2026-11-23 | tbench.ai/leaderboard |
| METR | No window models; page "no longer actively updated" since 2026-09-08 | 2026-09-08 | metr.org/time-horizons |
| Vendor claims (not independent) | Neon CWE-bench v2 70.7 (Google); GLM-5.3 "matches Mythos 5 in white-box code review" (Z.ai); Muse Ember Terminal-Bench 4.0 40.9, OSWorld 2.1 69.5 (Meta) | — | vendor pages above |

Reading: Neon scores above Carbon on AA (61 vs 60) at 83% of Carbon's cost per task, which supports the local Neon-vs-Carbon trial. Carbon leads Neon on Terminal-Bench 4.1 (64.5 vs 61.2, within CIs), and ARC-AGI-3 has no Neon entry. On AA, Sol at $1.01/task scores above every non-US model and Sonnet 5.5.

## 3. Upcoming dated changes

| Date | Change | Source |
|---|---|---|
| 2026-11-30 | Anthropic retires `claude-sonnet-4-5-20250929` (and `claude-sonnet-4-5`) → `claude-sonnet-5-5` | platform.claude.com model-deprecations |
| 2026-11-30 | Anthropic removes fast mode for Opus 4.8 (deprecated 10-30) → Opus 5.5. Opus 4.8 itself stays active | release notes 2026-10-30 |
| 2026-11-30 | OpenAI shuts down `/v1/prompts`, reusable prompt objects and Agent Builder; Evals goes read-only | api/docs/deprecations |
| 2026-12-01 | Gemini 4 Carbon and Argon: $2/$10 → $4/$20 (Batch/Flex $1/$5 → $2/$10; cache $0.10 → $0.20) | aistudio.google.com/docs/pricing |
| 2026-12-01 | `gemini-2.5-pro` → `gemini-3.8-flash`; `gemini-2.5-flash` → `gemini-3.5-flash-lite` (routed at target rates) | aistudio changelog 11-02 |
| 2026-12-03 | `gemini-omni-1.1-flash` → `gemini-omni-1.2-flash` | aistudio changelog 11-05 |
| 2026-12-11 | OpenAI shuts down `gpt-5`, `gpt-5-mini`, `gpt-5-nano`, `gpt-5-pro`, `o3`, `o3-pro` | api/docs/deprecations |
| end of Dec 2026 | Moonshot retires all K2 models (closed to new users from 2026-10-31) | platform.kimi.ai/docs/pricing/chat |
| 2027-01-01 | `gemini-3.8-flash` $0.75/$3.75 → $1.50/$7.50 (cache $0.075 → $0.15) | aistudio.google.com/docs/pricing |
| 2027-01-14 | OpenAI shuts down `gpt-4o-*` and `gpt-4.1(-mini)` snapshots | api/docs/deprecations |
| 2027-03-01 | OpenAI Ultrafast (Astra, Sol): 3x → 6x Standard on API and purchased credits | api/docs/pricing; learn.chatgpt.com/docs/pricing |
| 2027-04-01 | OpenAI shuts down `gpt-5.1`, `gpt-5.3-codex`, `gpt-5.4-nano` | api/docs/deprecations |
| TBA | OpenAI Flex retirement (Flex only on `gpt-6-astra`, `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-luna`) | api/docs/pricing |
| floors, not retirements | Anthropic "not sooner than": `claude-opus-4-5-20251101` 2026-11-24; `claude-haiku-4-5-20251001` 2026-10-15 (still Active; claude-cli helper model) | model-deprecations |

## 4. Search log

| Step | Route | Result |
|---|---|---|
| Anthropic | WebFetch platform.claude.com models overview, model-deprecations, release-notes/overview | OK. Release notes read for characters 0 to 100K only; that covers 10-15 to 11-17 |
| Anthropic plans | WebFetch support.claude.com 11145838 | OK, no numbers on the page |
| OpenAI | WebFetch api/docs/models, /changelog, /pricing, /deprecations; curl+grep of raw pricing and changelog HTML for Flex, Ultrafast and background text | OK. The raw grep corrected the WebFetch paraphrase: Flex also covers `gpt-6-astra` and `gpt-6.1-sol` |
| Codex | developers.openai.com/codex/pricing → 308 → learn.chatgpt.com/docs/pricing | OK |
| Google | ai.google.dev pricing and changelog → 301 → aistudio.google.com. WebFetch of pricing refused (it read the page's own instructions as an injection); curl plus HTML-strip plus grep worked. Changelog via WebFetch OK | OK |
| Locators | Exa advanced search (window 10-21+); capitalandcompute.net November list; cloudquell.com; OpenRouter `api/v1/models` curl filtered `created >= 2026-10-21` (47 of 476) | OK. OpenRouter is the best completeness net and surfaced Kimi K3.1 Pro and GLM-5.3 |
| Z.ai | docs.z.ai pricing and release notes | OK. No ids or context on the pricing page |
| Moonshot | platform.moonshot.ai → 301 → platform.kimi.ai (price table JS-rendered, not read); Exa → kimi.ai/resources pricing page, simonwillison.net | Price taken from Kimi's resources page and corroborated by 3 secondaries |
| xAI | docs.x.ai/docs/models | OK, no dates |
| DeepSeek | api-docs.deepseek.com/updates | OK |
| Alibaba, Meta, Mistral | alibabacloud Model Studio qwen4-max; research.meta.ai Muse Ember; docs.mistral.ai overview and Large 4 page | OK |
| MiniMax | minimax.io/news | Navigation only; no dates or prices |
| Measurements | artificialanalysis.ai/leaderboards/models; arcprize.org/leaderboard; tbench.ai/leaderboard; metr.org/time-horizons | OK |
| LithosAI | curl docs.lithosai.com/llms.txt | Lists DeepSeek-V4.1-Flash, GLM-5.3, GLM-5.3-Flash. Prices are console-only |

## 5. Could not access or did not verify

- **arena.ai (LMArena):** lmarena.ai 301-redirects to arena.ai, which returned 403. No Arena numbers.
- **swebench.com:** the leaderboard is JS-rendered and came back truncated. No SWE-bench Verified or Pro numbers in the window.
- **vals.ai/models:** the Vals Index was not in the page text. Only release dates were readable (Qwen 4 Max listed 11-15, Alibaba says 11-16).
- **Epoch AI:** not fetched (turn budget).
- **Moonshot console:** the price table did not render. The kimi-k3.1-pro price comes from Kimi's own resources page. The open-weight release "by Nov 4" is unverified.
- **MiniMax:** M3.1 Flash date and price come from OpenRouter only. No MiniMax M4 seen.
- **Exact API ids not printed by the vendor:** GLM-5.3 (Z.ai shows display names only) and Mistral Large 4 ("mistral-large-4+2" on the page; OpenRouter `mistral-large-4-0`).
- **Anthropic pricing page:** not fetched separately. The overview's prices and cache notes were used.
- **Anthropic release notes:** characters past 100K, all older than 10-15, were not read.
- **Google deprecations page:** not fetched. Deprecations were taken from the changelog.
- **Numeric Claude Code plan limits:** not published on the support page.
- **Copilot Fusion** tops Terminal-Bench 4.1 (71.2). It is GitHub's model or system and was not identified further.
- **Claude plan pricing page** (claude.com/pricing) was not fetched. The Anthropic news listing (anthropic.com/news, 10-15 to 11-22) shows no system-card revision, prompting guide or plan/usage-limit post; the only model post is Fable/Mythos 5.2 on 11-09. The platform prompting-guide pages were not re-read.
- **Rate limits:** no rate-limit change found on any vendor page in the window, apart from Opus 5.5 fast mode's default limits (10-15, before the window) and Omni 1.2's doubled limits.
- **OpenRouter prices** sometimes differ from vendor prices (GLM-5.3 shows $0.07/$1.40 on OpenRouter vs $1.40/$4.40 on Z.ai). Vendor figures are used throughout.
