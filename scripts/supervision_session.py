#!/usr/bin/env python3
# Gov-ID: lib:supervision-session
# goal: single JSONL pass → typed supervision events + direction vector per session.
#       Shared by supervision-kpi (pulse), observe/supervision mode, and tests.
# verifier: scripts/tests/test_supervision_session.py
# blast_radius: local
"""Session-level supervision analysis — one parser, one taxonomy, inspectable events.

Consumers:
  • supervision-kpi.py  — CLI + pulse sensor
  • observe supervision mode — `--report` artifact for /observe
  • blindspot_miner.py  — emb tier only; regex tier lives here

Every text correction is a `SupervisionEvent` carrying the taxonomy `Match` (method, score,
evidence). Structural types (denial, repeated_instruction) are counted by the parser, not
re-classified elsewhere.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import supervision_taxonomy as tax
from common.paths import PROJECTS_DIR

from config import extract_project_name

AGENTLOGS_DB = Path.home() / ".claude" / "agentlogs.db"

SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>", re.IGNORECASE)
SYSTEM_INJECTED_RE = re.compile(
    r"^(?:<task-notification>|<command-message>|<command-name>"
    r"|Base directory for this skill:"
    r"|Stop hook feedback:"
    r"|Uncommitted changes:"
    r"|You MUST call)",
)
_AGY_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_AGY_META_TAG_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.DOTALL,
)
_AGENTLOGS_SKIP_RE = re.compile(
    r"^(?:<(?:CONTEXT_SUMMARY|SYSTEM_MESSAGE|environment_context|INSTRUCTIONS|permissions instructions"
    r"|collaboration_mode|skills_instructions|apps_instructions|plugins_instructions|app-context"
    r"|codex_delegation|codex_internal_context|subagent_notification|heartbeat|turn_aborted"
    r"|teammate-message|cross-session-message|agent-message|local-command-|task-notification"
    r"|system-reminder|skill|hook_prompt)\b"
    r"|The following is a <(?:SYSTEM_MESSAGE|CONTEXT_SUMMARY)>"
    r"|# AGENTS\.md instructions for "
    r"|Another Claude session sent a message"
    r"|\[Request interrupted by user"
    r"|\[SYSTEM NOTIFICATION)",
    re.IGNORECASE,
)


@dataclass
class SupervisionEvent:
    turn: int
    type_id: str
    direction: str
    method: str
    score: float
    evidence: str
    text_preview: str


@dataclass
class SessionRecord:
    session_id: str
    project: str
    date: str | None
    user_turns: int
    by_type: dict[str, int]
    vector: dict[str, int]
    load: int
    hooks_shown: int
    corrections_after_hooks: int
    air: float | None
    events: list[SupervisionEvent] = field(default_factory=list)
    vendor: str = "claude"

    def to_kpi_dict(self) -> dict[str, Any]:
        """JSON-serializable session row (no per-event detail — KPI JSONL)."""
        return {
            "session_id": self.session_id,
            "project": self.project,
            "vendor": self.vendor,
            "date": self.date,
            "user_turns": self.user_turns,
            "by_type": self.by_type,
            "vector": self.vector,
            "load": self.load,
            "hooks_shown": self.hooks_shown,
            "corrections_after_hooks": self.corrections_after_hooks,
            "air": self.air,
        }


def find_sessions_by_date(since: datetime, until: datetime | None = None) -> list[Path]:
    since_ts = since.timestamp()
    until_ts = until.timestamp() if until else datetime.now().timestamp() + 86400
    out: list[Path] = []
    for proj_dir in sorted(PROJECTS_DIR.iterdir()):
        if not proj_dir.is_dir():
            continue
        for jsonl in proj_dir.glob("*.jsonl"):
            if "agent-" in jsonl.name or "compact" in jsonl.name:
                continue
            if since_ts <= jsonl.stat().st_mtime <= until_ts:
                out.append(jsonl)
    return sorted(out, key=lambda p: p.stat().st_mtime)


def analyze_session(path: Path) -> SessionRecord:
    """Single-pass JSONL analysis. One primary taxonomy type per user turn."""
    session_id: str | None = None
    project = extract_project_name(path.parent.name)
    by_type: dict[str, int] = {t.id: 0 for t in tax.TAXONOMY}
    events: list[SupervisionEvent] = []
    user_messages: list[str] = []

    turn_index = 0
    hook_turn_indices: list[int] = []
    correction_turn_indices: list[int] = []
    first_timestamp: str | None = None

    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            if not session_id:
                session_id = obj.get("sessionId")
            ts = obj.get("timestamp")
            if ts and first_timestamp is None:
                first_timestamp = ts

            msg_type = obj.get("type")

            if msg_type == "user" and not obj.get("toolUseResult"):
                text = _extract_user_text(obj)
                if not text:
                    continue
                turn_index += 1
                user_messages.append(text)
                m = tax.classify_regex(text)
                if m is not None:
                    by_type[m.type_id] += 1
                    correction_turn_indices.append(turn_index)
                    events.append(SupervisionEvent(
                            turn=turn_index,
                            type_id=m.type_id,
                            direction=m.direction.value,
                            method=m.method,
                            score=m.score,
                            evidence=m.evidence,
                            text_preview=text[:240],
                        ))

            elif msg_type == "user" and obj.get("toolUseResult"):
                if _is_denial(obj["toolUseResult"]):
                    # expected_governance — structural permission denial; cost signal only
                    # (not reduce_error, not AIR "correction after hook")
                    by_type["denial"] += 1
                    events.append(SupervisionEvent(
                            turn=turn_index,
                            type_id="denial",
                            direction="expected_governance",
                            method="structural",
                            score=1.0,
                            evidence="toolUseResult:denied",
                            text_preview=_extract_user_text(obj) or "",
                        ))

            elif msg_type == "progress":
                data = obj.get("data", {})
                if data.get("type") == "hook_progress" and data.get("hookEvent") == "Stop":
                    hook_turn_indices.append(turn_index)

            elif msg_type == "attachment":
                att = obj.get("attachment") or {}
                if att.get("type") == "hook_success" and (
                    att.get("stdout") or att.get("stderr")
                    or att.get("hookAdditionalContext") or att.get("hook_additional_context")
                ):
                    hook_turn_indices.append(turn_index)

    by_type["repeated_instruction"] = _count_repeated_instructions(user_messages)

    hook_turn_indices = sorted(set(hook_turn_indices))
    vector = tax.empty_vector()
    for type_id, n in by_type.items():
        tax.add_to_vector(vector, type_id, n)

    corrections_after_hooks = _count_corrections_after_hooks(
        hook_turn_indices, correction_turn_indices, window=3,
    )
    air = (
        round(corrections_after_hooks / len(hook_turn_indices), 3)
        if hook_turn_indices else None
    )

    return SessionRecord(
        session_id=(session_id or path.stem),
        project=project,
        date=first_timestamp[:10] if first_timestamp else None,
        user_turns=len(user_messages),
        by_type=by_type,
        vector=vector,
        load=tax.gross_load(by_type, by_type=True),
        hooks_shown=len(hook_turn_indices),
        corrections_after_hooks=corrections_after_hooks,
        air=air,
        events=events,
    )


def filter_by_start_date(records: list[SessionRecord], since: datetime) -> list[SessionRecord]:
    since_str = since.strftime("%Y-%m-%d")
    today_str = datetime.now().strftime("%Y-%m-%d")
    return [r for r in records if r.date and since_str <= r.date <= today_str]


def clean_agentlogs_user_text(text: str | None) -> str | None:
    """Extract operator-authored text from an agentlogs.db user event.

    Strips Antigravity <USER_REQUEST>/<ADDITIONAL_METADATA> envelopes and drops
    <CONTEXT_SUMMARY>/<SYSTEM_MESSAGE>/harness-injected frames.
    """
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    if _AGENTLOGS_SKIP_RE.match(raw):
        return None
    cleaned = _AGY_META_TAG_RE.sub("", raw).strip()
    matches = [m.group(1).strip() for m in _AGY_USER_REQUEST_RE.finditer(cleaned) if m.group(1).strip()]
    if matches:
        cleaned = "\n".join(matches)
    cleaned = cleaned.strip()
    if not cleaned:
        return None
    if _AGENTLOGS_SKIP_RE.match(cleaned):
        return None
    if SYSTEM_REMINDER_RE.search(cleaned[:100]) or SYSTEM_INJECTED_RE.match(cleaned):
        return None
    return cleaned


def _normalize_agentlogs_project(project_slug: str | None, project_root: str | None) -> str:
    """Resolve worktree-scoped project roots back to their parent repo name."""
    if project_root:
        m = re.search(r"/Projects/([^/]+)/\.claude/worktrees/", project_root)
        if m:
            return m.group(1)
    if project_slug:
        return project_slug
    if project_root:
        m = re.search(r"/Projects/([^/]+)", project_root)
        if m:
            return m.group(1)
        return Path(project_root).name or "unknown"
    return "unknown"


def _to_utc_iso(dt: datetime) -> str:
    dt = dt.astimezone(UTC)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def analyze_agentlogs_sessions(
    since: datetime,
    until: datetime | None = None,
    *,
    vendors: tuple[str, ...] = ("agy",),
    project: str | None = None,
    db_path: Path | None = None,
) -> list[SessionRecord]:
    """Read-only supervision analysis over operator sessions in ~/.claude/agentlogs.db.

    Covers vendors such as `agy` and `codex` (which do not live under ~/.claude/projects).
    Fails open returning [] if the database is absent or unreadable.
    """
    if not vendors:
        return []
    path = db_path if db_path is not None else AGENTLOGS_DB
    if not path.is_file():
        return []

    since_iso = _to_utc_iso(since)
    until_iso = (
        _to_utc_iso(until)
        if until is not None
        else _to_utc_iso(datetime.now(UTC) + timedelta(seconds=2))
    )
    placeholders = ",".join("?" for _ in vendors)

    query = f"""
        SELECT
            s.session_pk,
            COALESCE(
                s.session_uuid,
                s.vendor || ':' || COALESCE(s.vendor_session_id, CAST(s.session_pk AS TEXT))
            ) AS session_id,
            s.vendor,
            s.project_slug,
            s.project_root,
            s.start_ts,
            e.ts,
            e.text
        FROM sessions s
        JOIN runs r ON r.session_pk = s.session_pk
        JOIN events e ON e.run_id = r.run_id
        WHERE s.vendor IN ({placeholders})
          AND s.session_role = 'operator'
          AND COALESCE(s.end_ts, s.start_ts) >= ?
          AND (s.start_ts IS NULL OR s.start_ts <= ?)
          AND e.role = 'user'
          AND e.kind IN ('user_message', 'message')
          AND COALESCE(e.vendor_kind, '') NOT IN ('meta_injected', 'compact_summary')
        ORDER BY s.session_pk, COALESCE(e.ts, ''), e.seq
    """

    grouped: dict[int, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            rows = conn.execute(query, (*vendors, since_iso, until_iso)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    proj_filter_low = project.lower() if project else None
    for session_pk, session_id, vendor, project_slug, project_root, start_ts, ev_ts, raw_text in rows:
        # Filter individual events to the active window so long-lived sessions
        # don't recount turns from prior weeks.
        eff_ts = ev_ts or start_ts
        if eff_ts and (eff_ts < since_iso or eff_ts > until_iso):
            continue
        norm_proj = _normalize_agentlogs_project(project_slug, project_root)
        if proj_filter_low and norm_proj.lower() != proj_filter_low:
            continue
        cleaned = clean_agentlogs_user_text(raw_text)
        if not cleaned:
            continue
        bucket = grouped.setdefault(
            int(session_pk),
            {
                "session_id": str(session_id),
                "vendor": str(vendor),
                "project": norm_proj,
                "first_ts": eff_ts or start_ts,
                "messages": [],
            },
        )
        if eff_ts and (bucket["first_ts"] is None or eff_ts < bucket["first_ts"]):
            bucket["first_ts"] = eff_ts
        bucket["messages"].append(cleaned)

    records: list[SessionRecord] = []
    for data in grouped.values():
        messages: list[str] = data["messages"]
        if not messages:
            continue
        by_type: dict[str, int] = {t.id: 0 for t in tax.TAXONOMY}
        events: list[SupervisionEvent] = []
        for turn_idx, text in enumerate(messages, 1):
            m = tax.classify_regex(text)
            if m is not None:
                by_type[m.type_id] += 1
                events.append(SupervisionEvent(
                    turn=turn_idx,
                    type_id=m.type_id,
                    direction=m.direction.value,
                    method=m.method,
                    score=m.score,
                    evidence=m.evidence,
                    text_preview=text[:240],
                ))

        by_type["repeated_instruction"] = _count_repeated_instructions(messages)
        vector = tax.empty_vector()
        for type_id, n in by_type.items():
            tax.add_to_vector(vector, type_id, n)

        first_ts = data["first_ts"]
        records.append(SessionRecord(
            session_id=data["session_id"],
            project=data["project"],
            date=str(first_ts)[:10] if first_ts else None,
            user_turns=len(messages),
            by_type=by_type,
            vector=vector,
            load=tax.gross_load(by_type, by_type=True),
            hooks_shown=0,
            corrections_after_hooks=0,
            air=None,
            events=events,
            vendor=data["vendor"],
        ))

    records.sort(key=lambda r: (r.date or "", r.session_id))
    return records


def load_unified_sessions(
    since: datetime,
    until: datetime | None = None,
    *,
    project: str | None = None,
    vendors: tuple[str, ...] = ("claude", "agy", "codex"),
    db_path: Path | None = None,
) -> list[SessionRecord]:
    """Merge Claude JSONL sessions (full hook/AIR fidelity) with agentlogs.db sessions."""
    records: list[SessionRecord] = []
    seen_ids: set[str] = set()

    if "claude" in vendors and PROJECTS_DIR.is_dir():
        paths = find_sessions_by_date(since, until)
        if project:
            proj_low = project.lower()
            paths = [p for p in paths if extract_project_name(p.parent.name).lower() == proj_low]
        claude_records: list[SessionRecord] = []
        for path in paths:
            try:
                claude_records.append(analyze_session(path))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        for rec in filter_by_start_date(claude_records, since):
            records.append(rec)
            seen_ids.add(rec.session_id)

    db_vendors = tuple(v for v in vendors if v != "claude")
    if db_vendors:
        for rec in analyze_agentlogs_sessions(
            since, until, vendors=db_vendors, project=project, db_path=db_path,
        ):
            if rec.session_id not in seen_ids:
                records.append(rec)
                seen_ids.add(rec.session_id)

    records.sort(key=lambda r: (r.date or "", r.session_id))
    return records


def aggregate_vector(records: list[SessionRecord]) -> dict[str, int]:
    agg = tax.empty_vector()
    for r in records:
        for k, v in r.vector.items():
            agg[k] = agg.get(k, 0) + v
    return agg


def aggregate_by_type(records: list[SessionRecord]) -> dict[str, int]:
    agg: dict[str, int] = defaultdict(int)
    for r in records:
        for k, v in r.by_type.items():
            agg[k] += v
    return dict(agg)


def compute_direction_trends(records: list[SessionRecord], window: int = 30) -> dict[str, float] | None:
    recent = sorted(records, key=lambda r: r.date or "")[-window:]
    if len(recent) < 5:
        return None
    trends: dict[str, float] = {}
    for d in tax.Direction:
        ys = [r.vector.get(d.value, 0) for r in recent]
        trends[d.value] = round(-_slope(ys), 4)
    trends["load"] = round(-_slope([r.load for r in recent]), 4)
    return trends


def autonomy_reading(trends: dict[str, float] | None) -> str:
    if not trends:
        return "insufficient_data"
    gain = (
        trends.get("raise_autonomy", 0) > 0
        and trends.get("reduce_error", 0) >= 0
        and trends.get("grow_coverage", 0) >= 0
    )
    if gain:
        return "genuine_gain"
    if trends.get("raise_autonomy", 0) > 0 and trends.get("reduce_error", 0) < 0:
        return "timidity_down_errors_up"
    if trends.get("raise_autonomy", 0) < 0:
        return "timidity_rising"
    return "mixed"


def build_report(
    records: list[SessionRecord],
    *,
    days: int | None,
    since: datetime,
    project_filter: str | None,
    include_session_rows: bool = False,
    vendors: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Observe-ready aggregate report — direction vector is the headline."""
    user_turns = sum(r.user_turns for r in records)
    by_type = aggregate_by_type(records)
    vector = aggregate_vector(records)
    governance_denials = by_type.get("denial", 0)
    correction_events = tax.objective_event_count(by_type)
    # Conservation: objective_events + governance_denials == sum(by_type) when only
    # denial is objective=False (asserted in tests).
    trends = compute_direction_trends(records)

    air_sessions = [r for r in records if r.air is not None]
    total_hooks = sum(r.hooks_shown for r in air_sessions)
    total_after = sum(r.corrections_after_hooks for r in air_sessions)

    metric_warnings: list[str] = []
    claude_records = [r for r in records if getattr(r, "vendor", "claude") == "claude"]
    if len(claude_records) >= 5 and total_hooks == 0:
        metric_warnings.append(
            "hooks_shown=0 across analyzed sessions — AIR and hook-effectiveness "
            "metrics may be silently zero (check hook_success events in agentlogs)"
        )

    by_vendor: dict[str, dict[str, int]] = {}
    for r in records:
        v = getattr(r, "vendor", "claude") or "claude"
        slot = by_vendor.setdefault(v, {"sessions": 0, "user_turns": 0, "correction_events": 0})
        slot["sessions"] += 1
        slot["user_turns"] += r.user_turns
        slot["correction_events"] += tax.objective_event_count(r.by_type)

    examples: list[dict[str, Any]] = []
    for r in sorted(records, key=lambda x: -x.load):
        for ev in r.events[:3]:
            examples.append({
                "session_id": r.session_id[:12],
                "project": r.project,
                "date": r.date,
                **asdict(ev),
            })
        if len(examples) >= 24:
            break

    top_sessions = sorted(records, key=lambda r: -r.load)[:10]
    by_project: dict[str, dict[str, int]] = defaultdict(lambda: tax.empty_vector())
    for r in records:
        for k, v in r.vector.items():
            by_project[r.project][k] = by_project[r.project].get(k, 0) + v

    vendors_list = (
        list(vendors)
        if vendors is not None
        else sorted({getattr(r, "vendor", "claude") or "claude" for r in records})
    )

    report: dict[str, Any] = {
        "schema": "supervision.report.v2",
        "generated_at": datetime.now().astimezone().isoformat(),
        "period": {
            "days": days,
            "since": since.strftime("%Y-%m-%d"),
            "until": datetime.now().strftime("%Y-%m-%d"),
        },
        "project_filter": project_filter or "all",
        "vendors": vendors_list,
        "sessions_analyzed": len(records),
        "user_turns": user_turns,
        "correction_events": correction_events,
        "correction_rate_pct": round(100 * correction_events / user_turns, 2) if user_turns else 0.0,
        "governance_denials": governance_denials,
        "by_type": by_type,
        "vector": vector,
        "gross_load": sum(r.load for r in records),
        "direction_labels": {
            "raise_autonomy": "agent was TIMID → loosen/act (pure autonomy signal)",
            "reduce_error": "agent was WRONG → correctness guardrail (excludes governance denials)",
            "grow_coverage": "agent missed CONTEXT → add detector",
            "amplify_taste": "agent missed TASTE → options, keep human judge",
        },
        "autonomy_reading": autonomy_reading(trends),
        "direction_trends": trends,
        "air": {
            "overall": round(total_after / total_hooks, 3) if total_hooks else None,
            "corrections_after_hooks": total_after,
            "hooks_shown": total_hooks,
            "sessions_with_hooks": len(air_sessions),
        },
        "metric_integrity": {
            "hooks_visibility_ok": not metric_warnings,
            "warnings": metric_warnings,
        },
        "by_project_vector": dict(by_project),
        "by_vendor": by_vendor,
        "top_sessions": [
            {
                "session_id": r.session_id[:12],
                "project": r.project,
                "date": r.date,
                "load": r.load,
                "vector": r.vector,
                "by_type": {k: v for k, v in r.by_type.items() if v},
            }
            for r in top_sessions
        ],
        "examples": examples,
        "taxonomy_source": "scripts/supervision_taxonomy.py",
    }
    if include_session_rows:
        report["sessions"] = [r.to_kpi_dict() for r in records]
    return report


