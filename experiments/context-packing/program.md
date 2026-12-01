# Context Packing RSI Program

Optimize `packer.py`, a small policy that selects context IDs for a prompt
under a budget. The current cases are a seed mix:

- gold-ish failure contexts where missing a surface would be bad
- silver replay-style contexts derived from common project work shapes

Do not edit `cases.json` or `eval.py`. Kept patches must pass the private holdout check and should improve recall without adding broad, noisy context.

The runner compares proposed keeps with the incumbent on freshly labelled
private cases at `holdout_path` before accepting them.
