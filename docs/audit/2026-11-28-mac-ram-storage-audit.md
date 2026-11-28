# Mac RAM & Storage Audit — 2026-11-28

Read-only snapshot taken 2026-11-28 ~22:02–22:10 (+08:00) on 18 GB Apple Silicon Mac (`hw.memsize = 19,327,352,832`, 494.4 GB internal APFS SSD, uptime 7d 19h). Nothing deleted during this audit.

---

## Part 1: RAM Audit

**Snapshot:** 18 GB unified memory | **8.08 / 9.22 GB swap used** | ~31–32 GB total physical footprint across ~652 processes.

### Distribution: head-heavy, no hidden third-party long-tail
- **Named apps + agents + OS UI:** **26.8 GB** (87% of total footprint)
- **Apple OS long-tail:** **4.02 GB** across 415 system daemons/XPCs (1.50 GB resident RSS; normal macOS baseline — `authd` 85M, `Siri AI` 79M, `locationd` 71M, `diskimagesiod` 64M, `MacInCallService` 58M, `loginwindow` 56M, `syspolicyd` 53M, `coreaudiod` 50M, `mds` 47M, `WallpaperAerialsExtension` 42M).
- **Third-party / user long-tail:** **160 MB** across 28 remaining processes (**22 MB resident RSS**; rest swapped out) — `clip` daemon 35M, `Cold Turkey Blocker` 27M, genomics `postgresql@16` (6 procs) ~45M, `Karabiner-Elements` 14.5M, misc SSH muxes / supervisors <5M each.

### 1. Immediate non-agent RAM waste (~3–3.5 GB reclaimable)

| Process / App | Physical RAM | Cause & Action |
|---|---:|---|
| `WiFiAgent.app` | **864 MB** | macOS memory leak over 7d 19h uptime (normal ~15–25 MB; only 4.5 MB resident RSS, rest compressed/swapped). `killall WiFiAgent` safely frees ~850 MB of swap/compressor pressure **without dropping Wi-Fi** (`airportd` owns the actual interface; `WiFiAgent` is only the Aqua menu-bar/notification agent and respawns via launchd). |
| `DaisyDisk.app` | **775 MB** | Left open 3+ hours holding scan map in RAM. Quit when done. |
| `Typora.app` (+ WebKit XPC) | **~530 MB** | 82 MB main + 448 MB hidden in `com.apple.WebKit.WebContent` (245M + 183M + 20M). Quit when not editing. |
| `Finder.app` | **396 MB** | 7d 19h uptime bloat. `killall Finder` drops to ~30–50 MB. |
| OpenCode daemons | **292 MB** | Orphaned (`ppid=1`) `opencode.exe serve --service` (244 MB, up 2d 4h) + `opencode-pty daemon` (48 MB, up 3d 8h). Kill if unused. |
| `Mullvad VPN.app` | **247 MB** | Electron GUI idling 4.5 days while **Disconnected** (220 MB GUI/GPU/renderer + 27 MB `mullvad-daemon`). Quit GUI (`Cmd+Q`); 27 MB daemon stays ready. |
| `Preview.app` (+ open/save XPC) | **~80 MB** | Idle ~10 hours. |
| `Activity Monitor.app` | **82 MB** | Open ~3 hours. |

*(Uptime OS bloat: `WindowServer` 1.02 GB, `NotificationCenter` 187 MB — cleared on reboot.)*

### 2. Heavy daily apps
- **`Google Chrome.app` — 5.48 GB** (47 processes for 16 tabs: 25 renderers, 9 extension processes; top two renderers 711 MB + 588 MB). Enable Memory Saver / trim heavy tabs.
- **`Raycast` — ~574 MB** (72 MB main + 286 MB `Raycast Backend` + 216 MB WebKit). Login item; restart occasionally.
- **`ChatGPT.app` — ~2.90 GB** Electron/Codex UI renderers + **2.19 GB** children (notably **2×** `personal-knowledge-mcp` at 406M + 395M = ~800 MB). Quit desktop UI when working in terminal/`agy`.
- **`CleanShot X.app` — 97 MB** (login item, normal).