def _extract_user_text(obj: dict) -> str | None:
    content = obj.get("message", {}).get("content", "")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    if not text:
        return None
    text = text.strip()
    if SYSTEM_REMINDER_RE.search(text[:100]) or SYSTEM_INJECTED_RE.match(text):
        return None
    return text


def _is_denial(result) -> bool:
    if isinstance(result, str):
        return "denied" in result.lower()[:500]
    if not isinstance(result, dict):
        return False
    result_str = ""
    content = result.get("content", "")
    if isinstance(content, str):
        result_str = content
    elif isinstance(content, list):
        for block in content[:3]:
            if isinstance(block, dict):
                result_str += block.get("text", "") + " "
    result_str += " " + str(result.get("stdout", ""))
    low = result_str.lower()[:500]
    return "denied" in low or "permission denied" in low


def _substantive_for_repeat_check(message: str) -> bool:
    """Skip image metadata and other non-instruction user turns.

    Also drop teammate bus + local-command frames — they share the user role
    but are not human re-instructions (observe 2026-07-12: 18/18 grow_coverage
    FPs were idle_notification / local-command-stdout pairs).
    """
    stripped = message.strip()
    if not stripped:
        return False
    if stripped.startswith("<system-reminder>"):
        return False
    if re.match(r"^\[Image:", stripped, re.IGNORECASE):
        return False
    if stripped.startswith(
        ("<teammate-message", "<local-command-stdout", "<local-command-caveat")
    ):
        return False
    return not stripped.startswith("Another Claude session sent a message")


