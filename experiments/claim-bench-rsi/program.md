# Claim-Bench RSI Program

Optimize only deterministic claim-verification support code.

Editable files:
- `../../claim_bench/src/claim_bench/scorer.py`
- `../../claim_bench/src/claim_bench/process_metrics.py`

Do not edit cases, tests, or this evaluator. The primary metric is the development
score from `uv run python3 eval.py`, which includes deterministic parser
contracts, DOI/source extraction probes, and the existing claim-bench gold-case
schema audit.

Kept patches must also pass the private holdout check. Prefer small changes
that improve robustness without widening parsers so far that malformed judge or
model output is treated as valid evidence.

The runner compares proposed keeps with the incumbent on freshly labelled
private cases at `holdout_path` before accepting them.