### 3. Structural agent-stack RAM multiplier (~5.5 GB in duplicate stdio MCP servers)
Across 11 `agy` sessions (4.5 GB main + ~2.8 GB active `rustc`/tests), every session spawns its own private copy of all 5 stdio MCP servers (**4.1 GB under `agy` alone**; ~5.5+ GB counting Codex/Claude):
- `research-mcp` ×11 = **1,269 MB** (~115 MB each)
- `biomedical-mcp` ×11 = **982 MB** (~89 MB each)
- `parallel-mcp` ×11 = **751 MB** (~68 MB each)
- `context7-mcp` ×11 = **597 MB** (~54 MB each)
- `mcp-remote` ×11 = **505 MB** (~46 MB each)

**Next-time architectural lever:** Run heavy Python MCP servers (`research-mcp`, `biomedical-mcp`, `personal-knowledge-mcp`) as shared local HTTP/SSE daemons (or project-scope them instead of global auto-spawn) to permanently save ~4–5 GB on an 18 GB machine.

---

## Part 2: Storage Audit

**Disk state:** `disk3` APFS **494.4 GB** (`460 GiB`) total | **465.6 GB used (94.2%)** | **28.7 GB free** (~2 GB macOS purgeable).
- APFS local snapshots (`tmutil listlocalsnapshots /`): **0 B**.
- Trash (`~/.Trash`): **0 B**.
- External SSD (`/Volumes/2TBPNY`): **128.2 GB free** (1.87 / 2.0 TB used).

### Active reclaim-automation bottlenecks to fix
1. **`uv cache prune` failing nightly** (`~/.cache/reclaim/uv_cache_prune.receipt.json`: `success: false`, last succeeded 2026-11-25): long-running `uv run` jobs hold `~/.cache/uv/.lock` past the 900s timeout → `~/.cache/uv` grew to **16.6 GB**.
2. **Unattributed git stash in `~/Projects/arena`** (`stash@{0}: WIP on (no branch): da8346d9 [ratchet] Index free functions defined in namespace blocks`) puts **104 `arena` worktrees on `HOLD`** in `worktree_gc`, blocking **10.3+ GB** of unique worktree space from auto-reaping.

### APFS clone accounting traps (do not misread `du` / DaisyDisk)
1. `/private/var/folders/td/k9yd1c8n5478my_42k9tb89h0000gn/X/com.google.Chrome.code_sign_clone`: reports **179.4 GB** in `du`, actually 114 CoW clones of Chrome 158.0.8127.89 (1.57 GB) → deleting frees **~0 GB**.
2. `~/Projects/arena/.claude/worktrees`: reports **213.0 GB** in `du` across 135 worktrees, actually **~18.5+ GB unique** (Cargo `target/` dirs are APFS-cloned).

### Tier 1: Quick / zero-risk wins (~42–52 GB)

