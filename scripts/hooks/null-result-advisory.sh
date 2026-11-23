#!/usr/bin/env bash
# null-result-advisory.sh — Advisory hook for null result preservation.
# PostToolUse:Write|Edit hook. Warns when research files are written
# without corresponding open_questions tracking.
#
# Phase 2.1: advisory only (logs warnings, never blocks).
# Shadow mode: logs "would-have-blocked" events for 2 weeks before
# any promotion to blocking.
# Add --enforce flag support for future promotion.
#
# Wire in settings.json as:
# {"event": "PostToolUse", "matcher": {"tool_name": "Write|Edit"},
#  "hooks": [{"type": "command", "command": "bash scripts/hooks/null-result-advisory.sh"}]}

trap 'exit 0' ERR

INPUT=$(cat)

# Extract file path from tool input.
# jq (not python3) on this hot path: hook fires on EVERY Write/Edit globally,
# then almost always exits via the case filter below — avoid a per-Write/Edit
# interpreter spawn just to read one field. Fails open (empty) like the old code.
FILE_PATH=$(printf '%s' "$INPUT" | jq -r '.tool_input.file_path // ""' 2>/dev/null)

# Only check research files
case "$FILE_PATH" in
    */research/*|*/analysis/*|*/briefs/*) ;;
    *) exit 0 ;;
esac

# Only check markdown files
case "$FILE_PATH" in
    *.md) ;;
    *) exit 0 ;;
esac

# Check if the file contains a claims table (researcher output)
if ! grep -q '| Claim |' "$FILE_PATH" 2>/dev/null; then
    exit 0
fi

# Check if there's an open_questions file nearby
DIR=$(dirname "$FILE_PATH")
PROJECT_ROOT=$(echo "$FILE_PATH" | sed 's|/research/.*||;s|/analysis/.*||;s|/briefs/.*||')

HAS_OQ=false
for candidate in "$DIR/open_questions.md" "$PROJECT_ROOT/open_questions.md" "$PROJECT_ROOT/docs/open_questions.md"; do
    if [ -f "$candidate" ]; then
        HAS_OQ=true
        break
    fi
done

if [ "$HAS_OQ" = "false" ]; then
    MSG="Research file with claims table but no open_questions.md found. Null results and refutations are first-class knowledge. Consider: schemas/open_questions.md template for tracking question resolutions. Advisory only — not blocking. See Phase 2.1 in epistemic v2 plan."
    SAFE_MSG=$(printf '%s' "$MSG" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))' 2>/dev/null)
    [ -n "$SAFE_MSG" ] && echo "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": ${SAFE_MSG}}}"

    # Log to epistemic-metrics.jsonl for shadow mode tracking
    python3 -c "
import json
from datetime import datetime
from pathlib import Path

entry = {
    'ts': datetime.now().isoformat(),
    'metric': 'hook_event',
    'hook_name': 'null-result-advisory',
    'triggered': True,
    'bypassed': False,
    'would_block': True,
    'file_path': '$FILE_PATH',
}
metrics = Path.home() / '.claude' / 'epistemic-metrics.jsonl'
with open(metrics, 'a') as f:
    f.write(json.dumps(entry) + '\n')
" 2>/dev/null
fi

exit 0
