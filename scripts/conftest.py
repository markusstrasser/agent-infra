"""Keep agent-infra hook tests off the live telemetry files.

Mirrors ~/Projects/skills/hooks/conftest.py: hooks executed by tests under
scripts/ (including agy_hook_shim end-to-end tests) call hook-trigger-log.sh,
which appends to ~/.claude/hook-triggers.jsonl unless HOOK_TRIGGER_LOG is set.
Without this, test fixtures like `git add -A` in /tmp polluted live hook-roi
counts (21/50 git-add-all-guard blocks in 7d, triggering false RETUNE alerts).
"""

from __future__ import annotations

import os
import tempfile

_dir = tempfile.mkdtemp(prefix="agent-infra-hook-tests-")
os.environ.setdefault("HOOK_TRIGGER_LOG", os.path.join(_dir, "hook-triggers.jsonl"))
os.environ.setdefault(
    "RESEARCH_SKILL_GATE_SHADOW_LOG",
    os.path.join(_dir, "research-skill-gate-shadow.jsonl"),
)
