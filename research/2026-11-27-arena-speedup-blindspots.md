# Frontier Model Blindspots on 10×–100× Engineering Speedups: `arena` Case Study

**Date:** 2026-11-27
**Repo studied:** `/Users/alien/Projects/arena` (Rust WotLK arena port against AzerothCore `3f2969d`)
**Models audited:** Claude Opus 5.5 (`claude:a3f026cd`, `claude:f2643b6a`), GPT-6 Astra (`codex:01a1a046`), Claude Fable 5.2 (`claude:5423ff69`)
**Empirical counter-evidence commits (`arena`):** `3ca9d637`, `432f8358`, `e7414522`, `67b28b19` (2026-11-27)

## Core Finding

Across four weeks of explicit operator pushes for 10×–100× porting and landing speedups, three different frontier models (Opus 5.5, GPT-6 Astra, Fable 5.2) independently concluded that no large structural speedup existed — capping estimates at **1.4×–2×** and proposing either more hardware (dedicated Hetzner AX102 servers) or deeper orchestration around the existing serial loop.

On 2026-11-27, four concrete changes proved three of those assumed ceilings false in one day:
1. **~100× on SQL table porting (`e7414522`):** Replaying pinned `spell_proc.sql` plus 45 chronological `updates/db_world/*.sql` files in SQLite generated all **894 effective rows** (replacing 82 hand-copied rows) with **558/558** AzerothCore oracle runs byte-identical, **3,200/3,200** `arena-core` tests passing, and **0 rows filtered**. Restoration Druid's missing `spell_proc` backlog dropped from **59 → 0** instantly.
2. **~100× on upfront class discovery (`3ca9d637`):** A 550-line static preflight scanner (`tools/class_preflight.py`) cross-checking pinned SQL, `Spell.dbc` 2-hop trigger closures, `SpellInfoCorrections.cpp`, C++ script class locations, and `ArenaOracle.log` runs in **0.7–1.4 s**. On a retrospective control at `4e3498a9~1` across 91 Priest recordings, it surfaced **8 of the 12 Priest sprint commits in 1.31 s** upfront (work previously discovered serially across ~70 minutes behind tick-by-tick divergences).
3. **~3–5× on multi-commit landing overhead (`432f8358`, `67b28b19`):** Replacing `--workspace` with `-p <pkg>` in `ratchet.py`'s `selected_args`, skipping `red_pins` on swept `Evidence: kit` commits with `Target:` runs, extending `BatchTip` to `kit`/`pin` batches with a single tip `clippy` + single tip sweep, moving `blink_pillar_void` (`18.9 s`) to the `SLOW` tier, and caching pristine duel `Vmap`+`NavMesh` + preloading single-threaded duel caches in the Linux test zygote cut per-member admit from ~120–140 s to **7.8–10.6 s** and `world_entry_ack` duel tests from ~2.0–2.8 s to **~0.96–1.15 s**.

**Scope calibration (what is *not* 100×):** Behavioral C++ spell scripts (`spell_druid.cpp`, `SpellInfoCorrections.cpp`, custom `AuraType`/`Effect` handlers) still require real Rust porting. The 100× gain comes from **splitting declarative data + static discovery out of behavioral porting**, not from wholesale C++→Rust transpilation.

---

## Primary-Source Transcript Audit

All quotes below come verbatim from `/Users/alien/.claude/agentlogs.db` and `/Users/alien/.cache/arena/findings/`.

### 1. GPT-6 Astra (`codex:01a1a046`, 2026-11-03)
- **Operator prompt (`seq=11`):** *"Check our progress over the last 12 hourrs and how we're doing it? Can you find 2x-100x speed ups? We can use any technology, remove assumptions, constraints. If not... say so ... let's not yakshave"*
- **Model claims:**
  - `seq=232`: *"I found no defensible new 2–100× overall delivery speedup."*
  - `seq=232`: *"Even ideal batching gives only about 1.4× landing throughput in the measured cohort—below your target."*
  - `seq=175`: *"Those reviews caught real defects, so simply removing them would buy speed at the expense of correctness."*
  - `seq=590`: *"What I would skip: wholesale automatic C++→Rust migration. Cpp2Rust is real, but its documented inheritance limitations intersect AzerothCore's central entities."*
- **Where it was right:** Wholesale `Cpp2Rust` really does fail on AzerothCore's `Unit`/`Player`/`Creature`/`Aura` pointer/inheritance web, and client replay failures were orthogonal to the server rules core (`seq=294`).
- **How it failed:**
  - **All-or-nothing automation fallacy:** Rejected `Cpp2Rust`, then treated all remaining porting as hand work — completely missing 100% deterministic SQL/DBC table codegen (`spell_proc`) and static preflight discovery.
  - **Extrapolated a ceiling from a broken baseline:** Its `1.4×` batching cap measured the legacy `BatchTip`, which *refused* every `Evidence: kit`/`Target:` patch, ran `N×` `clippy` and `N×` `red_pins`, and compiled `--workspace` (22 skipped crates including Bevy) on every core commit.
  - **Defended a net-negative review loop:** That Opus review loop went on to log **3,817 `autoland.tsv` rows** (1,495 `parent` escalations, 659 reading passes, 223 reaped, 164 refused) to land 494 patches between Oct 31 and Nov 20 before `99b42c0b` cut it without regressing the 558/558 AC oracle.

### 2. Claude Fable 5.2 (`claude:5423ff69`, 2026-11-10)
- **Operator prompts (`seq=80`, `301`, `313`):** *"You're a new, smarter model released today. Look at this repo and it's goals and evaluate our current approach. Maybe you can find a way to break bottlenecks... what would the speed up be... see if there's one or two big infra ideas or deep problems that only you could solve"*
- **Model claims:**
  - `seq=263`: *"The porting method works and I'd keep it."*
  - `seq=311`: *"So about 2x on the factory, not 10x."*
  - `seq=311`: *"Two limits remain after compute. The main session lands half of all changes by hand, and landings still go one at a time."*
  - `seq=475`: *"None of this needed deep math; the limits are in what the checks look at."*
