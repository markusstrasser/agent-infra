"""Verifier for supervision_session report builder."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import supervision_session as ss
import supervision_taxonomy as tax


def _fake_record(**kwargs) -> ss.SessionRecord:
    defaults = {
        "session_id": "abc123",
        "project": "agent-infra",
        "date": "2026-06-28",
        "user_turns": 10,
        "by_type": {
            "over_caution": 1, "rediscovery": 0, "error_correction": 0,
            "taste_steer": 0, "denial": 0, "repeated_instruction": 0,
        },
        "vector": {"raise_autonomy": 1, "reduce_error": 0, "grow_coverage": 0, "amplify_taste": 0},
        "load": 3,
        "hooks_shown": 2,
        "corrections_after_hooks": 1,
        "air": 0.5,
        "events": [],
    }
    defaults.update(kwargs)
    return ss.SessionRecord(**defaults)


def test_build_report_schema():
    from datetime import datetime
    r = _fake_record()
    report = ss.build_report([r], days=1, since=datetime(2026, 6, 28), project_filter="agent-infra")
    assert report["schema"] == "supervision.report.v2"
    assert report["vendors"] == ["claude"]
    assert report["correction_events"] == 1
    assert report["correction_rate_pct"] == 10.0
    assert report["governance_denials"] == 0
    assert report["vector"]["raise_autonomy"] == 1
    assert "wasted_pct" not in report
    assert "NEW_AGENCY" not in str(report)

    report_explicit = ss.build_report(
        [r],
        days=1,
        since=datetime(2026, 6, 28),
        project_filter="agent-infra",
        vendors=("claude", "agy", "codex"),
    )
    assert report_explicit["vendors"] == ["claude", "agy", "codex"]


def test_supervision_kpi_uses_unified_loader_and_v2_schema(tmp_path: Path, monkeypatch):
    """supervision-kpi.py and observe_run must share the same unified multi-vendor population."""
    import importlib.util
    import sqlite3
    from datetime import UTC, datetime, timedelta

    spec = importlib.util.spec_from_file_location("supervision_kpi", REPO / "scripts" / "supervision-kpi.py")
    assert spec and spec.loader
    kpi = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kpi)

    db = tmp_path / "agentlogs.db"
    now_iso = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE sessions (
            session_pk INTEGER PRIMARY KEY, vendor TEXT, vendor_session_id TEXT,
            session_uuid TEXT, session_role TEXT, project_slug TEXT, project_root TEXT,
            start_ts TEXT, end_ts TEXT
        );
        CREATE TABLE runs (run_id INTEGER PRIMARY KEY, session_pk INTEGER);
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY, run_id INTEGER, seq INTEGER, ts TEXT,
            role TEXT, kind TEXT, vendor_kind TEXT, text TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "agy", "agy-1", "agy-1", "operator", "agent-infra", "/Users/alien/Projects/agent-infra", now_iso, now_iso),
            (2, "codex", "cx-2", "cx-2", "operator", "agent-infra", "/Users/alien/Projects/agent-infra", now_iso, now_iso),
        ],
    )
    conn.executemany("INSERT INTO runs VALUES (?, ?)", [(10, 1), (20, 2)])
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, 10, 1, now_iso, "user", "user_message", "", "<USER_REQUEST>why ask? it's free? do</USER_REQUEST>"),
            (2, 20, 1, now_iso, "user", "user_message", "", "that's wrong, check the real file"),
        ],
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(ss, "PROJECTS_DIR", tmp_path / "empty-projects")
    records = kpi._load_records(datetime.now() - timedelta(days=7), "agent-infra", db_path=db)
    assert {r.vendor for r in records} == {"agy", "codex"}
    rep = ss.build_report(records, days=7, since=datetime.now() - timedelta(days=7), project_filter="agent-infra", vendors=kpi.DEFAULT_VENDORS)
    assert rep["schema"] == "supervision.report.v2"
    assert rep["vendors"] == ["claude", "agy", "codex"]
    assert rep["by_vendor"]["agy"]["sessions"] == 1
    assert rep["by_vendor"]["codex"]["sessions"] == 1


def test_build_report_excludes_governance_denials_from_rate_and_vector():
    """Conservation: reduce_error_old-style (denials in vector) == reduce_error_new + denials."""
    from datetime import datetime
    r = _fake_record(
        user_turns=100,
        by_type={
            "over_caution": 0, "rediscovery": 0, "error_correction": 4,
            "taste_steer": 0, "denial": 96, "repeated_instruction": 0,
        },
        # pre-split vector would have put denials in reduce_error; post-split must not
        vector={"raise_autonomy": 0, "reduce_error": 4, "grow_coverage": 0, "amplify_taste": 0},
        load=4 + 96 * 2,
    )
    report = ss.build_report([r], days=1, since=datetime(2026, 6, 28), project_filter=None)
    assert report["governance_denials"] == 96
    assert report["correction_events"] == 4
    assert report["correction_rate_pct"] == 4.0
    assert report["vector"]["reduce_error"] == 4
    # conservation vs legacy (denials counted as reduce_error):
    assert report["vector"]["reduce_error"] + report["governance_denials"] == 100
    assert report["correction_events"] + report["governance_denials"] == sum(r.by_type.values())


def test_autonomy_reading_gain():
    from datetime import datetime, timedelta
    records = []
    for i in range(6):
        records.append(_fake_record(
            date=(datetime(2026, 6, 20) + timedelta(days=i)).strftime("%Y-%m-%d"),
            vector={"raise_autonomy": max(0, 5 - i), "reduce_error": 0,
                    "grow_coverage": 0, "amplify_taste": 0},
            by_type={"over_caution": max(0, 5 - i), "rediscovery": 0, "error_correction": 0,
                     "taste_steer": 0, "denial": 0, "repeated_instruction": 0},
        ))
    trends = ss.compute_direction_trends(records)
    assert trends is not None
    assert trends["raise_autonomy"] > 0
    assert ss.autonomy_reading(trends) == "genuine_gain"


def test_taxonomy_classifies_over_caution_not_new_agency():
    m = tax.classify_regex("why ask? it's free? do")
    assert m is not None and m.type_id == "over_caution"


def test_metric_integrity_warns_when_hooks_invisible():
    from datetime import datetime
    records = [_fake_record(session_id=f"s{i}", hooks_shown=0, air=None) for i in range(6)]
    report = ss.build_report(records, days=7, since=datetime(2026, 6, 28), project_filter=None)
    mi = report["metric_integrity"]
    assert mi["hooks_visibility_ok"] is False
    assert any("hooks_shown=0" in w for w in mi["warnings"])


def test_metric_integrity_ok_when_hooks_present():
    from datetime import datetime
    records = [_fake_record(session_id=f"s{i}") for i in range(6)]
    report = ss.build_report(records, days=7, since=datetime(2026, 6, 28), project_filter=None)
    assert report["metric_integrity"]["hooks_visibility_ok"] is True


def test_session_module_single_source():
    src = (REPO / "scripts" / "supervision_session.py").read_text()
    assert "import supervision_taxonomy" in src
    for banned in ("BLINDSPOT_PATTERNS", "CORRECTION_PATTERNS", "NEW_AGENCY", "wasted_pct"):
        assert banned not in src


def test_repeated_instruction_ignores_image_metadata():
    img = "[Image: original 2560x1440 displayed at 1280x720. Multiply coordinates by 2.]"
    assert ss._count_repeated_instructions([img, img, img]) == 0
    assert ss._count_repeated_instructions(["Semax? i will use it", "Semax? i will use it. where can i get it?"]) == 1


def test_repeated_instruction_ignores_teammate_idle_bus():
    a = (
        "Another Claude session sent a message: "
        '<teammate-message teammate_id="predictions-resolve">{"type":"idle_notification"}</teammate-message>'
    )
    b = (
        "Another Claude session sent a message: "
        '<teammate-message teammate_id="doctor-fixes">{"type":"idle_notification","ts":2}</teammate-message>'
    )
    assert ss._count_repeated_instructions([a, b, a]) == 0
    assert ss._substantive_for_repeat_check(a) is False
    assert ss._substantive_for_repeat_check('<teammate-message x="1">hi</teammate-message>') is False


def test_repeated_instruction_ignores_local_command_stdout():
    a = "<local-command-stdout>Login interrupted</local-command-stdout>"
    b = "<local-command-stdout>Login successful</local-command-stdout>"
    assert ss._count_repeated_instructions([a, b]) == 0
    assert ss._substantive_for_repeat_check("<local-command-caveat>Caveat: …</local-command-caveat>") is False
    # real human re-ask still counts
    assert ss._count_repeated_instructions(
        ["Semax? i will use it", "Semax? i will use it. where can i get it?"]
    ) == 1


def _init_agentlogs_db(db_path: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            session_pk INTEGER PRIMARY KEY,
            vendor TEXT NOT NULL,
            client TEXT NOT NULL,
            vendor_session_id TEXT,
            session_uuid TEXT,
            project_root TEXT,
            project_slug TEXT,
            start_ts TEXT,
            end_ts TEXT,
            session_role TEXT
        );
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            session_pk INTEGER NOT NULL,
            vendor TEXT NOT NULL,
            started_at TEXT
        );
        CREATE TABLE events (
            event_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            ts TEXT,
            kind TEXT NOT NULL,
            vendor_kind TEXT,
            role TEXT,
            text TEXT
        );
        """
    )
    conn.commit()
    conn.close()


