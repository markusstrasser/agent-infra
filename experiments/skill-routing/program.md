# Autoresearch: Skill Routing

You are optimizing the deterministic skill-routing scorer in
`../../scripts/skill-routing.py`.

## Goal

Maximize top-ranked routing accuracy on the canonical and stress cases.
Run `python3 eval.py` for the development score. The published cases in
`regression_cases.json` are available through `python3 eval.py --regression`.

The runner checks each proposed keep against the incumbent using the private
JSON case array at `holdout_path`. Claims about future requests require freshly
labelled private cases. Previously published labels are development evidence.

## Editable Surface

- `../../scripts/skill-routing.py`

Do not modify case files, manifest generation, or skill docs. The point is to
improve the routing scorer, not the labels.

## Useful Direction

The current scorer does well on common workflow names but can miss reference
skills whose names appear as exact technical terms, such as `llmx-guide`.
Good changes usually improve exact name matching, hyphenated-token matching,
and reference-skill handling without breaking workflow routing.

## Rules

- Make one focused scorer change per experiment.
- Prefer small scoring improvements over new architecture.
- Keep deterministic behavior.
- Do not install packages.
- Do not special-case only one fixture id; use prompt/object metadata signals
  that generalize.