| Path | Size | Notes |
|---|---:|---|
| `~/.cache/uv` | **16.6 GB** | `archive-v0` 14.9G, `builds-v0` 1.15G. Run `uv cache prune` when `uv run` lock clears. |
| `/private/tmp` | **15.8 GB** | 30+ stale worktree/lockstep/review dirs (`w11revert` 1.14G, `wt-neon-n3` 1.09G, `claude-501` 730M, `wt-neon-n4` 634M, `w9b-claim-control.*` 632M, `w10f-qc` 620M, `w10e-base.*` 548M, `visual-taste.*` 481M, `immig-review-20261127-age` 465M). **~10–13 GB** safe immediately (keep active `HELD` `wt-w11-*`); reboot clears all. |
| `~/Library/Caches` | **~5.9 GB** | `Google/Chrome` 1.75G, `ms-playwright` 1.24G, `Codex` 1.16G, `com.kagi.kagimacOS` 429M, `Homebrew` 425M, `colima` 332M, `pip` 208M, `bun` 200M, `claude-cli-nodejs` 146M, `node-gyp` 135M. |
| `~/Projects/publishing` build caches | **4.0 GB** | `node_modules/.cache` 1.71G, `.svelte-kit/output` 1.54G, `build/` 788M. |
| `~/Projects/genomics/.uv-cache` | **3.14 GB** | Project-local duplicate uv cache. |
| `/private/var/folders/td/.../{C,T}` | **~3.5–4.6 GB** | `C/`: Blender 987M, `clang` 802M, `com.apple.metal` 191M; `T/`: `genomics-remote-suite-*` 355M + stray temp dirs (excl. Chrome CoW clones). |
| Old CLI versions & updater/backup caches | **~3.9 GB** | `~/.local/share/cursor-agent/versions` (keep 1 → 1.24G), `~/.local/share/claude/versions` (keep latest → 745M), `GoogleUpdater/crx_cache` 817M, Chrome `component_crx_cache` 173M, `.com.raycast.macos.backups` 632M, `Google/DriveFS/Logs` 199M, `~/.bun/install/cache` 207M. |
| `~/.cargo/registry/{src,cache}` | **1.45 GB** | Re-downloadable crates (`src` 1.26G, `cache` 195M). |
| Mangled `genomics` `.venv` dir | **760 MB** | `~/Projects/genomics/.venv UV_NO_SYNC=1 GENOMICS_CPU_SLOT_CLASS=lane PYTHONDONTWRITEBYTECODE=1` (shell quoting bug). |
| `~/Projects/arena/.git/lost-found` | **523 MB** | Dangling `git fsck` dump (verify unneeded first). |

### Tier 2: Dev / ML / agent / project bloat (~120–170 GB — review before pruning)

| Path / Bucket | Size | Details |
|---|---:|---|
| `~/Projects/arena/target` | **42.7 GB** | `target/debug` **33.5 GB**, `target/bots` 5.09 GB, `target/release` 4.07 GB. |
| Worktrees (unique bytes) | **~30–40 GB** | `arena/.claude/worktrees` (135 trees, **18.5+ GB unique**, 104 blocked by `stash@{0}`), `genomics/.claude/worktrees` (**5.77 GB**), `~/.local/share/opencode/worktree/d5cfc5/visual-polish` (**2.35 GB unique**, idle 75h). |
| `~/.cache/arena` | **21.5 GB** | `findings/` 5.39G, `ratchet/` 5.12G, `cloud/` 805M, `build/rollout-actor` 489M, dozens of 100–400 MB playtest/lane dirs. |
| `~/Projects/genomics/.claude/cache` | **18.5 GB** | `handoff-1015` 5.78G, `eval-1110` 2.89G, `source-epochs` 2.84G, `test-remote` 2.73G, `p6-syn3` 1.33G, `test-full-suite` 924M, `gates` 449M, `astra-reviews` 401M. |
| Agent logs, DBs & lane caches | **~35.6 GB** | `~/.claude` 14.3G (`agentlogs.db` **10.5G**, `projects/` 3.33G), `~/.codex` 8.87G (`sessions/2026` 2.48G, `thread_history_1.sqlite` 2.25G, `state_5.sqlite` 1.29G, `visualizations` 800M, `packages` 781M), `~/.gemini/antigravity-cli` 5.01G (`conversations` 2.98G, `brain` 1.93G), `~/.cache/lanes` 3.05G, `codex-runtimes` 1.36G, `agent-infra/prior-context` 1.04G, `oc-lanes` 1.03G. |
| `~/Projects/wow-335a` + `azerothcore` | **28.1 GB** | `wow-335a` 19.9G (`client/Data` 17.3G, `recordings/` 2.34G) + `azerothcore` 8.15G (`env/` 6.76G). Offload candidate to `/Volumes/2TBPNY` if not played daily. |
| `~/Projects/immigration-research` | **19.0 GB** | `infra/immigration-fiscal` 10.3G (~2.8G dated `_cache/` dirs), `sources/gated-local-copy` 3.50G, `sources/immigration-fiscal` 3.17G, `.scratch/` 592M. |
| Toolchains, ML models, VMs & Brew | **~25–30 GB** | `/opt/homebrew` 11.4G (`ghidra` 813M, `container` 569M, `gcc` 504M, duplicate `openjdk` + `openjdk@25` 781M), `~/.cache/frontier` 5.36G, `~/.local/share/uv/tools` 5.10G (`mineru` 1.23G, `marker-pdf` 1.10G, `emb` 919M, `parakeet-mlx` 585M), `~/.rustup/toolchains` 3.55G (2 toolchains), `~/.cache/huggingface/hub` 3.18G, `lean4-toolchains/v4.24.0` 2.26G, `~/.colima` 2.01G, `~/.bun/install/global` 1.73G, `spaced/srs-benchmark` 1.19G. |
| Old archives & project `.venv`s | **~16 GB** | `~/.local/share/genomics/takeover-archives` 2.36G (Sep 2026); `personal/_system/runtime` 5.88G (3 `.venv`s + knowledge MCP); 12 other project `.venv`s ~6.7G; `heli/bath/renders` 1.07G. |