def test_clean_agentlogs_user_text_unwraps_and_filters():
    wrapped = (
        "<ADDITIONAL_METADATA>cwd=/tmp</ADDITIONAL_METADATA>\n"
        "<USER_REQUEST>\nwhy ask? just do it\n</USER_REQUEST>"
    )
    assert ss.clean_agentlogs_user_text(wrapped) == "why ask? just do it"
    assert ss.clean_agentlogs_user_text("<CONTEXT_SUMMARY>prior summary</CONTEXT_SUMMARY>") is None
    assert ss.clean_agentlogs_user_text("<SYSTEM_MESSAGE>alert</SYSTEM_MESSAGE>") is None
    assert ss.clean_agentlogs_user_text("The following is a <SYSTEM_MESSAGE> injected") is None
    assert ss.clean_agentlogs_user_text("<environment_context><cwd>/tmp</cwd></environment_context>") is None


def test_analyze_agentlogs_sessions_reads_agy_operator_only(tmp_path: Path):
    import sqlite3
    from datetime import UTC, datetime, timedelta

    db = tmp_path / "agentlogs.db"
    _init_agentlogs_db(db)
    now = datetime.now(UTC).replace(microsecond=0)
    ts1 = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    ts2 = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    conn = sqlite3.connect(str(db))
    conn.executemany(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "agy", "antigravity-cli", "s-op-1", "agy:s-op-1", "/Users/alien/Projects/arena", "arena", ts1, ts2, "operator"),
            (2, "agy", "antigravity-cli", "s-sub-1", "agy:s-sub-1", "/Users/alien/Projects/arena", "arena", ts1, ts2, "subagent"),
            (3, "agy", "antigravity-cli", "s-disp-1", "agy:s-disp-1", "/Users/alien/Projects/arena", "arena", ts1, ts2, "dispatch"),
            (
                4,
                "agy",
                "antigravity-cli",
                "s-wt-1",
                "agy:s-wt-1",
                "/Users/alien/Projects/genome-engine/.claude/worktrees/codex-ge-ingest",
                "codex-ge-ingest",
                ts1,
                ts2,
                "operator",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO runs VALUES (?, ?, ?, ?)",
        [
            ("r1", 1, "agy", ts1),
            ("r2", 2, "agy", ts1),
            ("r3", 3, "agy", ts1),
            ("r4", 4, "agy", ts1),
        ],
    )
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("e1", "r1", 1, ts1, "user_message", "USER_INPUT", "user", "<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA><USER_REQUEST>why ask? just do it</USER_REQUEST>"),
            ("e2", "r1", 2, ts2, "user_message", "USER_INPUT", "user", "<CONTEXT_SUMMARY>old</CONTEXT_SUMMARY>"),
            ("e3", "r1", 3, ts2, "user_message", "USER_INPUT", "user", "<SYSTEM_MESSAGE>sys</SYSTEM_MESSAGE>"),
            ("e4", "r1", 4, ts2, "user_message", "USER_INPUT", "user", "run the benchmarks"),
            ("e5", "r2", 1, ts1, "user_message", "USER_INPUT", "user", "why ask?"),
            ("e6", "r3", 1, ts1, "user_message", "USER_INPUT", "user", "no, that's wrong"),
            ("e7", "r4", 1, ts1, "user_message", "USER_INPUT", "user", "no, that's wrong"),
        ],
    )
    conn.commit()
    conn.close()

    since = datetime.now() - timedelta(days=1)
    records = ss.analyze_agentlogs_sessions(since, vendors=("agy",), db_path=db)
    assert len(records) == 2
    by_id = {r.session_id: r for r in records}
    assert set(by_id) == {"agy:s-op-1", "agy:s-wt-1"}

    r_arena = by_id["agy:s-op-1"]
    assert r_arena.vendor == "agy"
    assert r_arena.project == "arena"
    assert r_arena.user_turns == 2  # skipped CONTEXT_SUMMARY and SYSTEM_MESSAGE
    assert r_arena.by_type["over_caution"] == 1
    assert r_arena.vector["raise_autonomy"] == 1

    r_ge = by_id["agy:s-wt-1"]
    assert r_ge.project == "genome-engine"  # normalized from worktree root
    assert r_ge.by_type["error_correction"] == 1

    # Project filter + fail-open missing DB
    filtered = ss.analyze_agentlogs_sessions(since, vendors=("agy",), project="arena", db_path=db)
    assert [r.session_id for r in filtered] == ["agy:s-op-1"]
    assert ss.analyze_agentlogs_sessions(since, vendors=("agy",), db_path=tmp_path / "missing.db") == []


def test_build_report_by_vendor_and_agy_hook_warning_suppression():
    from datetime import datetime

    agy_records = [_fake_record(session_id=f"a{i}", hooks_shown=0, air=None, vendor="agy") for i in range(6)]
    report = ss.build_report(agy_records, days=7, since=datetime(2026, 6, 28), project_filter=None)
    assert report["by_vendor"]["agy"]["sessions"] == 6
    assert report["metric_integrity"]["hooks_visibility_ok"] is True
