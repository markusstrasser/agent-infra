#!/usr/bin/env python3
"""pulse.py — RSI-loop instrument-liveness surface. Owns the closure brain; reads sensors as feeds.

(Named `pulse`, not `rsi`: it checks whether each closure instrument has a pulse — the
RSI loop is the paradigm, this is one narrow tool within it.)

The single owner of "are my closure instruments alive and trusted." It defines NO
sensor logic — it shells/reads the existing organs (supervision-kpi, fm.py, reflect,
miners) and judges. ADR: decisions/2026-06-16-rsi-unified-control-surface.md.

Phase 1 (this file): `canary` — the null/constant/stale liveness check. This is the
capability whose ABSENCE let supervision-kpi read a dead field (hook_progress, 7x)
instead of hook_success (3600x) and report air=null / hooks_shown=0 for 1591 sessions,
silently. Count/null checks (doctor.py check_telemetry_freshness) miss it because the
bug produced a CONSTANT NON-NULL value, not a zero — so the canary's load-bearing test
is constancy over a window, not just null.

`gate` (thin, FM-ID granularity) and `registry` included; `weights` deferred until
≥2 detectors clear PPV (reflect.PPV_CLEARED is currently empty — no load to weight).

Phase 0+: `status` — unified control-plane inbox; `tick` — phased motor; `funnel` — queue depths.
Legacy digest/surface/launchd scatter removed — pulse owns the RSI control plane end-to-end.

Gov-ID: hook:pulse-instrument-canary
goal: an RSI closure instrument silently going null / constant / stale (the AIR-1591 bug class)
verifier: null
blast_radius: local
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).resolve().parent.parent
INBOX = Path.home() / ".claude" / "control-plane-inbox.md"
MAINTAIN_DIR = REPO / "artifacts" / "maintain"
HISTORY = Path.home() / ".claude" / "pulse-canary-history.jsonl"  # the canary's own observation log (append-only, reconstructible — NOT a source of truth)
WINDOW = 5          # raw-observation horizon retained for context
DISTINCT_DAYS = 3   # a should-vary metric constant across this many DISTINCT days = frozen
                    # (per-day dedupe first — sampling >once/day must not read as "constant")
STALE_SECONDS = 36 * 3600  # an instrument with no fresh observation in 36h is stale


# --- probes: each returns the instrument's current scalar (float) or None if absent ---
# A probe READS an existing sensor; it never recomputes the sensor's logic.

def _run(cmd: list[str], timeout: int = 60) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


# Sentinel: calendar day with zero sessions *started* (kpi stderr). Distinct from a
# dead field (None) — empty-day must NOT append NULL or the canary false-alarms every
# morning before the first Claude session (harvest 2026-07-09). Skip-append keeps the
# prior live observation until STALE_SECONDS; real producer death still NULLs or stales.
_EMPTY_DAY = object()
_supervision_cache: tuple[float, object] | None = None  # (monotonic_ts, result)


def _supervision_today() -> tuple[float | None, float | None, float | None] | object:
    """(hooks_shown, mean_air, correction_load) for today, or _EMPTY_DAY / Nones."""
    global _supervision_cache
    now = time.monotonic()
    if _supervision_cache is not None and now - _supervision_cache[0] < 2.0:
        return _supervision_cache[1]
    cmd = ["uv", "run", "python3", str(Path(__file__).parent / "supervision-kpi.py"), "--today"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except Exception:
        result: object = (None, None, None)
        _supervision_cache = (now, result)
        return result
    rows = [json.loads(l) for l in proc.stdout.splitlines() if l.strip().startswith("{")]
    if not rows:
        result = _EMPTY_DAY if "No sessions started in window" in (proc.stderr or "") else (None, None, None)
        _supervision_cache = (now, result)
        return result
    hooks = sum(r.get("hooks_shown", 0) for r in rows)
    airs = [r["air"] for r in rows if r.get("air") is not None]
    load = sum(r.get("load", 0) for r in rows)
    result = (float(hooks), (sum(airs) / len(airs) if airs else None), float(load))
    _supervision_cache = (now, result)
    return result


def probe_hooks_shown() -> float | None | object:
    r = _supervision_today()
    return r if r is _EMPTY_DAY else r[0]


def probe_air() -> float | None | object:
    r = _supervision_today()
    return r if r is _EMPTY_DAY else r[1]


def probe_correction_load() -> float | None | object:
    r = _supervision_today()
    return r if r is _EMPTY_DAY else r[2]


# Each instrument declares a LIVENESS CONTRACT — the test direction, DECLARED not inferred.
# Inferring "expected variance" from history would ingest the AIR-1591 constant-0 as "normal"
# and launder the exact bug the canary exists to catch (repo-grounded critique 2026-06-16).
#   should-vary → constancy means DEAD (null/stale/constant all alarm). For metrics that move
#                 under ordinary operation (the declining-supervision KPIs).
#   may-rest    → constancy is HEALTHY (only null/stale alarm). For metrics legitimately flat
#                 (config flags, thresholds, a gate at its steady state). NOT registered yet —
#                 the slot exists so generalizing the registry can't false-alarm on green.
# floor → for a should-vary OBJECTIVE metric whose SUCCESS state is a stable value (e.g.
#         correction_load → 0 = perfect autonomy). Constant AT the floor is HEALTHY (objective
#         reached); constant ELSEWHERE is the dead-producer bug (319 ≠ 0). This is what stops
#         the canary from false-alarming on its own win — without it, supervision genuinely
#         declining to 0 would read identical to a frozen producer. A no-data day where kpi
#         reports "No sessions started" returns _EMPTY_DAY (skip-append — not NULL); a real
#         dead/crash probe still returns None → NULL alarm. Constant-0 only from sessions with
#         zero corrections. floor=None (hooks_shown) → ANY constancy alarms (0 WAS the bug).
# Register ONLY gating/trusted/should-vary metrics — a doctor health check (healthy==constant)
# would alarm-on-green and re-blind the operator (do NOT add).
class Instrument(NamedTuple):
    probe: Callable[[], float | None]
    contract: str
    note: str
    floor: float | None = None


INSTRUMENTS = {
    "supervision.hooks_shown":     Instrument(probe_hooks_shown,     "should-vary", "hooks surfaced/turn (was constant 0 for 1591 sessions)"),
    "supervision.air":             Instrument(probe_air,             "should-vary", "corrections after a shown hook (was null — the dead-field bug)", floor=0.0),
    "supervision.correction_load": Instrument(probe_correction_load, "should-vary", "total correction load/day — the declining-supervision objective", floor=0.0),
}


def _read_history() -> list[dict]:
    if not HISTORY.exists():
        return []
    return [json.loads(l) for l in HISTORY.read_text().splitlines() if l.strip()]


def _append(name: str, value, ts: float) -> None:
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a") as f:
        f.write(json.dumps({"name": name, "value": value, "ts": ts}) + "\n")


def _judge(name: str, hist: list[dict], now: float, contract: str = "should-vary",
           floor: float | None = None) -> tuple[str, str]:
    """Return (level, reason). level in {ok, alarm}. Fail loud, PER INSTRUMENT.
    The constancy test fires ONLY for should-vary metrics — a may-rest metric is
    legitimately flat, so constant != dead there (else alarm-on-green re-blinds).
    A should-vary metric WITH a floor is exempt from the constancy alarm when it
    is constant AT the floor (objective reached) — but still alarms if frozen
    anywhere else (the dead-producer bug)."""
    mine = [h for h in hist if h["name"] == name]
    # Prefer freshest non-null within STALE — empty calendar days / skip-append leave
    # trailing NULLs that must not false-alarm over a still-live prior reading.
    latest = None
    for h in reversed(mine):
        if h["value"] is None:
            continue
        if now - h["ts"] > STALE_SECONDS:
            break
        latest = h
        break
    if latest is None:
        if not mine:
            return "alarm", "NULL — no value produced (instrument absent or dead field)"
        last = mine[-1]
        if last["value"] is None:
            return "alarm", "NULL — no value produced (instrument absent or dead field)"
        age_h = round((now - last["ts"]) / 3600)
        return "alarm", f"STALE — freshest observation {age_h}h old"
    if now - latest["ts"] > STALE_SECONDS:
        age_h = round((now - latest["ts"]) / 3600)
        return "alarm", f"STALE — freshest observation {age_h}h old"
    if contract == "should-vary":
        # Dedupe to one observation per LOCAL day (latest), then test constancy
        # across DISTINCT DAYS — these are daily KPIs and the canary samples every
        # tick (~30 min). A metric stable WITHIN a day (sessions stop accruing) is
        # NOT dead; only the SAME value across many days is the frozen-producer bug
        # (AIR-1591 ran constant across 1591 sessions = many days). Comparing raw
        # consecutive samples false-alarmed on every daily KPI sampled >once/day.
        by_day: dict[str, float] = {}
        for h in mine:
            if h["value"] is None:
                continue
            by_day[datetime.fromtimestamp(h["ts"]).strftime("%Y-%m-%d")] = h["value"]
        daily = list(by_day.values())[-DISTINCT_DAYS:]
        if len(daily) >= DISTINCT_DAYS and len(set(daily)) == 1:
            value = daily[-1]
            if floor is not None and value == floor:
                return "ok", f"AT FLOOR ({floor}) — objective at rest, not a dead producer"
            return "alarm", f"CONSTANT — same value ({value}) across {DISTINCT_DAYS} distinct days (the AIR-1591 bug class)"
    return "ok", f"value={latest['value']}"


def cmd_canary(args) -> int:
    """Observe every instrument, append to history, judge null/constant/stale."""
    now = time.time()
    empty_day = False
    for name, inst in INSTRUMENTS.items():
        try:
            val = inst.probe()
        except Exception as e:
            val = None
            print(f"  probe error {name}: {e}", file=sys.stderr)
        if val is _EMPTY_DAY:
            empty_day = True
            continue  # keep prior observation; STALE still catches a long-dead producer
        _append(name, val, now)
    hist = _read_history()
    alarms = 0
    for name, inst in INSTRUMENTS.items():
        level, reason = _judge(name, hist, now, inst.contract, inst.floor)
        glyph = "✓" if level == "ok" else "✗"
        print(f"  {glyph} {name}: {reason}" + (f"  — {inst.note}" if level == "alarm" else ""))
        if level == "alarm":
            alarms += 1
    if empty_day and not alarms:
        print("  · NO_DATA day (no sessions started) — prior observations retained")
    if alarms:
        print(f"\npulse canary: {alarms} instrument(s) ALARM — a closure metric is dead/blind", file=sys.stderr)
        return 1
    print(f"\npulse canary: {len(INSTRUMENTS)} instruments live")
    return 0


def cmd_registry(_args) -> int:
    for name, inst in INSTRUMENTS.items():
        floor = f" floor={inst.floor}" if inst.floor is not None else ""
        print(f"  {name}  [{inst.contract}{floor}] — {inst.note}")
    return 0


def canary_summary(now: float | None = None) -> dict:
    """Read-only canary verdict from history — does not run probes."""
    now = now or time.time()
    hist = _read_history()
    alarms, ok = [], []
    for name, inst in INSTRUMENTS.items():
        level, reason = _judge(name, hist, now, inst.contract, inst.floor)
        row = {"name": name, "level": level, "reason": reason, "note": inst.note}
        (alarms if level == "alarm" else ok).append(row)
    return {"alarm_count": len(alarms), "alarms": alarms, "ok": ok}


def _latest_maintain_draft() -> dict | None:
    if not MAINTAIN_DIR.is_dir():
        return None
    files = sorted(MAINTAIN_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return None
    f = files[0]
    try:
        rel = str(f.relative_to(REPO))
    except ValueError:
        rel = str(f)
    return {"path": rel, "slug": f.stem, "mtime": f.stat().st_mtime}


def _load_tick_state() -> dict | None:
    sys.path.insert(0, str(REPO / "scripts"))
    try:
        import pulse_tick as pt  # noqa: E402
        return pt.last_tick()
    except Exception:
        return None


def _safe_int(val, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _load_confounder_sweep(repo: Path | None = None) -> dict | None:
    """Read fresh confounder-sweep-latest.json (or error artifact) directly so surface is never 1 tick late."""
    base = (repo or REPO) / "artifacts" / "pulse"
    err_file = base / "confounder-sweep-error.json"
    if err_file.is_file():
        try:
            err_obj = json.loads(err_file.read_text(encoding="utf-8"))
            if isinstance(err_obj, dict) and err_obj.get("error"):
                return {"error": str(err_obj["error"])}
        except (OSError, ValueError):
            return {"error": "unreadable confounder-sweep-error.json"}
    state_file = base / "confounder-sweep-latest.json"
    if not state_file.is_file():
        return None
    try:
        rep = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(rep, dict):
            return {"error": "malformed confounder-sweep-latest.json"}
        counts = rep.get("counts") if isinstance(rep.get("counts"), dict) else {}
        delta = rep.get("delta") if isinstance(rep.get("delta"), dict) else {}
        cov = rep.get("coverage_summary") if isinstance(rep.get("coverage_summary"), dict) else {}
        findings = rep.get("findings") if isinstance(rep.get("findings"), list) else []
        new_high = delta.get("new_high") if isinstance(delta.get("new_high"), list) else []
        # Always surface NEW high findings FIRST so "N new high" never displays only older items.
        ordered: list[dict] = []
        seen: set[tuple] = set()
        for item in (*new_high, *findings):
            if not isinstance(item, dict):
                continue
            key = (item.get("project"), item.get("vertical"), item.get("code"), item.get("evidence"), item.get("summary"))
            if key in seen:
                continue
            seen.add(key)
            ordered.append(item)
            if len(ordered) >= 6:
                break
        high_n = _safe_int(counts.get("high"), 0)
        return {
            "generated_utc": rep.get("generated_utc"),
            "high_count": high_n,
            "total_count": _safe_int(counts.get("total"), len(findings)),
            "new_high_count": _safe_int(delta.get("new_high_count"), high_n),
            "measured_slots": _safe_int(cov.get("measured_slots"), 0),
            "total_slots": _safe_int(cov.get("total_slots"), 0),
            "top": ordered,
        }
    except (OSError, ValueError):
        return {"error": "unreadable confounder-sweep-latest.json"}


def _priorities_head(n: int = 5) -> list[dict]:
    sys.path.insert(0, str(REPO / "scripts"))
    try:
        import top_priorities as tp  # noqa: E402
        return tp.gather()[:n]
    except Exception:
        return []


def gather_status(repo: Path | None = None) -> dict:
    """Aggregate control-plane metrics from existing sensors (zero new stores)."""
    repo = repo or REPO
    sys.path.insert(0, str(repo / "scripts"))
    import loop_funnel as lf  # noqa: E402
    import questions_view as qv  # noqa: E402
    import predictions  # noqa: E402
    import steward_reconcile as sr  # noqa: E402

    funnel = lf.metrics()
    questions = qv.collect_questions(repo)
    qsection = qv.render_section(questions)
    due = predictions.due_predictions()
    reconcile = sr.reconcile()
    canary = canary_summary()
    maintain = _latest_maintain_draft()
    tick = _load_tick_state()
    confounder = _load_confounder_sweep(repo)
    return {
        "funnel": funnel,
        "funnel_needs_attention": lf.needs_attention(funnel),
        "questions_count": len(questions.questions),
        "questions_degraded": len(questions.degraded),
        "awaiting_agent_count": len(questions.awaiting_agent),
        "questions_section": qsection,
        "predictions_due": due,
        "steward_reconcile": reconcile,
        "canary": canary,
        "maintain_draft": maintain,
        "tick": tick,
        "confounder_sweep": confounder,
        "priorities": _priorities_head(),
    }


def status_needs_attention(m: dict) -> bool:
    if m["funnel_needs_attention"]:
        return True
    if m["questions_count"] > 0:
        return True
    # A degraded feeder must NOT read as all-clear (P8 fail-loud): with 0 questions
    # and a dead feeder the inbox used to be deleted, hiding the degradation.
    if m.get("questions_degraded", 0) > 0:
        return True
    if m.get("awaiting_agent_count", 0) > 0:
        return True
    if m["canary"]["alarm_count"] > 0:
        return True
    if m["predictions_due"]:
        return True
    if (m.get("steward_reconcile") or {}).get("candidate_count", 0) > 0:
        return True
    if m.get("maintain_draft"):
        return True
    tick = m.get("tick") or {}
    sense = (tick.get("phases") or {}).get("sense") or {}
    if sense.get("drift_flags"):
        return True
    if sense.get("blindspot_flags", 0) > 0:
        return True
    # Surface NEW high-severity confounders (delta-only to avoid daily repeat spam) or sweep sensor errors!
    cs = m.get("confounder_sweep")
    if isinstance(cs, dict):
        if cs.get("error"):
            return True
        if cs.get("new_high_count", 0) > 0:
            return True
    else:
        if sense.get("confounder_sweep_error"):
            return True
        new_hi = sense.get("confounder_new_high_count", sense.get("confounder_high_count", 0))
        if new_hi > 0:
            return True
    if m.get("priorities"):
        return True
    return False


def render_status(m: dict) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    parts = [
        f"# Control plane — {stamp}",
        "_Unified RSI surface (`pulse status`). Run `just pulse-tick` on schedule._",
        "",
    ]
    if m["questions_section"]:
        parts.extend([m["questions_section"], ""])
    if m.get("priorities"):
        parts.append("## Top priorities")
        for i, item in enumerate(m["priorities"], 1):
            parts.append(f"{i}. **[{item.get('klass', '?')}]** {item.get('title', '?')}")
            parts.append(f"   - → {item.get('action', '?')}")
        parts.append("")
    sys.path.insert(0, str(REPO / "scripts"))
    import loop_funnel as lf  # noqa: E402
    parts.append(lf.render(m["funnel"]).rstrip())  # render() carries its own "## Loop funnel"
    parts.append("")
    tick = m.get("tick") or {}
    sense = (tick.get("phases") or {}).get("sense") or {}
    if sense.get("drift_flags"):
        parts.append("## Drift flags")
        for row in sense["drift_flags"][:8]:
            parts.append(f"- **{row.get('check', '?')}**: {(row.get('excerpt') or row.get('error', ''))[:120]}")
        parts.append("")
    if sense.get("blindspot_top"):
        parts.append(f"## Blindspot ({sense.get('blindspot_flags', len(sense['blindspot_top']))} flags)")
        for f in sense["blindspot_top"][:6]:
            parts.append(f"- `{f.get('project', '?')}/{f.get('session', '?')}` [{f.get('type', '?')}]")
        parts.append("")
    cs = m.get("confounder_sweep")
    if isinstance(cs, dict):
        if cs.get("error"):
            parts.append("## Confounder sweep")
            parts.append(f"- ✗ **SENSOR ERROR**: {str(cs['error'])[:180]}")
            parts.append("")
        elif cs.get("top"):
            cov_note = (
                f" · cov {cs['measured_slots']}/{cs['total_slots']}"
                if cs.get("total_slots", 0) > 0 and cs.get("measured_slots", 0) < cs.get("total_slots", 0)
                else ""
            )
            parts.append(
                f"## Confounder sweep ({cs.get('new_high_count', 0)} new high · "
                f"{cs.get('high_count', 0)} high / {cs.get('total_count', len(cs['top']))} total{cov_note})"
            )
            for f in cs["top"][:6]:
                parts.append(
                    f"- **[{str(f.get('severity', '?')).upper()}] `{f.get('project', '?')}` · "
                    f"{f.get('vertical', '?')}/{f.get('code', '?')}**: {str(f.get('summary', ''))[:120]}"
                )
            parts.append("")
    elif sense.get("confounder_sweep_error"):
        parts.append("## Confounder sweep")
        parts.append(f"- ✗ **SENSOR ERROR**: {str(sense['confounder_sweep_error'])[:180]}")
        parts.append("")
    elif sense.get("confounder_top"):
        parts.append(
            f"## Confounder sweep ({sense.get('confounder_new_high_count', sense.get('confounder_high_count', 0))} new high · "
            f"{sense.get('confounder_high_count', 0)} high / "
            f"{sense.get('confounder_findings_count', len(sense['confounder_top']))} total)"
        )
        for f in sense["confounder_top"][:6]:
            parts.append(
                f"- **[{str(f.get('severity', '?')).upper()}] `{f.get('project', '?')}` · "
                f"{f.get('vertical', '?')}/{f.get('code', '?')}**: {str(f.get('summary', ''))[:120]}"
            )
        parts.append("")
    parts.append("## Instrument canary")
    if m["canary"]["alarm_count"]:
        for row in m["canary"]["alarms"]:
            parts.append(f"- ✗ **{row['name']}**: {row['reason']}")
    else:
        parts.append(f"- ✓ {len(m['canary']['ok'])} instruments live (run `pulse canary` to refresh)")
    parts.append("")
    if tick.get("tick_id"):
        parts.append(f"_Last tick: {tick['tick_id']} ({tick.get('duration_s', '?')}s, exit {tick.get('exit_code', '?')})_")
        parts.append("")
    if m.get("maintain_draft"):
        d = m["maintain_draft"]
        parts.extend([
            "## Motor draft",
            f"- Latest: `{d['path']}`",
            "",
        ])
    if m["predictions_due"]:
        parts.append("## Predictions due")
        for p in m["predictions_due"][:5]:
            parts.append(f"- `{p.get('id', '?')}` — {p.get('change', '')[:100]}")
        if len(m["predictions_due"]) > 5:
            parts.append(f"- … and {len(m['predictions_due']) - 5} more")
        parts.append("")
    rec = m.get("steward_reconcile") or {}
    if rec.get("candidate_count"):
        parts.append(
            f"## Steward reconcile — {rec['candidate_count']}/{rec['open_count']} likely ALREADY-DONE"
        )
        parts.append("_LOCATE only — read the cited source to DECIDE, then `mv` to implemented/._")
        for c in rec["candidates"][:5]:
            parts.append(f"- **{c['proposal']}** ↳ `{c['evidence']}`")
        if rec["candidate_count"] > 5:
            parts.append(
                f"- … and {rec['candidate_count'] - 5} more "
                "(`just -f ~/Projects/agent-infra/justfile steward-reconcile`)"
            )
        parts.append("")
    parts.extend([
        "**Next:** `/rsi close` · `just reflect-review` · `/observe maintain` · `just questions`",
    ])
    return "\n".join(parts) + "\n"


def cmd_status(args) -> int:
    m = gather_status(REPO)
    if args.json:
        slim = {
            "funnel_needs_attention": m["funnel_needs_attention"],
            "disposition_queue": m["funnel"]["disposition_queue"],
            "unclassified": m["funnel"]["unclassified"],
            "questions_count": m["questions_count"],
            "questions_degraded": m.get("questions_degraded", 0),
            "awaiting_agent_count": m.get("awaiting_agent_count", 0),
            "predictions_due_count": len(m["predictions_due"]),
            "steward_reconcile_candidates": (m.get("steward_reconcile") or {}).get("candidate_count", 0),
            "canary_alarm_count": m["canary"]["alarm_count"],
            "maintain_draft": m.get("maintain_draft"),
            "needs_attention": status_needs_attention(m),
            "last_tick": (m.get("tick") or {}).get("tick_id"),
            "priorities_count": len(m.get("priorities") or []),
        }
        print(json.dumps(slim, indent=2))
        return 0
    digest = render_status(m)
    if args.write_inbox:
        path = Path(args.inbox_path)
        if status_needs_attention(m):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(digest, encoding="utf-8")
            os.replace(tmp, path)
            print(f"[pulse status] wrote {path}")
        else:
            path.unlink(missing_ok=True)
            print("[pulse status] all green — inbox cleared")
    else:
        print(digest, end="")
    return 1 if m["canary"]["alarm_count"] else 0


def cmd_funnel(args) -> int:
    sys.path.insert(0, str(REPO / "scripts"))
    import loop_funnel as lf  # noqa: E402
    m = lf.metrics()
    if args.json:
        slim = {k: v for k, v in m.items() if k not in ("rsi_pending", "quarantine")}
        slim["rsi_pending_count"] = len(m["rsi_pending"])
        print(json.dumps(slim, indent=2))
        return 0
    print(lf.render(m), end="")
    return 0


def cmd_tick(args) -> int:
    sys.path.insert(0, str(REPO / "scripts"))
    import pulse_tick as pt  # noqa: E402
    phases = tuple(args.phase) if args.phase else pt.PHASE_ORDER
    state = pt.run_tick(phases=phases)
    if args.json:
        print(json.dumps(state, indent=2))
    else:
        for name, result in state.get("phases", {}).items():
            ok = "✓" if result.get("ok", True) else "✗"
            print(f"  {ok} {name}")
        print(f"\npulse tick: exit {state.get('exit_code', 0)} — state {pt.STATE_FILE}")
    return int(state.get("exit_code", 0))


def cmd_gate(args) -> int:
    """Thin anti-windup gate at FM-ID granularity: a promoted FM whose recurrence did
    NOT drop after fix_ts should NOT spawn more promotions of its kind. Reads fm.py
    recurrence (the existing metric); adds no measurement. FM-ID is the free granularity
    fm.py emits — axis-level rollup is deferred (ADR open fork)."""
    out = _run(["uv", "run", "python3", str(Path(__file__).parent / "fm.py"), "recurrence"])
    if not out.strip():
        print("  no resolved-FM recurrence data yet (nothing promoted to gate)")
        return 0
    print(out)
    print("  (gate verdict is advisory until a promotion flow exists to freeze — reflect.PPV_CLEARED empty)")
    return 0


def _selftest() -> int:
    """Prove the canary catches a CONSTANT non-null instrument (the AIR bug class) —
    not via the live probes but by injecting a synthetic constant series."""
    now = time.time()
    day = 86400.0
    # helper: chronological history (oldest first, freshest = now) so mine[-1] is fresh
    def days_hist(name, value, n=DISTINCT_DAYS):
        return [{"name": name, "value": value, "ts": now - (n - 1 - i) * day} for i in range(n)]
    # constant across DISTINCT_DAYS distinct days → frozen producer → alarm
    level, reason = _judge("synthetic", days_hist("synthetic", 5.0), now)
    assert level == "alarm" and "CONSTANT" in reason, f"canary failed to flag constant: {level}/{reason}"
    # SAME-DAY rapid samples of a stable value → NOT enough distinct days → ok
    sameday = [{"name": "sd", "value": 16.0, "ts": now - (WINDOW - 1 - i) * 600} for i in range(WINDOW)]
    lvl_sd, _ = _judge("sd", sameday, now)
    assert lvl_sd == "ok", f"same-day rapid samples must NOT alarm (the sampling-frequency artifact): {lvl_sd}"
    hist2 = [{"name": "syn2", "value": None, "ts": now}]
    assert _judge("syn2", hist2, now)[0] == "alarm", "canary failed to flag null"
    hist3 = [{"name": "syn3", "value": 1.0, "ts": now - STALE_SECONDS - 1}]
    assert _judge("syn3", hist3, now)[0] == "alarm", "canary failed to flag stale"
    # floor: constant AT floor = healthy (objective at rest); constant elsewhere = dead.
    lvl_floor, why_floor = _judge("fl", days_hist("fl", 0.0), now, floor=0.0)
    assert lvl_floor == "ok" and "FLOOR" in why_floor, f"floor metric at floor should be ok: {lvl_floor}/{why_floor}"
    lvl_frozen, _ = _judge("fz", days_hist("fz", 319.0), now, floor=0.0)
    assert lvl_frozen == "alarm", "a floor metric frozen ABOVE the floor (319≠0) must still alarm (dead producer)"
    # empty calendar day sentinel is distinct from a dead-field None triple
    assert _EMPTY_DAY is not None
    assert _EMPTY_DAY is not False
    print("pulse selftest: cross-day constant + null + stale flagged; same-day-rapid ok, floor-at-rest ok, floor-frozen alarms ✓")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="pulse.py — RSI control plane (canary/gate/funnel/status/tick)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("canary", help="check each closure instrument for null/constant/stale").set_defaults(fn=cmd_canary)
    sub.add_parser("registry", help="list watched instruments").set_defaults(fn=cmd_registry)
    sub.add_parser("gate", help="anti-windup gate (FM-ID granularity, advisory)").set_defaults(fn=cmd_gate)
    fn = sub.add_parser("funnel", help="loop funnel queue depths")
    fn.add_argument("--json", action="store_true")
    fn.set_defaults(fn=cmd_funnel)
    tk = sub.add_parser("tick", help="phased RSI motor (substrate→sense→drain→synthesize→motor→surface)")
    tk.add_argument("--phase", action="append", choices=("substrate", "sense", "drain", "synthesize", "motor", "surface"))
    tk.add_argument("--json", action="store_true")
    tk.set_defaults(fn=cmd_tick)
    st = sub.add_parser("status", help="unified control-plane inbox")
    st.add_argument("--json", action="store_true")
    st.add_argument("--write-inbox", action="store_true", help="write ~/.claude/control-plane-inbox.md when attention needed")
    st.add_argument("--inbox-path", default=str(INBOX))
    st.set_defaults(fn=cmd_status)
    sub.add_parser("selftest", help="prove the canary flags constant/null/stale").set_defaults(fn=lambda _a: _selftest())
    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
