# Checkable claims carry their probe: evidence

Rule: `.claude/rules/checkable-claims-carry-probes.md` (deleted 2026-12-09; generic verification the model already does).

**Evidence (2026-06-08):** a dep-audit row said google-genai 2.x "breaks in the
Interactions API". A dep-bump agent read that, found `interactions` usage, and
**skipped** the upgrade as blocked. Direct probing of the installed 2.8 SDK showed the
break was narrow (response shape `outputs`→`steps`; call signatures compatible) — a
contained ~20-line fix, not a block. The unverified "breaks" verdict cost a real
capability upgrade until re-probed. Same session: a cross-model review's
cache-thread-safety flag was dismissed on an offline-tests-green basis; live execution
later confirmed it real. Cheap probe first; see [[live-execution-is-the-integration-verifier]].
