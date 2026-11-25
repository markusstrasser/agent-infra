# Stale-question drain — 2026-11-25

_One revalidation scout per stale item (backend: codex; `just questions-drain --dispatch`). Scouts recommend; disposition is orchestrator/operator work — see plan 17d2a35c-middle-manager-harvests._

## 2026-10-21 23:05 — umbrella audit passed; one older defect needs your call
- ref: `/Users/alien/Projects/genomics/HUMAN.md:436` · created 2026-10-21 (35d)
- scout: ok=True wall=171s tok(in/out/reason)=470951/1384/23

VERDICT: STILL-VALID
EVIDENCE: `genomics/config/gene_disease_relations.json:51908` and `:51943` retain both conditions named by COL4A4 562328. ClinGen’s Alport relation includes one copy, while G2P’s recessive Alport relation requires two.
`c8afff0da8` widens absorbed semidominant relations, but `scripts/gene_disease_relations.py:2518` skips broader curations. COL4A4’s join is `MONDO_CLINGEN_ANCESTOR`.
`scripts/variant_inheritance.py:838` removes the broader relation when both are named. The binder ignores its flagged one-copy interpretation at line 317 and can return `CARRIER` at line 474.
RECOMMENDED: keep — the original COL4A4 heterozygote can still receive a carrier claim despite the named semidominant condition.

## 2026-10-21 23:55 — joint FAF + BS1 (your item 7): two choices
- ref: `/Users/alien/Projects/genomics/HUMAN.md:448` · created 2026-10-21 (35d)
- scout: ok=True wall=124s tok(in/out/reason)=209412/735/0

VERDICT: SUPERSEDED  
EVIDENCE: `genomics/HUMAN.md:490` records the operator’s revised Q1 decision. `scripts/lr_combiner.py:3452` retains applied BS1 and records the ClinVar P/LP conflict.  
`47be8efb06` implemented joint-frequency panel thresholds and QC withholding. `config/ba1_exceptions.json:453` identifies the exact TTR p.Val142Ile exception.  
`542cb482ee` narrowed Q2’s fallback. `scripts/population_benign.py:1178` retains generic BA1 but withholds generic BS1 unless all supported gene–disease relations are dominant.  
RECOMMENDED: resolve-superseded — the shipped classifier implements the revised policies for both choices.

## 2026-10-22 01:28 — dbNSFP: send the ZIP link, not the tabix file (corrects my 00:14 ask)
- ref: `/Users/alien/Projects/genomics/HUMAN.md:508` · created 2026-10-22 (34d)
- scout: ok=True wall=113s tok(in/out/reason)=175289/532/0

VERDICT: SUPERSEDED  
EVIDENCE: Genomics commit `211804f1dc` deleted the dbNSFP downloader, Modal wrapper and dataset registration. The route that could repeatedly delete and re-download a tabix file is gone.  
`genomics/scripts/revel_contract.py:25-31` pins REVEL directly from its publisher by URL and SHA-256.  
`genomics/HUMAN.md:499-500` records the operator’s October 30 decision to skip registration, explicitly closes the 01:28 request and documents that BRCA1/2 missense PP3/BP4 stays withheld without BayesDel.  
RECOMMENDED: resolve-superseded — the retired downloader no longer needs a ZIP link.

## 🔴 2026-06-29 ~04:50 — DECISION NEEDED: personal data in dogfood memos (your reserved domain)
- ref: `/Users/alien/Projects/substrate/HUMAN.md:131` · created 2026-06-29 (149d)
- scout: ok=True wall=133s tok(in/out/reason)=180785/817/0

VERDICT: STILL-VALID  
EVIDENCE: Substrate commit `efa1508` records a redaction rewrite, but local tag `v0.1.0` still reaches both pre-scrub commits, `a5d800e` and `dc79a67`.  
At `a5d800e`, `docs/research/kg-verification/2026-06-29-verify-cyrius.md:87` explicitly pairs the operator’s name with a diplotype.  
The currently tracked `docs/research/kg-verification/2026-06-29-verify-bilirubin_interaction.md:38–42` still pairs the subject’s metabolizer status with a measured lab finding.  
RECOMMENDED: keep — both the tagged disclosure and the subject-specific results in the current memo still need a retention decision.

## Token cost
- scouts: 4 · out_tok: 3468 · reason_tok: 23 · wall_sum: 540s