### Tier 3: Big apps & user media (~15–30 GB selective)

- **Media & app data:** `~/Pictures` **11.8 GB** (`Photos Library` 7.61G; `Photo Booth Library` **4.20 GB**), `~/Music/Logic Projects` **8.87 GB**, `VoiceMemos` **6.11 GB**, Chrome `Profile 12` **3.85 GB**, `Messages` **2.97 GB**, `com.apple.geod` (Maps cache) **1.83 GB**, `Signal` **1.79 GB**, `Podcasts` **1.61 GB**, `Wispr Flow` data **1.39 GB**, `~/Downloads` 902 MB (duplicate PDFs/zips).
- **Large apps to review (with Spotlight `kMDItemLastUsedDate`):**
  - `Endel.app` **1.77 GB** (last used 2026-10-30)
  - `Blender.app` **1.00 GB** + ~1.2 GB cache/support (last used 2026-11-11)
  - `Anki.app` **683 MB** + 319 MB App Support (`null`; `~/Projects/anki` already offloaded, `spaced` exists)
  - `Wispr Flow.app` **641 MB** + 1.39 GB App Support (`null`, background item)
  - `Pages.app` (483M), `zoom.us.app` (466M), `Numbers.app` (442M), `Google Drive.app` (361M) — all `null` last-used.

---

### Next-Time Action Checklist (~85–95 GB fastest path)
1. **RAM quick reset:** `killall WiFiAgent && killall Finder`; quit DaisyDisk / Typora / Mullvad GUI / ChatGPT desktop if unused; kill orphaned `opencode.exe` & `opencode-pty`.
2. **Storage #1 (~33–42 GB):** Clean `~/Projects/arena/target/debug` (after active `rustc` builds finish).
3. **Storage #2 (~20 GB):** Unblock & run `uv cache prune` (16.6 GB) + delete `~/Projects/genomics/.uv-cache` (3.14 GB) + delete mangled `genomics/.venv UV_NO_SYNC=1 ...` dir (760 MB).
4. **Storage #3 (~16–20 GB):** Clear stale `/private/tmp` dirs (or reboot) + `~/Library/Caches` + old `cursor-agent`/`claude` versions + `publishing` build caches.
5. **Storage #4 (~25–40 GB):** Inspect/drop `arena` `stash@{0}` so `worktree_gc` reaps the 104 held worktrees (10.3+ GB unique) + prune dated `~/.cache/arena` & `~/Projects/genomics/.claude/cache`.
6. **Structural fix (RAM):** Move `research-mcp`, `biomedical-mcp`, and `personal-knowledge-mcp` off per-session stdio onto shared local HTTP/SSE daemons (saves ~4–5 GB across concurrent agents).
