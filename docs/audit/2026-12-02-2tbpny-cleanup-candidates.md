# 2TBPNY cleanup candidates — status 2026-12-02

Read-only check. Nothing was deleted. Sizes are `du -sk` allocated sizes measured 2026-12-02 ~23:10–23:32 PST, top-level directories and each named sub-path, except the corpus >2 GB twins figure, which is carried over from 2026-11-27; free space at that time was **36 GiB** (1.8 TiB volume, 99% full).

## Where the earlier reports live

Neither earlier report was written to a file; both exist only as chat transcripts.

- **2026-11-26, Codex, `~/Projects/personal`** (`agentlogs show codex:01a218e0-fd80-78d2-a92c-244dbe6de163`). Candidates: Monero blockchain (62.8 GiB), extracted Census CSVs (5.4 GiB, **deleted** on request), genomics `.moved-src-*` copies (1.3 GiB), Twitter/course byte duplicates (~1 GiB).
- **2026-11-27, Antigravity/Gemini Neon, `~/Projects/agent-infra`** (`agentlogs show agy:e52d2031-06c2-45cd-bdc5-f95884b95946`; the agentlogs copy truncates the middle, the full text is in `~/.gemini/antigravity-cli/conversations/e52d2031-06c2-45cd-bdc5-f95884b95946.db`). Tier 1 "clear cruft" (~50 GiB: arena build caches, B2-verified staging dirs, `markus-genome/quarantine`, stragglers) and 12 redundant agentlogs snapshots were **deleted** on request. Tier 2 "judgment calls" was left untouched and is below.

## Still open (none acted on)

| Candidate | Size now | Notes |
|---|---:|---|
| Genomics archives: `genomics-cache-archive` (109.4), `genomics-relocated` (37.4), `backups/genomics-cache-20261102` (12.9), `scratch-archive/genomics-e5c8db34-20261103` (7.0), `archive/genomics-cache-2026-10-22` (3.3) | ~170 GiB | Oct 15–20 intake/suite dumps (`handoff-1015` 45.8 GiB, `test-full-suite` 36.4 GiB); 0% APFS-compressed JSON/XML/logs. Delete, or APFS-compress for 5–8×. `genomics-relocated/test-full-suite/.moved-src-*` (14 dirs, 1.3 GiB) were verified duplicates on 11-26. Note `genomics/.claude/worktrees/intake-suite-src` is locked as the handoff-1015 source tree. |
| `Monero/blockchain/lmdb/data.mdb` | 62.9 GiB | Idle since 2026-07-03; no `monerod` running. Re-syncable. Wallets are separate in `backups/monero/wallets`. |
| `arena-data` obsolete subdirs (`learner-checkpoints` 31, `bot-learner-active-1124` 6.8, `ratchet-old-sweeps` 4.3, `backups/ratchet-lockstep-2026-11-15` 2.0) + unlinked `arena-cache-archive` cold dirs (16.7) | 44.2 + 16.7 = 60.9 GiB | Checkpoints use observation versions main no longer loads (per arena memory note `arena-data-backup-2tbpny.md`). |
| `corpus/` uncompressed >2 GB files | 43 GiB (drop twins, 11-27 figure) / 100+ GiB (zstd the rest) | **Update 2026-12-03:** the 21 files between 2.1 and 4.29 GB were APFS-compressed with `applesauce`, saving 48.5 GiB with sha256 unchanged (`corpus/STORAGE.md`). The 16 files over 4.29 GB, CFPB included, cannot be compressed in place. CFPB complaints stored 5× (`corpus/cfpb` 17.3 + `corpus/cfpb_complaints` 9.3 GiB now); `fec/itcont.txt`, `cdc_natality`, `gleif_lei`, `fec_bulk`, `courtlistener` sit beside compressed archives. |
| `wow-335a/ChromieCraft_3.3.5a.zip` | 16.5 GiB | Unpacked copy at `~/Projects/wow-335a/client`, but arena notes call the zip the clean source for regenerating maps/vmaps/DBCs. |
| `sbayesrc_gap_compute/{raw,cojo}` | 10.0 of 14.1 GiB (5.6 + 4.4) | `genomics/docs/ops/2026-08-31-storage-reclaim-plan.md` says upload `raw` to B2 first. |
| `projects-offload/*/.venv` | 4.0 GiB | Rebuildable. **Keep `projects-offload/pitchtest` itself**: `~/Projects/pitchtest` is a symlink to it, it holds the shared `.git`, and its 7 worktrees sit inside it. |
| `tmp/w11-s1-profiler.I6rsEvdm` (9.3) + `tmp/w11-s1-source-probe` (1.7) | 11 GiB | New 2026-11-28 scratch; owner not identified. |

**Do not delete** `medical-ontology/umls/downloads/umls-2025AB-full.zip`. The 11-27 report found no code references, but `personal/docs/operations/todos.md:1501` names it as the input for the UMLS reference database that hasn't been built yet.

The keep list from 11-27 stands: `Media/temp_mov.zip` (unique personal videos), `Documents`/`Desktop` (offline iCloud backups), `arena-colima-disk` (live), `backups/larry-david-acl`, single-copy personal data (`self-exports`, `ext-media`, genomes, `Media`, `iphone-backups`, raw agentlogs).

## Why free space fell from ~120 GiB to 36 GiB

Free space was 116–124 GiB after the 11-27 cleanup and 128 GB (~119 GiB) in `docs/audit/2026-11-28-mac-ram-storage-audit.md`. The main arrivals since then:

- `agentlogs-archive/history.db`: 16 GiB, written 2026-12-02 by the agentlogs history-store work (commits 720125b5, 83e5903c). Two 2026-12-01 snapshots add 5 GiB (`-am-preslim` 3.6, `12-01` 1.4). The archive is now 64.7 GiB.
- `immigration-research-cache`: about +12 GiB (now 110.8).
- `tmp/w11-s1-*`: 11 GiB (2026-11-28).
- `genomics-offload`: 9.7 GiB (2026-12-01).
- `scratch-archive/laptop-2026-12-01`: 8.4 GiB.
- `syn3-review`: 6.7 GiB (2026-12-02).
- `arena-worktree-backups/2026-11-30`: 4.8 GiB.
- `lane-tmp` (+2.7) and `lane-archive` (2.7).

The per-directory baselines are approximate. Only the Tier 1 entries of the 11-27 report recorded exact before-sizes.