def _count_repeated_instructions(messages: list[str], window: int = 5) -> int:
    messages = [m for m in messages if _substantive_for_repeat_check(m)]
    if len(messages) < 2:
        return 0
    count = 0
    normalized = [set(re.findall(r"\w+", m.lower())) for m in messages]
    for i in range(1, len(normalized)):
        for j in range(max(0, i - window), i):
            if not normalized[i] or not normalized[j]:
                continue
            sim = len(normalized[i] & normalized[j]) / len(normalized[i] | normalized[j])
            if 0.4 < sim < 0.95:
                count += 1
                break
    return count


def _count_corrections_after_hooks(
    hook_turns: list[int], correction_turns: list[int], window: int = 3,
) -> int:
    if not hook_turns or not correction_turns:
        return 0
    correction_set = set(correction_turns)
    return sum(
        1 for ht in hook_turns
        if any(ht + off in correction_set for off in range(1, window + 1))
    )


def _slope(ys: list[float]) -> float:
    n = len(ys)
    xs = list(range(n))
    xm, ym = sum(xs) / n, sum(ys) / n
    denom = sum((x - xm) ** 2 for x in xs)
    if denom == 0:
        return 0.0
    return sum((x - xm) * (y - ym) for x, y in zip(xs, ys)) / denom