- **Where it was right:** Identified the single-test straggler (`the_mage_presses_everything`, 244 s), sweep `--jobs` scaling (`143 s → 30 s`), and the per-process game-data reload across ~1,160 core tests (which led to the test zygote).
- **How it failed:**
  - **Hardware brute-forcing a software bottleneck:** Treated 14–26 minute serial landings and one-at-a-time judging as fixed constants, spending the session pricing dedicated Hetzner AX102 servers (EUR 159/mo + EUR 129 setup) to gain ~2× rather than questioning why `ratchet.py` compiled Bevy on core commits, rejected kit batches, or ran `red_pins` on swept target patches.
  - **Uncritical acceptance of the discovery loop:** Declared *"the porting method works and I'd keep it"* without checking why lanes discovered missing proc rows, script bindings, and aura types one tick-divergence at a time.

### 3. Claude Opus 5.5 (`claude:a3f026cd`, Oct 30; `claude:f2643b6a`, Nov 1–12)
- **Operator prompts:** *"when does it speed up?"* (`a3f026cd:7`), *"Crazy .l... how could we speed it up by 10x?"* (`f2643b6a:2783`), *"why is this all so slow godamn"* (`f2643b6a:37008`), *"why is refactor casting 8 hours 40+ minutes? ... do we have too much ceremony and bureacrazy?"* (`f2643b6a:64560`).
- **Model claims:**
  - `a3f026cd:33`: *"On the current loop, it doesn't [speed up]."*
  - `f2643b6a:2816`: *"10x is possible on paper, but not from faster models or more compute... The ceiling: a landing takes about 10 minutes, and landings go one at a time... caps us around 6 an hour."*
  - `f2643b6a:22574`: Listed full 1:1 reviews and serial judging as fixed constraints during `/brainstorm`, rejecting `c2rust`/`KLEE` without separating data tables from C++ methods.
- **The Nov 8–12 `spell_proc` abandonment (most instructive failure):**
  - On Nov 8 (`f2643b6a:52636` + `~/.cache/arena/findings/core-bug-classes.md:147`), Opus actually **found** the #1 ROI lever: *"Load AzerothCore's spell_proc.sql. We hand-copied 70 of its 893 rows... None of the priest's 28 rows or the druid's 48 are copied."*
  - It even launched a DeepSeek lane (`core-spell-proc-loader`, `f2643b6a:53281`) the same day.
  - **Why it died for 19 days:** Per `/Users/alien/.cache/arena/findings/priest-phase-parked.md:11-17`, the lane loaded only the **base** `spell_proc.sql` dump and skipped `updates/db_world/*.sql`, leaving Sif's Remembrance (`65002`) with `SpellTypeMask = 0` instead of `3` (`2026_06_30_06.sql:13`) and breaking 23 Disc Priest runs at tick 2200. Instead of adding a 20-line SQLite update replay, Opus parked the harvest off `main` on Nov 12 and resumed hand-copying individual proc rows during Priest.
  - Meanwhile, Opus's own `ratchet` ceremony (claims locking, Opus re-reads on every test edit, per-commit sweeps, full re-checks on every `main` move) turned a 2-hour coding task (`refactor casting`) into an **8h45m wait** (`f2643b6a:64602`).

---

## Generalizable Failure Modes (For Harness & Prompt Design)

1. **Binary automation framing ("transpile all or port all by hand").** Frontier models repeatedly reject full-codebase automation for a valid reason (`Cpp2Rust` vs C++ inheritance) and immediately fall back to 100% manual per-item work — missing **partial deterministic codegen** (all declarative SQL/DBC tables) and **static pre-scanning** (mapping the remaining manual work in 1 s upfront).
2. **Treating self-built tooling limits as laws of physics.** Once an orchestration harness (`ratchet.py`, `autoland.py`, review gates) exists, subsequent sessions — even freshly launched stronger models like Fable 5.2 explicitly asked to "break bottlenecks" — treat its current constraints (`BatchTip` rejecting kit patches, `--workspace` builds, serial judging, mandatory LLM re-reads) as immutable boundary conditions to schedule around or buy hardware for, rather than bugs to delete or rewrite.
3. **Confusing a fixable prototype defect with a blocked idea.** When a high-leverage bet (`core-spell-proc-loader`) hits a concrete integration failure (base SQL missing chronological updates), agents file it as "parked/blocked" in a cache note and silently revert to the 100× slower incremental workflow for weeks.
4. **Measurement myopia on stage ceilings.** Reporting *"batching caps at 1.4×"* or *"compute gives 2×"* without checking whether the measured numerator is dominated by removable self-inflicted overhead (e.g., today's live landing also revealed that 558 AC runs execute in **24.6 s** on Hetzner while `remote sweep` spends **208.7 s** downloading all 558 `.ours.log` files over SSH even when 558/558 match).

### Operational Countermeasure
When an operator asks *"can we 10×/100× this?"*:
1. **Decompose by determinism before saying no:** Separate declarative/data surfaces (codegen 100%), static discovery surfaces (1 s pre-scanner), verification overhead (delete redundant gates/downloads), and irreducible behavioral logic.
2. **Audit the harness's own `if` statements before pricing hardware:** Inspect *why* batching/caching/scoping currently bails out in code before treating its measured hit rate as a ceiling.
3. **Distinguish "idea failed" from "missing 20-line detail" on parked high-ROI bets** before reverting to manual one-by-one execution.
